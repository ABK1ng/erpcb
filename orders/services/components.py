"""Явное распределение комплектующих по позициям технического снимка."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from orders.models import ComponentAllocation, OrderPosition, ProductionOrder, Requirement
from warehouse.models import GoodsKind, GoodsMovement, Order
from warehouse.services.order_movements import ZERO, goods_amount, goods_order_movements, goods_order_usage

from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError


def _comparable(requirement):
    return (
        requirement.goods_id and requirement.quantity is not None
        and requirement.unit == requirement.goods.unit
    )


def _matches(requirement, movement):
    return (
        movement and movement.type == GoodsMovement.Type.WRITE_OFF and not movement.is_reverted
        and movement.nomenclature_id == requirement.goods_id
        and (amount := goods_amount(movement)) is not None and amount > ZERO
    )


def _allocation_state(requirements, allocations, movements):
    movements_by_id = {row.pk: row for row in movements}
    received, _, incomparable = goods_order_usage(movements)
    by_movement, by_position, by_goods = (defaultdict(Decimal) for _ in range(3))
    candidates = []
    conflicts = set()
    for allocation in allocations:
        requirement = requirements.get(allocation.requirement_id)
        movement = movements_by_id.get(allocation.movement_id)
        if not requirement or not _matches(requirement, movement):
            conflicts.add(allocation.pk)
            continue
        by_movement[movement.pk] += allocation.quantity
        by_position[requirement.pk] += allocation.quantity
        by_goods[requirement.goods_id] += allocation.quantity
        candidates.append((allocation, requirement, movement))

    confirmed = dict.fromkeys((requirement.position_id for requirement in requirements.values()), ZERO)
    for allocation, requirement, movement in candidates:
        goods_id = requirement.goods_id
        if (
            goods_id in incomparable or by_movement[movement.pk] > goods_amount(movement)
            or by_goods[goods_id] > received.get(goods_id, ZERO)
            or by_position[requirement.pk] > requirement.quantity
        ):
            conflicts.add(allocation.pk)
        else:
            confirmed[requirement.position_id] += allocation.quantity
    return confirmed, frozenset(conflicts)


def _allocations_and_movements(order_id, requirements):
    allocations = list(ComponentAllocation.objects.filter(requirement__position__order_id=order_id))
    warehouse_order = ProductionOrder.objects.filter(pk=order_id).values('warehouse_order_id')
    movements = list(goods_order_movements(
        warehouse_order[:1], nomenclature_ids={row.goods_id for row in requirements.values()},
    ))
    return allocations, movements


def _component_receipts(order_id, positions):
    requirements = {}
    for position in positions:
        requirement = getattr(position, 'requirement', None)
        if position.kind == OrderPosition.Kind.COMPONENT and requirement and _comparable(requirement):
            requirements[requirement.pk] = requirement
    if not requirements:
        return {}
    return _allocation_state(requirements, *_allocations_and_movements(order_id, requirements))[0]


@dataclass(frozen=True)
class ComponentAllocationStatus:
    requirements: dict
    write_offs: dict
    received: dict
    allocations: dict
    conflicts: frozenset[int]
    incompatible: frozenset[int]


def component_allocation_status(*, actor, order_id):
    """Потребности и списания для распределения, чистый факт и ID спорных распределений."""
    from .access import OrderAccess

    access = OrderAccess.for_user(actor)
    access.require('material_report', order_id)
    requirements = Requirement.objects.filter(
        position__order_id=order_id, position__kind=OrderPosition.Kind.COMPONENT, goods_id__isnull=False,
    ).select_related('goods__kind')
    requirements = {row.pk: row for row in requirements if _comparable(row)}
    allocations, movements = _allocations_and_movements(order_id, requirements)
    _, conflicts = _allocation_state(requirements, allocations, movements)
    received, _, incompatible = goods_order_usage(movements)
    return ComponentAllocationStatus(
        {pk: (row.position_id, row.goods_id, row.quantity, row.unit) for pk, row in requirements.items()},
        {row.pk: (row.nomenclature_id, goods_amount(row)) for row in movements
        if row.type == GoodsMovement.Type.WRITE_OFF and not row.is_reverted and (goods_amount(row) or ZERO) > ZERO},
        {key: amount for key, amount in received.items() if key not in incompatible},
        {row.pk: (row.requirement_id, row.movement_id, row.quantity) for row in allocations},
        conflicts,
        frozenset(incompatible),
    )


@concurrency_errors
@transaction.atomic
def allocate_component(*, actor, order_id, expected_revision, requirement_id, movement_id, quantity):
    """Установить количество для пары потребность — списание. Ноль снимает распределение."""
    from .access import OrderAccess

    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('allocate_components', order)
    access.require_related(order_id, Requirement, requirement_id)
    requirement = Requirement.objects.select_related('position', 'goods__kind').get(pk=requirement_id)
    if requirement.position.kind != OrderPosition.Kind.COMPONENT:
        raise OrderServiceError('Распределение доступно только для покупных комплектующих.')
    if type(movement_id) is not int or movement_id <= 0:
        raise OrderServiceError('Укажите складское списание.')
    try:
        quantity = ComponentAllocation._meta.get_field('quantity').clean(quantity, None)
    except ValidationError as exc:
        raise OrderServiceError('Укажите количество с точностью до тысячных.') from exc
    if quantity < ZERO:
        raise OrderServiceError('Количество должно быть неотрицательным.')

    Order.objects.select_for_update().only('pk').get(pk=order.warehouse_order_id)
    movements = list(goods_order_movements(
        order.warehouse_order_id, nomenclature_ids=[requirement.goods_id], lock=True,
    ))
    movement = next((row for row in movements if row.pk == movement_id), None)
    if movement is None:
        raise PermissionDenied('Движение не относится к комплектующему этого заказа.')
    allocations = list(ComponentAllocation.objects.filter(
        requirement__position__order_id=order_id, requirement__goods_id=requirement.goods_id,
    ).select_for_update(of=('self',)).select_related('requirement__position', 'requirement__goods__kind'))
    target = next((row for row in allocations
                   if row.requirement_id == requirement_id and row.movement_id == movement_id), None)
    previous = target.quantity if target else ZERO
    from .notifications import track_work

    with track_work(order, readiness_changes=True):
        if quantity:
            if not _comparable(requirement) or not _matches(requirement, movement):
                raise OrderServiceError('Требуется действующее списание в единицах известной нормы.')
            if requirement.unit == GoodsKind.Unit.PCS and quantity != quantity.to_integral_value():
                raise OrderServiceError('Укажите целое количество штук.')
            valid = {row.pk: row for row in movements
                     if row.type == GoodsMovement.Type.WRITE_OFF and not row.is_reverted}
            others = [row for row in allocations if row != target
                      and row.movement_id in valid and _matches(row.requirement, valid[row.movement_id])]
            received, _, incompatible = goods_order_usage(movements)
            if (
                quantity + sum(row.quantity for row in others if row.movement_id == movement_id) > goods_amount(movement)
                or quantity + sum(row.quantity for row in others if row.requirement_id == requirement_id) > requirement.quantity
                or quantity + sum(row.quantity for row in others) > received.get(requirement.goods_id, ZERO)
                or requirement.goods_id in incompatible
            ):
                raise OrderServiceError('Распределение превышает подтверждённое списание или потребность.')
            if target is None:
                target = ComponentAllocation(requirement=requirement, movement=movement)
            target.quantity, target.author, target.allocated_at = quantity, actor, timezone.now()
            try:
                target.save()
            except ValidationError as exc:
                raise OrderServiceError('; '.join(exc.messages)) from exc
        elif target:
            target.delete()
    event(order, actor, 'allocate_component',
          {'quantity': str(previous)}, {'requirement_id': requirement_id, 'movement_id': movement_id,
                                        'quantity': str(quantity)})
    return order

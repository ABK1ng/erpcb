"""Готовность по техническому снимку и подтверждённым результатам заказа."""
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction

from django.core.exceptions import PermissionDenied
from django.db.models import BigIntegerField, Case, F, Q, Sum, Value, When
from django.db.models.functions import Coalesce

from orders.models import ComponentAllocation, ExternalProcessing, OrderOperation, OrderPosition, WorkTask
from warehouse.services.order_movements import goods_order_movements

from .components import _allocation_state, _comparable, _component_receipts
from .exceptions import OrderConflict, OrderServiceError


Kind = OrderPosition.Kind
ExternalStatus = ExternalProcessing.Status


def _percent(completed, planned):
    if planned:
        return (Decimal(completed) * 100 / planned).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return None


def _operation_rows(orders):
    return OrderOperation.objects.filter(position__order_id__in=orders).order_by().annotate(
        completed=Case(
            When(Q(external_processing__status=ExternalStatus.RETURNED)
                 | Q(external_processing__isnull=True) & ~Q(area__code='outsourcing'),
                 then=Coalesce('taskitem__completed_quantity', Value(0))),
            default=Value(0), output_field=BigIntegerField(),
        ),
    )


def operation_progress(*, access, order_ids):
    """Доля основных операций для страницы каталога одним агрегирующим запросом."""
    scope = access.filter_orders(category='readiness').filter(pk__in=order_ids).values('pk')
    rows = _operation_rows(scope).values('position__order_id').annotate(
        done=Sum(F('completed')), plan=Sum('planned_quantity'),
    )
    return {row['position__order_id']: _percent(row['done'], row['plan']) for row in rows}


@dataclass(frozen=True)
class OperationReadiness:
    position_id: int
    planned: int
    completed: int
    external_status: str | None
    preauthorized_total: int | None
    execution_known: bool

    @property
    def displayed_completed(self):
        return self.completed if self.execution_known else None

    @property
    def operation_percent(self):
        return _percent(self.completed, self.planned)


@dataclass(frozen=True)
class PositionReadiness:
    kind: str
    parent_id: int | None
    planned_operations: int
    completed_operations: int
    planned_parts: int
    confirmed_parts: int
    possible_parts: int
    assembly_capacity: int | None
    confirmed_assemblies: int
    assembly_state: str
    component_state: str
    component_required: Decimal | None
    component_received: Decimal | None
    open_reworks: int
    reasons: frozenset[str]

    @property
    def operation_percent(self):
        return _percent(self.completed_operations, self.planned_operations)

    @property
    def manufactured_parts(self):
        if self.confirmed_parts == self.possible_parts:
            return self.confirmed_parts
        return None

    @property
    def ready(self):
        return not self.reasons


@dataclass(frozen=True)
class OrderReadiness:
    equipment: PositionReadiness
    positions: dict[int, PositionReadiness]
    operations: dict[int, OperationReadiness]
    external_counts: dict[str, int]

    @property
    def ready_for_inspection(self):
        return self.equipment.ready


def _completion_bounds(operations, count):
    # Для каждой операции известен размер множества выполненных деталей,
    # но неизвестно пересечение этих множеств.
    if not operations:
        return 0, count
    lower = max(0, sum(op.completed for op in operations) - (len(operations) - 1) * count)
    upper = min(op.completed if op.execution_known else count for op in operations)
    return lower, upper


def _branch(kind, parent_id, count, children, operations, direct_reworks, *,
            issues, component_required=None, component_received=None, kits=0):
    reasons = set(issues)
    for child in children:
        reasons.update(child.reasons)
    if any(op.completed < op.planned for op in operations):
        reasons.add('operations_incomplete')
    if any(op.external_status in (ExternalStatus.PLANNED, ExternalStatus.SENT) for op in operations):
        reasons.add('external_pending')
    if any(not op.execution_known for op in operations):
        reasons.add('execution_unknown')

    open_reworks = direct_reworks + sum(child.open_reworks for child in children)
    if open_reworks:
        reasons.add('rework_open')
    own_counts = [op.completed for op in operations]
    component_state = 'not_required'
    if kind == Kind.COMPONENT:
        if component_required is None or component_received is None:
            component_state = 'unknown'
        elif component_received < component_required:
            component_state = 'short'
        else:
            component_state = 'complete'
        if component_state != 'complete':
            reasons.add(f'components_{component_state}')
    elif 'components_unknown' in reasons:
        component_state = 'unknown'
    elif 'components_short' in reasons:
        component_state = 'short'
    elif any(child.component_state == 'complete' for child in children):
        component_state = 'complete'

    assembly_capacity = None
    confirmed_assemblies = 0
    assembly_state = 'not_applicable'
    if kind == Kind.PART:
        confirmed_parts, possible_parts = _completion_bounds(operations, count)
        planned_parts = count
        if not operations:
            reasons.add('part_operations_unknown')
    else:
        planned_parts = sum(child.planned_parts for child in children)
        confirmed_parts = sum(child.confirmed_parts for child in children)
        possible_parts = sum(child.possible_parts for child in children)
    if kind in (Kind.ASSEMBLY, 'equipment'):
        assembly_capacity = kits
        if not children:
            reasons.add('structure_unknown')
        elif assembly_capacity < count:
            reasons.add('assembly_inputs_incomplete')
        confirmed_assemblies = min(
            assembly_capacity, _completion_bounds(operations, count)[0] if operations else count,
        )
        if direct_reworks:
            confirmed_assemblies = 0
        if open_reworks:
            assembly_state = 'rework'
        elif not children:
            assembly_state = 'unknown'
        elif confirmed_assemblies == count:
            assembly_state = 'assembled' if operations else 'no_own_operations'
        elif any(own_counts):
            assembly_state = 'in_progress' if min(own_counts) < count else 'operations_complete'
        else:
            assembly_state = 'ready_to_start' if assembly_capacity else 'waiting_for_inputs'

    return PositionReadiness(
        kind, parent_id, sum(op.planned for op in operations) + sum(c.planned_operations for c in children),
        sum(own_counts) + sum(c.completed_operations for c in children), planned_parts, confirmed_parts,
        possible_parts, assembly_capacity, confirmed_assemblies, assembly_state, component_state,
        component_required, component_received, open_reworks, frozenset(reasons),
    )


def _kits(child, branch, local_reworks):
    if local_reworks:
        return 0
    if child.kind == Kind.PART:
        return int(branch.confirmed_parts // child.quantity)
    if child.kind == Kind.ASSEMBLY:
        return int(branch.confirmed_assemblies // child.quantity)
    if branch.component_received is None or not branch.component_required:
        return 0
    received_fraction = Fraction(branch.component_received) / Fraction(branch.component_required)
    return received_fraction * Fraction(child.effective_quantity) // Fraction(child.quantity)


def _load_readiness(order_id, *, confirmed_unlinked=()):
    """Внутренний расчёт. Команды вызывают после проверки прав под блокировкой заказа."""
    positions = list(_positions([order_id]))
    return _calculate(positions, _operation_rows([order_id]).values_list(*_OPERATION_FIELDS),
                      _open_reworks([order_id]).values_list('assembly_id', 'rework__part_id'),
                      _component_receipts(order_id, positions), confirmed_unlinked=confirmed_unlinked)


_OPERATION_FIELDS = ('pk', 'position_id', 'planned_quantity', 'taskitem__completed_quantity', 'completed',
                     'external_processing__status', 'area__code')


def _positions(order_ids):
    return OrderPosition.objects.filter(order_id__in=order_ids).select_related('requirement__goods__kind').order_by('pk')


def _open_reworks(order_ids):
    return WorkTask.objects.filter(order_id__in=order_ids, is_rework=True).exclude(status=WorkTask.Status.COMPLETED)


def readiness_overview(*, access, order_ids):
    """Корневые состояния нескольких заказов с пакетной загрузкой входных данных."""
    orders = dict(access.filter_orders(category='readiness').filter(pk__in=order_ids).values_list(
        'pk', 'warehouse_order_id',
    ))
    positions, operations, reworks = (defaultdict(list) for _ in range(3))
    requirements, allocations, movements = defaultdict(dict), defaultdict(list), defaultdict(list)
    for position in _positions(orders):
        positions[position.order_id].append(position)
        requirement = getattr(position, 'requirement', None)
        if position.kind == Kind.COMPONENT and requirement and _comparable(requirement):
            requirements[position.order_id][requirement.pk] = requirement
    for order_id, *row in _operation_rows(orders).values_list('position__order_id', *_OPERATION_FIELDS):
        operations[order_id].append(row)
    for order_id, assembly_id, part_id in _open_reworks(orders).values_list('order_id', 'assembly_id', 'rework__part_id'):
        reworks[order_id].append((assembly_id, part_id))
    if requirements:
        for allocation in ComponentAllocation.objects.filter(
            requirement__position__order_id__in=requirements,
        ).annotate(order_pk=F('requirement__position__order_id')):
            allocations[allocation.order_pk].append(allocation)
        for movement in goods_order_movements(
            order_ids=[orders[pk] for pk in requirements],
            nomenclature_ids={row.goods_id for rows in requirements.values() for row in rows.values()},
        ):
            movements[movement.order_id].append(movement)
    return {
        pk: _calculate(positions[pk], operations[pk], reworks[pk], _allocation_state(
            requirements[pk], allocations[pk], movements[warehouse_id],
        )[0]).equipment
        for pk, warehouse_id in orders.items()
    }


def _calculate(position_rows, operation_data, open_reworks, receipts, *, confirmed_unlinked=()):
    positions = {position.pk: position for position in position_rows}
    children = defaultdict(list)
    for position in position_rows:
        children[position.parent_id].append(position)

    operation_rows = defaultdict(list)
    operations = {}
    external_counts = defaultdict(int)
    for pk, position_id, plan, done, completed, external, area in operation_data:
        if not external and area == 'outsourcing':
            external = 'untracked'
        if external:
            external_counts[external] += 1
        operation_rows[position_id].append((pk, plan, completed, external, done is not None))

    reworks = defaultdict(int)
    for assembly_id, part_id in open_reworks:
        reworks[part_id if part_id is not None else assembly_id] += 1

    order = [None]
    pending = deque(children[None])
    while pending:
        position = pending.popleft()
        order.append(position.pk)
        pending.extend(children[position.pk])
    if len(order) != len(positions) + 1:
        raise OrderServiceError('Технический снимок содержит несвязанные позиции.')

    branches = {}
    for pk in reversed(order):
        position = positions.get(pk)
        kind = position.kind if position else 'equipment'
        count = int(position.effective_quantity) if position and kind != Kind.COMPONENT else 1
        child_positions = children[pk]
        kits = min((_kits(child, branches[child.pk], reworks[child.pk]) for child in child_positions), default=0)
        kits = min(kits, count)
        rows = operation_rows[pk]
        own = []
        for op_id, plan, completed, external, has_item in rows:
            limit = None
            if len(rows) == 1 and has_item and external is None:
                if kind == Kind.PART:
                    limit = plan
                elif child_positions:
                    limit = kits
                if reworks[pk] and limit is not None:
                    limit = 0
            known = external != 'untracked' and has_item
            operation = OperationReadiness(pk, plan, completed, external, limit, known)
            operations[op_id] = operation
            own.append(operation)

        requirement = getattr(position, 'requirement', None)
        required = received = None
        issues = set()
        if kind == Kind.PART:
            if requirement is None or requirement.quantity is None or not requirement.unit:
                issues.add('material_norm_unknown')
            if requirement is None or not (requirement.goods_id or requirement.metal_id):
                issues.add('material_unlinked')
        elif kind == Kind.COMPONENT:
            if requirement and requirement.unit:
                required = requirement.quantity
            if required is not None and requirement.goods_id:
                received = receipts.get(pk)
            if not requirement or not requirement.goods_id:
                if pk in confirmed_unlinked:
                    required = received = required or position.effective_quantity
                else:
                    issues.add('component_unlinked')
        branches[pk] = _branch(
            kind, position.parent_id if position else None, count, [branches[c.pk] for c in child_positions],
            own, reworks[pk], issues=issues, component_required=required,
            component_received=received, kits=kits,
        )
    return OrderReadiness(branches.pop(None), branches, operations, dict(external_counts))


def order_readiness(*, actor, order_id):
    """Сводка без заданий, персональных результатов и трудозатрат."""
    from .access import OrderAccess

    orders = OrderAccess.for_user(actor).filter_orders(category='readiness').filter(pk=order_id)
    for _ in range(2):
        revision = orders.values_list('revision', flat=True).first()
        if revision is None:
            raise PermissionDenied('Готовность заказа недоступна.')
        result = _load_readiness(order_id)
        if orders.filter(revision=revision).exists():
            return result
    raise OrderConflict('Заказ изменился во время расчёта. Повторите запрос.')

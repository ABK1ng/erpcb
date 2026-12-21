"""Приёмка, хранение и отгрузка готового оборудования."""
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from orders.models import Inspection, ProductionOrder
from orders.services.access import OrderAccess
from orders.services.common import concurrency_errors, event, lock_order
from orders.services.exceptions import OrderServiceError
from orders.services.lifecycle import _transition_locked
from warehouse.models import FinishedEquipment, StorageLocation, WarehouseOperation
from warehouse.permissions import WarehousePermissions


Status = ProductionOrder.Status


def list_finished_equipment(*, actor):
    access = OrderAccess.for_user(actor)
    stores = _warehouse_scope(access, actor, WarehouseOperation.VIEW_GOODS)
    return FinishedEquipment.objects.filter(
        order__in=access.filter_orders(category='shipping'), location__warehouse__in=stores,
        order__status__in=(Status.STORED, Status.SHIPPED),
    ).order_by('-order__stored_at', '-pk').values(
        'id', 'order_id', 'location_id', 'received_by_id', 'shipped_by_id', revision=F('order__revision'),
        number=F('order__warehouse_order__number'), equipment=F('order__equipment_name'),
        customer=F('order__customer'), purpose=F('order__purpose'), status=F('order__status'),
        received_at=F('order__stored_at'), shipped_at=F('order__shipped_at'),
        planned_shipping=F('order__planned_shipping'), warehouse_id=F('location__warehouse_id'),
        warehouse_name=F('location__warehouse__name'), location_code=F('location__code'),
        location_name=F('location__name'),
        parent_code=F('location__parent__code'), rack_code=F('location__parent__parent__code'),
    )


def _warehouse_scope(access, actor, operation):
    return access.warehouse_scope(operation) & WarehousePermissions(actor).warehouses(operation)


def finished_equipment_visible(*, actor, access=None):
    access = access or OrderAccess.for_user(actor)
    return (
        access.allows('shipping') and _warehouse_scope(access, actor, WarehouseOperation.VIEW_GOODS).exists()
        or access.allows('receive') and _warehouse_scope(access, actor, WarehouseOperation.RECEIVE_GOODS).exists()
    )


def pending_finished_equipment(*, actor):
    access = OrderAccess.for_user(actor)
    orders = access.filter_orders(category='shipping').filter(status=Status.ACCEPTED, stored_at=None)
    if not can_receive_finished_equipment(actor=actor, access=access):
        return orders.none()
    return orders


def can_receive_finished_equipment(*, actor, access):
    return access.allows('receive') and _warehouse_scope(access, actor, WarehouseOperation.RECEIVE_GOODS).filter(
        is_active=True,
    ).exists()


def finished_destinations(*, actor, order, source=None):
    access = OrderAccess.for_user(actor)
    access.require('move_finished' if source else 'receive', order.pk)
    receivers = _warehouse_scope(access, actor, WarehouseOperation.RECEIVE_GOODS)
    scope = Q(warehouse__in=receivers)
    if source:
        _require_warehouse(access, actor, WarehouseOperation.WRITE_OFF_GOODS, source.warehouse_id)
        scope |= Q(warehouse_id=source.warehouse_id)
    return StorageLocation.objects.filter(
        scope, is_active=True, warehouse__is_active=True,
    ).filter(
        Q(parent=None) | Q(parent__is_active=True, parent__warehouse_id=F('warehouse_id')),
        Q(parent__parent=None) | Q(parent__parent__is_active=True, parent__parent__warehouse_id=F('warehouse_id')),
    ).exclude(pk=source.pk if source else None).select_related('warehouse', 'parent__parent')


def writable_finished_warehouses(*, actor):
    return _warehouse_scope(OrderAccess.for_user(actor), actor, WarehouseOperation.WRITE_OFF_GOODS)


def visible_finished_warehouses(*, actor):
    return _warehouse_scope(OrderAccess.for_user(actor), actor, WarehouseOperation.VIEW_GOODS)


def _require_warehouse(access, actor, operation, warehouse_id):
    if not _warehouse_scope(access, actor, operation).filter(pk=warehouse_id).exists():
        raise PermissionDenied('Операция с готовой продукцией на этом складе недоступна.')


def _destination(location_id):
    location = None
    if type(location_id) is int and location_id > 0:
        location = StorageLocation.objects.select_related('warehouse', 'parent__parent').filter(pk=location_id).first()
    if not location or not location.warehouse.is_active:
        raise OrderServiceError('Выберите действующее место хранения.')
    for node in (location, location.parent, location.parent.parent if location.parent else None):
        if node is None:
            break
        if not node.is_active or node.warehouse_id != location.warehouse_id:
            raise OrderServiceError('Выберите действующее место хранения.')
    return location


def _accepted_inspection(order):
    inspection = order.inspections.order_by('-number').first()
    if not inspection or inspection.status != Inspection.Status.ACCEPTED:
        raise OrderServiceError('Требуется положительное решение ОТК.')
    return inspection


def _stored_equipment(order):
    equipment = FinishedEquipment.objects.filter(order=order).select_related('location').first()
    if not equipment or not order.stored_at or equipment.shipped_by_id or order.shipped_at:
        raise OrderServiceError('Оборудование должно быть принято на склад и ожидать отгрузки.')
    return equipment


def _location_info(location):
    return {'location': location.pk, 'warehouse': location.warehouse_id}


@concurrency_errors
@transaction.atomic
def receive_finished_equipment(*, actor, order_id, expected_revision, location_id):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('receive', order)
    location = _destination(location_id)
    _require_warehouse(access, actor, WarehouseOperation.RECEIVE_GOODS, location.warehouse_id)
    inspection = _accepted_inspection(order)
    if order.stored_at or FinishedEquipment.objects.filter(order=order).exists():
        raise OrderServiceError('Оборудование уже принято на склад.')
    equipment = FinishedEquipment.objects.create(order=order, location=location, received_by=actor)
    event(order, actor, 'finished_equipment_received', {}, {
        'equipment': equipment.pk, 'inspection': inspection.pk, 'status': Status.STORED, **_location_info(location),
    })
    return _transition_locked(order, actor, Status.STORED, stored_at=timezone.now())


@concurrency_errors
@transaction.atomic
def move_finished_equipment(*, actor, order_id, expected_revision, location_id):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('move_finished', order)
    equipment = _stored_equipment(order)
    source = equipment.location
    _require_warehouse(access, actor, WarehouseOperation.WRITE_OFF_GOODS, source.warehouse_id)
    destination = _destination(location_id)
    if source.warehouse_id != destination.warehouse_id:
        _require_warehouse(access, actor, WarehouseOperation.RECEIVE_GOODS, destination.warehouse_id)
    if source.pk == destination.pk:
        raise OrderServiceError('Выберите новое место хранения.')
    equipment.location = destination
    equipment.save(update_fields=['location'])
    event(order, actor, 'finished_equipment_moved', _location_info(source), {
        'equipment': equipment.pk, **_location_info(destination),
    })
    return order


@concurrency_errors
@transaction.atomic
def ship_finished_equipment(*, actor, order_id, expected_revision):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('ship', order)
    equipment = _stored_equipment(order)
    _require_warehouse(access, actor, WarehouseOperation.WRITE_OFF_GOODS, equipment.location.warehouse_id)
    inspection = _accepted_inspection(order)
    equipment.shipped_by = actor
    equipment.save(update_fields=['shipped_by'])
    event(order, actor, 'finished_equipment_shipped', {'status': Status.STORED}, {
        'equipment': equipment.pk, 'inspection': inspection.pk, 'status': Status.SHIPPED,
        **_location_info(equipment.location),
    })
    return _transition_locked(order, actor, Status.SHIPPED, shipped_at=timezone.now())

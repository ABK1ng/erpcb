"""Доступ к связанным заказам из действующих складских операций."""
from django.db.models import Q

from warehouse.models import Order


def warehouse_orders(access, *operations, warehouse_id=None):
    from orders.services.access import OrderAccess

    orders = OrderAccess.for_user(access.user)
    permitted = Q(production_order__isnull=True)
    for operation in operations:
        if not access.allows(operation, warehouse_id):
            continue
        # Все складские категории распространяются на заказы целиком. Область
        # склада проверяем один раз, а не по каждому элементу селектора.
        visible = orders.filter_orders(category='write_offs')
        warehouses = orders.warehouse_scope(operation) & access.warehouses(operation)
        if warehouse_id is not None:
            warehouses = warehouses.filter(pk=warehouse_id)
        if warehouses.exists():
            permitted |= Q(production_order__in=visible)
    return Order.objects.filter(permitted)


def require_order_operation(actor, order, operation, warehouse_id):
    from django.core.exceptions import PermissionDenied
    from warehouse.permissions import WarehousePermissions

    if order is None:
        return
    access = WarehousePermissions(actor)
    if not warehouse_orders(access, operation, warehouse_id=warehouse_id).filter(pk=order.pk).exists():
        raise PermissionDenied('Складская операция по этому заказу недоступна.')


def journal_movements(queryset, access, operation):
    from orders.services.access import OrderAccess

    orders = OrderAccess.for_user(access.user)
    visible = orders.filter_orders(category='write_offs')
    warehouses = orders.warehouse_scope(operation)
    return queryset.filter(
        Q(order__production_order__isnull=True)
        | Q(order__production_order__in=visible, warehouse__in=warehouses),
        warehouse__in=access.warehouses(operation),
    )

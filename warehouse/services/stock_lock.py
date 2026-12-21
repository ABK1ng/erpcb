from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import F

from warehouse.models import InventorySession, Warehouse


def lock_warehouse(warehouse_id):
    warehouses = Warehouse.objects.filter(pk=warehouse_id)
    if connection.vendor == 'sqlite':
        # SQLite ignores SELECT FOR UPDATE. Acquire its write lock before reading stock.
        warehouses.update(is_active=F('is_active'))
    return warehouses.select_for_update().first()


def require_stock_available(warehouse_id):
    warehouse = lock_warehouse(warehouse_id)
    if warehouse is None:
        raise ValidationError('Остаток недоступен. Выберите другую позицию.')
    if InventorySession.objects.filter(warehouse=warehouse, status=InventorySession.Status.OPEN).exists():
        raise ValidationError('Склад закрыт на инвентаризацию. Операция доступна после её завершения.')
    return warehouse

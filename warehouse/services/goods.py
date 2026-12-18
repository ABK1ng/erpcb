from django.core.exceptions import ValidationError
from django.db import transaction

from warehouse.models import GoodsKind, GoodsMovement, GoodsPiece, WarehouseOperation as Operation
from warehouse.permissions import WarehousePermissions

from .order_access import require_order_operation
from .stock_lock import require_stock_available


def validate_amount(unit, quantity, length_mm):
    if unit == GoodsKind.Unit.M:
        if length_mm is None or length_mm <= 0 or quantity is not None:
            raise ValidationError("Введите положительную длину товара в миллиметрах.")
    elif quantity is None or quantity <= 0 or length_mm is not None:
        raise ValidationError("Введите положительное количество товара.")
    elif unit == GoodsKind.Unit.PCS and quantity != quantity.to_integral_value():
        raise ValidationError("Количество в штуках должно быть целым.")


def record_movement(piece, movement_type, quantity, length_mm, user_ref, order, comment):
    movement = GoodsMovement(
        type=movement_type, nomenclature=piece.nomenclature, warehouse=piece.warehouse,
        quantity=quantity, length_mm=length_mm, user_ref=user_ref, order=order, comment=comment,
    )
    movement.full_clean()
    movement.save()
    return movement


@transaction.atomic
def receive_goods(*, nomenclature, warehouse, storage_location, quantity, length_mm, user_ref, order, comment):
    WarehousePermissions(user_ref).require(Operation.RECEIVE_GOODS, warehouse.pk)
    require_order_operation(user_ref, order, Operation.RECEIVE_GOODS, warehouse.pk)
    require_stock_available(warehouse.pk)
    unit = nomenclature.unit
    validate_amount(unit, quantity, length_mm)
    individual = nomenclature.is_returnable and unit == GoodsKind.Unit.PCS
    count = int(quantity) if individual else 1
    if count > 1000:
        raise ValidationError("За одну приёмку можно добавить до 1000 единиц возвратного товара.")

    stock = {
        'nomenclature': nomenclature, 'warehouse': warehouse, 'storage_location': storage_location,
        'quantity': 1 if individual else quantity, 'length_mm': length_mm, 'created_by': user_ref,
    }
    piece = GoodsPiece(**stock)
    piece.full_clean()
    GoodsPiece.objects.bulk_create([GoodsPiece(**stock) for _ in range(count)])
    return record_movement(piece, GoodsMovement.Type.RECEIPT, quantity, length_mm, user_ref, order, comment)


@transaction.atomic
def write_off_goods(*, piece_id, quantity, length_mm, user_ref, order, comment):
    warehouse_id = GoodsPiece.objects.filter(pk=piece_id).values_list('warehouse_id', flat=True).first()
    if warehouse_id is not None:
        WarehousePermissions(user_ref).require(Operation.WRITE_OFF_GOODS, warehouse_id)
        require_order_operation(user_ref, order, Operation.WRITE_OFF_GOODS, warehouse_id)
    warehouse = require_stock_available(warehouse_id)
    piece = (
        GoodsPiece.objects.select_for_update(of=('self',))
        .select_related('nomenclature__kind', 'warehouse')
        .filter(
            pk=piece_id, warehouse=warehouse, issued_to__isnull=True, issued_at__isnull=True, warehouse__is_active=True,
        )
        .first()
    )
    if piece is None:
        raise ValidationError("Остаток недоступен. Выберите другую позицию.")

    if quantity is None and length_mm is None:
        quantity, length_mm = piece.quantity, piece.length_mm
    validate_amount(piece.nomenclature.unit, quantity, length_mm)
    field = 'length_mm' if length_mm is not None else 'quantity'
    amount = length_mm if length_mm is not None else quantity
    available = getattr(piece, field)
    if available is None or amount > available:
        raise ValidationError("Недостаточно товара в выбранном остатке.")

    movement = record_movement(piece, GoodsMovement.Type.WRITE_OFF, quantity, length_mm, user_ref, order, comment)
    if amount == available:
        piece.delete()
    else:
        setattr(piece, field, available - amount)
        piece.save(update_fields=[field])
    return movement

"""Сервис приёма металла на склад."""
import uuid
from decimal import Decimal

from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction

from warehouse.models import MetalPiece, MetalMovement

from .metal_calc import kg_to_mm, mm_to_kg
from .stock_lock import require_stock_available


@transaction.atomic
def receive_piece(
    *,
    nomenclature,
    warehouse,
    dims: dict,
    user: AbstractBaseUser,
    storage_location=None,
    comment: str = '',
    batch_id=None,
) -> MetalPiece:
    """Принять кусок металла на склад.

    Параметры:
      nomenclature — MetalNomenclature
      warehouse — Warehouse
      dims — dict с размерами:
        * погонаж: {'length_mm': 6000}
        * лист:    {'width_mm': 3000, 'height_mm': 1500}
        * кг:      {'weight_kg': 50}   → length_mm считается
      user — имя/username (строка)
      storage_location — StorageLocation или None
      comment — комментарий
      batch_id — идентификатор партии (одна отправка формы). Если не передан,
                 генерируется автоматически, так что каждый вызов — своя партия.

    Возвращает созданный MetalPiece.
    """
    if not user:
        raise ValidationError('Не указан пользователь (user)')
    require_stock_available(warehouse.pk)
    if batch_id is None:
        batch_id = uuid.uuid4()

    is_sheet = nomenclature.kind.name == 'Лист'
    is_kg = nomenclature.arrival_unit == 'kg'

    length_mm = None
    width_mm = None
    height_mm = None
    weight_kg = None

    if is_kg:
        raw_weight = dims.get('weight_kg')
        if raw_weight is None:
            raise ValidationError('Для кг-номенклатуры обязателен weight_kg')
        weight_kg = Decimal(str(raw_weight))
        if weight_kg <= 0:
            raise ValidationError('Вес должен быть > 0')
        length_mm = kg_to_mm(weight_kg, nomenclature)
        if length_mm <= 0:
            raise ValidationError('Пересчитанная длина получилась ≤ 0')

    elif is_sheet:
        width_mm = dims.get('width_mm')
        height_mm = dims.get('height_mm')
        if not width_mm or not height_mm:
            raise ValidationError('Для листа обязательны width_mm и height_mm')
        width_mm = int(width_mm)
        height_mm = int(height_mm)
        if width_mm <= 0 or height_mm <= 0:
            raise ValidationError('Габариты листа должны быть > 0')

    else:
        length_mm = dims.get('length_mm')
        if not length_mm:
            raise ValidationError('Для погонажа обязателен length_mm')
        length_mm = int(length_mm)
        if length_mm <= 0:
            raise ValidationError('Длина должна быть > 0')

    piece = MetalPiece(
        nomenclature=nomenclature,
        warehouse=warehouse,
        storage_location=storage_location,
        length_mm=length_mm,
        width_mm=width_mm,
        height_mm=height_mm,
        weight_kg=weight_kg,
        created_by=user,
    )
    piece.full_clean()
    piece.save()

    # Движение-приход
    movement = MetalMovement(
        type=MetalMovement.Type.RECEIPT,
        nomenclature=nomenclature,
        warehouse=warehouse,
        length_mm=length_mm if length_mm else 1,
        width_mm=width_mm,
        height_mm=height_mm,
        weight_kg=weight_kg,
        batch_id=batch_id,
        user_ref=user,
        comment=comment,
    )
    movement.full_clean()
    movement.save()

    return piece


def receive_pieces_batch(
    *,
    nomenclature,
    warehouse,
    user: AbstractBaseUser,
    items: list[dict],
    storage_location=None,
    comment: str = '',
    batch_id=None,
) -> list[MetalPiece]:
    """Приём нескольких кусков за раз (например, 10 листов одного размера).

    items — список dict с размерами, как в receive_piece.
    Все куски принимаются в одной транзакции.
    """
    batch_id = batch_id or uuid.uuid4()
    return [
        receive_piece(
            nomenclature=nomenclature,
            warehouse=warehouse,
            dims=d,
            user=user,
            storage_location=storage_location,
            comment=comment,
            batch_id=batch_id,
        )
        for d in items
    ]

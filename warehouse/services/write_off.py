"""Сервис списания металла."""
from django.contrib.auth.base_user import AbstractBaseUser
from django.core.exceptions import ValidationError
from django.db import transaction

from warehouse.models import MetalPiece, MetalMovement, WarehouseOperation

from .metal_calc import mm_to_kg
from .order_access import require_order_operation
from .stock_lock import require_stock_available


@transaction.atomic
def write_off_piece(
    *,
    piece: MetalPiece,
    remaining: dict | None = None,
    sheet_cut: tuple[int, int] | None = None,
    user: AbstractBaseUser,
    order=None,
    comment: str = '',
) -> list[MetalMovement]:
    """Списать металл с куска.

    При sheet_cut списывается прямоугольник из угла листа.

    remaining — dict с новыми размерами:
        * погонаж: {'length_mm': 4000}
        * лист:    {'width_mm': 2000, 'height_mm': 1500}
        * кг:      {'length_mm': 4000}   (вес пересчитается)

    Возвращает движения списания и, при необходимости, отходов.
    """
    if not user:
        raise ValidationError('Не указан пользователь (user)')

    require_order_operation(user, order, WarehouseOperation.WRITE_OFF_METAL, piece.warehouse_id)
    require_stock_available(piece.warehouse_id)
    piece = MetalPiece.objects.select_for_update(of=('self',)).select_related(
        'nomenclature__kind', 'nomenclature__mark'
    ).filter(pk=piece.pk, warehouse_id=piece.warehouse_id).first()
    if piece is None:
        raise ValidationError('Остаток недоступен. Выберите другую позицию.')

    is_sheet = piece.nomenclature.kind.name == 'Лист'
    is_kg = piece.nomenclature.arrival_unit == 'kg'

    if sheet_cut is not None:
        if not is_sheet:
            raise ValidationError('Размеры прямоугольника применимы только к листу')
        return _write_off_sheet_cut(piece, sheet_cut, user, order, comment)
    if remaining is None:
        raise ValidationError('Укажите размеры остатка')

    movements = []

    if is_sheet:
        new_w = remaining.get('width_mm')
        new_h = remaining.get('height_mm')
        if new_w is None or new_h is None:
            raise ValidationError('Для листа обязательны width_mm и height_mm')
        new_w = int(new_w)
        new_h = int(new_h)
        if new_w < 0 or new_h < 0:
            raise ValidationError('Габариты не могут быть отрицательными')
        if new_w > piece.width_mm or new_h > piece.height_mm:
            raise ValidationError('Остаток больше исходного листа')

        if new_w == piece.width_mm and new_h == piece.height_mm:
            raise ValidationError('Остаток не изменился — списывать нечего')

        # Разность площадей прямоугольников учитываем как две полосы без пересечения.
        strips = (
            ((piece.width_mm - new_w, piece.height_mm), (new_w, piece.height_mm - new_h))
            if new_w and new_h else ((piece.width_mm, piece.height_mm),)
        )
        for width, height in strips:
            if width and height:
                movements.append(_make_write_off(
                    piece=piece, user=user, order=order, comment=comment,
                    length_mm=1, width_mm=width, height_mm=height,
                ))

        piece.width_mm = new_w
        piece.height_mm = new_h

    elif is_kg:
        new_length = remaining.get('length_mm')
        if new_length is None:
            raise ValidationError('Для кг-номенклатуры обязателен length_mm остатка')
        new_length = int(new_length)
        if new_length < 0:
            raise ValidationError('Длина не может быть отрицательной')
        if new_length > piece.length_mm:
            raise ValidationError('Остаток больше исходного куска')
        if new_length == piece.length_mm:
            raise ValidationError('Остаток не изменился — списывать нечего')

        cut_length = piece.length_mm - new_length
        cut_weight = mm_to_kg(cut_length, piece.nomenclature)

        movement = _make_write_off(
            piece=piece, user=user, order=order, comment=comment,
            length_mm=cut_length, weight_kg=cut_weight,
        )
        movements.append(movement)

        piece.length_mm = new_length
        piece.weight_kg = mm_to_kg(new_length, piece.nomenclature)

    else:
        new_length = remaining.get('length_mm')
        if new_length is None:
            raise ValidationError('Для погонажа обязателен length_mm остатка')
        new_length = int(new_length)
        if new_length < 0:
            raise ValidationError('Длина не может быть отрицательной')
        if new_length > piece.length_mm:
            raise ValidationError('Остаток больше исходного куска')
        if new_length == piece.length_mm:
            raise ValidationError('Остаток не изменился — списывать нечего')

        cut_length = piece.length_mm - new_length
        movement = _make_write_off(
            piece=piece, user=user, order=order, comment=comment,
            length_mm=cut_length,
        )
        movements.append(movement)

        piece.length_mm = new_length

    is_empty = (
        (is_sheet and (piece.width_mm == 0 or piece.height_mm == 0))
        or (not is_sheet and piece.length_mm == 0)
    )
    if is_empty:
        piece.delete()
    elif piece.is_below_threshold:
        movements.append(_make_waste(piece, user, comment, order))
        piece.delete()
    else:
        piece.full_clean()
        piece.save()

    return movements


def _write_off_sheet_cut(piece, cut, user, order, comment):
    width, height = cut
    if not (0 < width <= piece.width_mm and 0 < height <= piece.height_mm):
        raise ValidationError('Размеры отреза должны быть положительными и не больше размеров листа')

    movements = [_make_write_off(
        piece=piece, user=user, order=order, comment=comment,
        length_mm=1, width_mm=width, height_mm=height,
    )]
    # Две непересекающиеся полосы образуют остаток после отреза из угла.
    dimensions = ((piece.width_mm - width, piece.height_mm), (width, piece.height_mm - height))
    kept_original = False
    for rest_width, rest_height in dimensions:
        if not rest_width or not rest_height:
            continue
        remainder = MetalPiece(
            nomenclature=piece.nomenclature, warehouse=piece.warehouse,
            storage_location=piece.storage_location, created_by=piece.created_by,
            width_mm=rest_width, height_mm=rest_height,
        )
        if remainder.is_below_threshold:
            movements.append(_make_waste(remainder, user, comment, order))
        elif not kept_original:
            piece.width_mm, piece.height_mm = rest_width, rest_height
            piece.full_clean()
            piece.save(update_fields=['width_mm', 'height_mm'])
            kept_original = True
        else:
            remainder.full_clean()
            remainder.save()
    if not kept_original:
        piece.delete()
    return movements


def _make_write_off(
    *, piece, user, order, comment,
    length_mm, width_mm=None, height_mm=None, weight_kg=None,
) -> MetalMovement:
    m = MetalMovement(
        type=MetalMovement.Type.WRITE_OFF,
        nomenclature=piece.nomenclature,
        warehouse=piece.warehouse,
        length_mm=length_mm,
        width_mm=width_mm,
        height_mm=height_mm,
        weight_kg=weight_kg,
        order=order,
        user_ref=user,
        comment=comment,
    )
    m.full_clean()
    m.save()
    return m


def _make_waste(piece, user, comment, order) -> MetalMovement:
    """Списать остаток в отходы (кусок стал короче порога)."""
    if piece.nomenclature.kind.name == 'Лист':
        length_mm = 1
        width_mm = piece.width_mm
        height_mm = piece.height_mm
        weight_kg = None
    else:
        length_mm = piece.length_mm
        width_mm = None
        height_mm = None
        weight_kg = piece.weight_kg if piece.nomenclature.arrival_unit == 'kg' else None

    m = MetalMovement(
        type=MetalMovement.Type.WASTE,
        nomenclature=piece.nomenclature,
        warehouse=piece.warehouse,
        length_mm=length_mm,
        width_mm=width_mm,
        height_mm=height_mm,
        weight_kg=weight_kg,
        order=order if order and hasattr(order, 'production_order') else None,
        user_ref=user,
        comment=(comment + ' [остаток в отходы]').strip() if comment else 'остаток в отходы',
    )
    m.full_clean()
    m.save()
    return m

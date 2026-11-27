"""Сервис массового списания металла (FIFO)."""
from django.db import transaction
from django.core.exceptions import ValidationError
from warehouse.models import MetalPiece, MetalMovement

@transaction.atomic
def write_off_total_metal(*, nomenclature, warehouse, total_length_mm, user, order=None, comment=''):
    """Списывает общую длину (мм) с кусков на складе, начиная с самых старых."""
    
    # Проверяем, что не лист и не кг (для них нужна другая логика)
    if nomenclature.kind.name == 'Лист':
        raise ValidationError('Массовое списание листов пока не поддерживается. Используйте поштучное списание.')
    if nomenclature.arrival_unit == 'kg':
        raise ValidationError('Массовое списание кг-металла пока не поддерживается.')

    # Берем куски на складе, сортируем от старых к новым
    pieces = MetalPiece.objects.filter(
        nomenclature=nomenclature, warehouse=warehouse
    ).order_by('created_at', 'id')
    
    total_available = sum(p.length_mm for p in pieces)
    if total_available < total_length_mm:
        raise ValidationError(f'Недостаточно металла. На складе есть только {total_available} мм.')

    remaining_to_cut = total_length_mm
    movements = []

    for piece in pieces:
        if remaining_to_cut <= 0:
            break
            
        cut_length = min(piece.length_mm, remaining_to_cut)
        
        # 1. Создаем движение "Списание"
        mov = MetalMovement(
            type=MetalMovement.Type.WRITE_OFF,
            nomenclature=piece.nomenclature,
            warehouse=piece.warehouse,
            length_mm=cut_length,
            order=order,
            user_ref=user,
            comment=comment,
        )
        mov.full_clean()
        mov.save()
        movements.append(mov)
        
        # 2. Уменьшаем длину куска
        piece.length_mm -= cut_length
        remaining_to_cut -= cut_length
        
        # 3. Проверяем остаток
        if piece.length_mm == 0:
            piece.delete()
        elif piece.is_below_threshold:
            # Если остаток ушел в отходы, создаем движение WASTE
            waste = MetalMovement(
                type=MetalMovement.Type.WASTE,
                nomenclature=piece.nomenclature,
                warehouse=piece.warehouse,
                length_mm=piece.length_mm,
                user_ref=user,
                comment='остаток в отходы',
            )
            waste.full_clean()
            waste.save()
            movements.append(waste)
            piece.delete()
        else:
            piece.full_clean()
            piece.save()

    return movements
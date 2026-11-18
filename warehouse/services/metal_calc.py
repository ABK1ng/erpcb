"""Калькулятор теоретического веса металла.

Используется для кг-номенклатуры (круг/квадрат/труба нержавейки и т.п.),
где приход идёт в килограммах, а учёт — в метрах.
"""
from decimal import Decimal, ROUND_HALF_UP

from django.core.exceptions import ValidationError

# Высокая точность для промежуточных вычислений
PI = Decimal('3.14159265358979323846')
SQRT3 = Decimal('1.73205080756887729353')

MM_PER_M = 1000


def calc_weight_per_m(nomenclature) -> Decimal:
    """Теоретический вес 1 метра в кг.

    Формула: площадь_сечения_мм² × плотность_г_см³ / 1000 = кг/м.
    """
    if nomenclature.arrival_unit != 'kg':
        raise ValidationError(
            'Калькулятор применяется только к кг-номенклатуре'
        )

    density = nomenclature.mark.density_g_cm3
    if density is None:
        raise ValidationError(
            f'У марки «{nomenclature.mark.name}» не задана плотность'
        )
    density = Decimal(density)

    kind = nomenclature.kind.name

    if kind == 'Круг':
        d = _dec(nomenclature.diameter_mm, 'diameter_mm')
        weight = PI * d * d * density / Decimal(4000)

    elif kind == 'Квадрат':
        side = _dec(nomenclature.width_mm, 'width_mm')
        weight = side * side * density / Decimal(1000)

    elif kind == 'Шестигранник':
        a = _dec(nomenclature.width_mm, 'width_mm')
        weight = (SQRT3 / Decimal(2)) * a * a * density / Decimal(1000)

    elif kind == 'Труба':
        D = _dec(nomenclature.diameter_mm, 'diameter_mm')
        wall = _dec(nomenclature.thickness_mm, 'thickness_mm')
        weight = PI * wall * (D - wall) * density / Decimal(1000)

    elif kind == 'Профиль':
        W = _dec(nomenclature.width_mm, 'width_mm')
        H = _dec(nomenclature.height_mm, 'height_mm')
        wall = _dec(nomenclature.thickness_mm, 'thickness_mm')
        weight = (
            Decimal(2) * wall * (W + H - Decimal(2) * wall)
            * density / Decimal(1000)
        )

    else:
        raise ValidationError(f'Калькулятор не поддерживает вид «{kind}»')

    return weight.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)


def kg_to_mm(weight_kg, nomenclature) -> int:
    """Пересчитать вес в длину (мм), округление до мм."""
    weight_per_m = nomenclature.weight_per_m_kg
    if not weight_per_m:
        raise ValidationError('Не рассчитан weight_per_m_kg у номенклатуры')

    weight_kg = Decimal(weight_kg)
    if weight_kg <= 0:
        raise ValidationError('Вес должен быть > 0')

    length_m = weight_kg / Decimal(weight_per_m)
    length_mm = int((length_m * MM_PER_M).quantize(
        Decimal('1'), rounding=ROUND_HALF_UP
    ))
    return length_mm


def mm_to_kg(length_mm: int, nomenclature) -> Decimal:
    """Пересчитать длину (мм) в вес (кг), округление до 3 знаков."""
    weight_per_m = nomenclature.weight_per_m_kg
    if not weight_per_m:
        raise ValidationError('Не рассчитан weight_per_m_kg у номенклатуры')

    if length_mm < 0:
        raise ValidationError('Длина не может быть отрицательной')

    weight = (Decimal(length_mm) / MM_PER_M) * Decimal(weight_per_m)
    return weight.quantize(Decimal('0.001'), rounding=ROUND_HALF_UP)


def _dec(value, field_name):
    """Приводит значение к Decimal с проверкой на None."""
    if value is None:
        raise ValidationError(f'Не заполнено поле «{field_name}»')
    return Decimal(value)
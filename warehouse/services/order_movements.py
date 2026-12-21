"""Действительный расход по складскому журналу."""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Exists, OuterRef

from warehouse.models import GoodsKind, GoodsMovement, MetalMovement


ZERO = Decimal(0)


def goods_amount(movement):
    if movement.nomenclature.unit == GoodsKind.Unit.M:
        return Decimal(movement.length_mm) / 1000 if movement.length_mm is not None else None
    return movement.quantity


def goods_order_movements(order_id=None, *, order_ids=None, warehouses=None, nomenclature_ids=None, lock=False):
    rows = GoodsMovement.objects.filter(
        type__in=(GoodsMovement.Type.WRITE_OFF, GoodsMovement.Type.WASTE,
                  GoodsMovement.Type.ISSUE, GoodsMovement.Type.RETURN),
    )
    rows = rows.filter(order_id=order_id) if order_ids is None else rows.filter(order_id__in=order_ids)
    if warehouses is not None:
        rows = rows.filter(warehouse__in=warehouses)
    if nomenclature_ids is not None:
        rows = rows.filter(nomenclature_id__in=nomenclature_ids)
    # Возврат, отменяющий уже исключённое списание, не вычитается повторно.
    reversals = GoodsMovement.objects.filter(reverted_by_id=OuterRef('pk'), is_reverted=True)
    rows = rows.annotate(is_correction=Exists(reversals)).select_related(
        'nomenclature__kind', 'nomenclature__spec__kind', 'nomenclature__spec__mark',
    ).order_by('pk')
    return rows.select_for_update(of=('self',)) if lock else rows


def goods_order_usage(rows):
    """Чистое списание и отходы из отдельных движений, в единицах номенклатуры."""
    written, waste, returned, issued, tool_returns = (defaultdict(Decimal) for _ in range(5))
    incompatible = set()
    for row in rows:
        if row.is_reverted or row.type == GoodsMovement.Type.RETURN and row.is_correction:
            continue
        key = row.nomenclature_id
        quantity = goods_amount(row)
        if quantity is None or quantity <= ZERO:
            incompatible.add(key)
            continue
        tool = key, row.issued_to
        if row.type == GoodsMovement.Type.WRITE_OFF:
            written[key] += quantity
        elif row.type == GoodsMovement.Type.WASTE:
            waste[key] += quantity
        elif row.type == GoodsMovement.Type.ISSUE:
            issued[tool] += quantity
        elif row.nomenclature.is_returnable or row.issued_to:
            tool_returns[tool] += quantity
        else:
            returned[key] += quantity
    # Журнал допускает возврат с указанием сотрудника. Сначала закрываем его
    # выдачи по тому же заказу, остаток возврата относится к расходу.
    for tool, quantity in tool_returns.items():
        returned[tool[0]] += max(ZERO, quantity - issued[tool])
    for key in written.keys() | returned.keys():
        written[key] = max(ZERO, written[key] - returned[key])
    return dict(written), dict(waste), incompatible


def metal_order_movements(order_id=None, *, order_ids=None, warehouses=None):
    rows = MetalMovement.objects.filter(
        is_reverted=False, type__in=(MetalMovement.Type.WRITE_OFF, MetalMovement.Type.WASTE),
    )
    rows = rows.filter(order_id=order_id) if order_ids is None else rows.filter(order_id__in=order_ids)
    if warehouses is not None:
        rows = rows.filter(warehouse__in=warehouses)
    return rows.select_related('nomenclature__kind', 'nomenclature__type', 'nomenclature__mark').order_by()

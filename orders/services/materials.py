"""Ведомость потребности по снимку и действующим складским данным."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal

from django.core.exceptions import ValidationError

from orders.models import OrderPosition, ProductionOrder
from warehouse.models import GoodsKind, MetalMovement, Warehouse, WarehouseOperation as Operation
from warehouse.permissions import WarehousePermissions
from warehouse.services.metal_calc import calc_weight_per_m
from warehouse.services.order_movements import (
    ZERO, goods_order_movements, goods_order_usage, metal_order_movements,
)
from warehouse.services.stock import goods_balances, metal_balances

from .access import OrderAccess


@dataclass(frozen=True)
class MaterialRow:
    names: tuple[tuple[str, str], ...]
    catalog: str | None
    nomenclature_id: int | None
    nomenclature: str | None
    unit: str
    required: Decimal | None
    written_off: Decimal | None
    waste: Decimal | None
    stock: Decimal | None
    remaining: Decimal | None
    deficit: Decimal | None
    overrun: Decimal | None
    component_required: Decimal | None
    component_received: Decimal | None
    issues: frozenset[str]

    @property
    def actual(self):
        return self.written_off + self.waste if self.written_off is not None and self.waste is not None else None


def _weight_per_m(metal):
    if metal.kind.name != 'Лист' and metal.arrival_unit == 'kg':
        try:
            return metal.weight_per_m_kg or calc_weight_per_m(metal)
        except ValidationError:
            return None
    return None


def _metal_units(metal, factor):
    if metal.kind.name == 'Лист':
        return ('pcs',)
    if factor or metal.arrival_unit == 'kg':
        return ('m', 'kg')
    return ('m',)


def _stock_metal(rows, unit, factor):
    total = ZERO
    for row in rows:
        if unit == 'pcs':
            total += row['count']
        elif unit == 'm':
            if row['length_mm'] is None:
                return None
            total += Decimal(row['length_mm'] * row['count']) / 1000
        else:
            unweighed = row['count'] - row['weighed']
            if unweighed and (not factor or row['length_mm'] is None):
                return None
            total += (row['weight'] or ZERO) + (factor or ZERO) * (row['length_mm'] or 0) * unweighed / 1000
    return total


def _movement_metal(rows, unit, factor):
    written = waste = ZERO
    for row in rows:
        if unit == 'pcs':
            amount = Decimal(1)
        elif unit == 'm':
            amount = Decimal(row.length_mm) / 1000
        else:
            amount = row.weight_kg
            if amount is None and factor:
                amount = factor * row.length_mm / 1000
        if amount is None:
            return None, None
        if row.type == MetalMovement.Type.WRITE_OFF:
            written += amount
        else:
            waste += amount
    return written, waste


def _cut_blanks(demand, lengths):
    """Раскладка от длинных заготовок к коротким без сращивания остатков."""
    lengths = Counter(lengths)
    for blank in sorted(demand, reverse=True):
        for length in sorted(lengths):
            per_piece = int(length // blank)
            if not per_piece or not lengths[length]:
                continue
            full, last = divmod(demand[blank], per_piece)
            used = min(full, lengths[length])
            if used:
                lengths[length] -= used
                lengths[length - per_piece * blank] += used
                demand[blank] -= used * per_piece
            if last and used == full and lengths[length]:
                lengths[length] -= 1
                lengths[length - last * blank] += 1
                demand[blank] -= last
            if not demand[blank]:
                break


def _length_deficit(requirements, stock, movements, unit, factor):
    demand = Counter()
    for row in requirements:
        if row.blank_length_mm:
            demand[row.blank_length_mm] += int(row.position.effective_quantity)
    if not demand:
        return ZERO
    cuts = Counter(row.length_mm for row in movements if row.type == MetalMovement.Type.WRITE_OFF)
    _cut_blanks(demand, cuts)
    _cut_blanks(demand, {row['length_mm']: row['count'] for row in stock if row['length_mm']})
    return sum((length * count for length, count in demand.items()), ZERO) * (factor if unit == 'kg' else 1) / 1000


def _names(positions):
    labels = []
    for position in positions:
        source = position.technical_data.get('excel_source') or {}
        metadata = position.technical_data.get('nomenclature_metadata') or {}
        labels.append((position.name, position.drawing_number or source.get('drawing') or metadata.get('reference') or ''))
    return tuple(dict.fromkeys(labels))


def _scopes(access, warehouse_access, order_id, stock, journal):
    visible_stock = access.warehouses(order_id, stock) & warehouse_access.warehouses(stock)
    visible_journal = access.warehouses(order_id, journal) & warehouse_access.warehouses(journal)
    stock_ids = set(visible_stock.values_list('pk', flat=True))
    journal_ids = set(visible_journal.values_list('pk', flat=True))
    return stock_ids, journal_ids


def order_materials(*, actor, order_id):
    """Ведомость руководителя, складские данные по полномочиям или наличие для участника."""
    access = OrderAccess.for_user(actor)
    grants = access.capabilities(order_id)
    if 'materials' not in grants:
        access.require('availability', order_id)
    order = ProductionOrder.objects.only('warehouse_order_id').get(pk=order_id)
    manager = 'material_report' in grants
    production = 'availability' in grants
    stock_ops = ((Operation.VIEW_METAL, Operation.JOURNAL_METAL), (Operation.VIEW_GOODS, Operation.JOURNAL_GOODS))
    all_warehouses = Warehouse.objects.all()
    active = all_warehouses.filter(is_active=True)
    if manager or production:
        metal_stock_scope = goods_stock_scope = active
        metal_journal_scope = goods_journal_scope = None
        metal_full = goods_full = True
    else:
        warehouse_access = WarehousePermissions(actor)
        active_ids = set(active.values_list('pk', flat=True))
        all_ids = set(all_warehouses.values_list('pk', flat=True))
        scopes = [_scopes(access, warehouse_access, order_id, *ops) for ops in stock_ops]
        (metal_stock_ids, metal_journal_scope), (goods_stock_ids, goods_journal_scope) = scopes
        metal_full = active_ids <= metal_stock_ids and all_ids <= metal_journal_scope
        goods_full = active_ids <= goods_stock_ids and all_ids <= goods_journal_scope
        metal_stock_scope = active.filter(pk__in=metal_stock_ids) if metal_stock_ids else None
        goods_stock_scope = active.filter(pk__in=goods_stock_ids) if goods_stock_ids else None

    positions = _material_positions([order_id])
    metals = list(metal_order_movements(order.warehouse_order_id, warehouses=metal_journal_scope))
    goods = list(goods_order_movements(order.warehouse_order_id, warehouses=goods_journal_scope))
    metal_stock, goods_stock = _material_stock(positions, metals, goods, metal_stock_scope, goods_stock_scope)
    return _material_rows(positions, metals, goods, metal_stock, goods_stock, manager=manager,
                          production=production, metal_full=metal_full, goods_full=goods_full,
                          metal_journal=metal_journal_scope is None or bool(metal_journal_scope),
                          goods_journal=goods_journal_scope is None or bool(goods_journal_scope))


def _material_positions(order_ids):
    return list(OrderPosition.objects.filter(order_id__in=order_ids).exclude(
        kind=OrderPosition.Kind.ASSEMBLY,
    ).select_related(
        'requirement__metal__kind', 'requirement__metal__type', 'requirement__metal__mark',
        'requirement__goods__kind', 'requirement__goods__spec__kind', 'requirement__goods__spec__mark',
    ).order_by('pk'))


def _material_stock(positions, metals, goods, metal_scope, goods_scope):
    requirements = [row.requirement for row in positions if hasattr(row, 'requirement')]
    metal_ids = {row.metal_id for row in requirements if row.metal_id} | {row.nomenclature_id for row in metals}
    goods_ids = {row.goods_id for row in requirements if row.goods_id} | {row.nomenclature_id for row in goods}
    return (metal_balances(metal_scope, metal_ids) if metal_scope is not None else None,
            goods_balances(goods_scope, goods_ids) if goods_scope is not None else None)


def _material_rows(positions, metals, goods_rows, metal_stock, goods_stock, *, manager=True, production=True,
                   metal_full=True, goods_full=True, metal_journal=True, goods_journal=True):
    breakdown = defaultdict(list)
    catalogs = {}
    result = []
    for position in positions:
        row = getattr(position, 'requirement', None)
        metal, goods = (row.metal, row.goods) if row else (None, None)
        if metal or goods:
            key = ('metal', metal.pk) if metal else ('goods', goods.pk)
            catalogs[key] = metal or goods
            breakdown[key].append(row)
        else:
            result.append(MaterialRow(
                _names([position]), None, None, None, row.unit if row else '', row.quantity if row else None,
                None, None, None, None, None, None, None, None,
                frozenset({'unlinked'} | ({'unknown_norm'} if row is None or row.quantity is None else set())),
            ))

    metal_rows = defaultdict(list)
    for movement in metals:
        key = 'metal', movement.nomenclature_id
        catalogs.setdefault(key, movement.nomenclature)
        metal_rows[movement.nomenclature_id].append(movement)
    goods_written, goods_waste, incompatible = goods_order_usage(goods_rows)
    for movement in goods_rows:
        if movement.nomenclature_id in goods_written or movement.nomenclature_id in goods_waste or (
            movement.nomenclature_id in incompatible
        ):
            catalogs.setdefault(('goods', movement.nomenclature_id), movement.nomenclature)

    disclose_fact = manager or not production
    for (kind, pk), entry in catalogs.items():
        metal = kind == 'metal'
        factor = _weight_per_m(entry) if metal else None
        units = _metal_units(entry, factor) if metal else (entry.unit,)
        requirements = breakdown[kind, pk]
        comparable_ids = {row.pk for row in requirements if row.quantity is not None and row.unit in units}
        comparable = [row for row in requirements if row.pk in comparable_ids]
        for row in requirements:
            if row.pk in comparable_ids:
                continue
            issues = set()
            if row.quantity is None:
                issues.add('unknown_norm')
            if row.unit not in units:
                issues.add('incompatible_unit')
            result.append(MaterialRow(
                _names([row.position]), kind, pk, entry.name_display, row.unit, row.quantity,
                None, None, None, None, None, None, None, None, frozenset(issues),
            ))

        unit = ('kg' if any(row.unit == 'kg' for row in comparable) else 'm') if metal and factor else units[0]
        if not comparable and metal and entry.arrival_unit == 'kg' and 'kg' in units:
            unit = 'kg'
        if metal and not factor and {row.unit for row in comparable} == {'kg'}:
            unit = 'kg'
        if metal and not factor and len({row.unit for row in comparable}) > 1:
            # Без коэффициента эти нормы нельзя объединить или поделить между ними факт.
            for row in comparable:
                result.append(MaterialRow(
                    _names([row.position]), kind, pk, entry.name_display, row.unit, row.quantity,
                    None, None, None, None, None, None, None, None, frozenset({'incompatible_unit'}),
                ))
            comparable = []
        required = sum((row.quantity * factor if unit == 'kg' and row.unit == 'm' else row.quantity
                        for row in comparable), ZERO) if comparable else None
        full = metal_full if metal else goods_full
        if metal:
            rows = metal_stock.get(pk, ()) if metal_stock is not None else ()
            stock = _stock_metal(rows, unit, factor) if metal_stock is not None else None
            written, waste = _movement_metal(metal_rows[pk], unit, factor)
            seen_journal = metal_journal
        else:
            stock = goods_stock.get(pk, ZERO) if goods_stock is not None else None
            written, waste = goods_written.get(pk, ZERO), goods_waste.get(pk, ZERO)
            if pk in incompatible:
                written = waste = None
            seen_journal = goods_journal

        issues = set()
        remaining = deficit = overrun = None
        if not full:
            issues.add('warehouse_scope')
        if len(requirements) != len(comparable):
            issues.add('incomplete_norm')
        if written is None or stock is None and (metal_stock if metal else goods_stock) is not None:
            issues.add('incompatible_warehouse_data')
        if required is not None and written is not None and full:
            fact = written + waste
            remaining = max(ZERO, required - written)
            if 'incomplete_norm' not in issues:
                overrun = max(ZERO, fact - required)
            if stock is not None:
                deficit = max(ZERO, remaining - stock)
                if metal:
                    cut_deficit = _length_deficit(comparable, rows, metal_rows[pk], unit, factor)
                    if cut_deficit > deficit:
                        deficit = cut_deficit
                        issues.add('insufficient_blank_length')

        component_required = sum((row.quantity for row in comparable
                                  if row.position.kind == OrderPosition.Kind.COMPONENT), ZERO) or None
        component_received = written if (
            component_required is not None and component_required == required and not issues
            and full and manager
        ) else None
        if not disclose_fact and not comparable:
            continue
        result.append(MaterialRow(
            _names([row.position for row in comparable]), kind, pk, entry.name_display, unit, required,
            written if disclose_fact and seen_journal else None, waste if disclose_fact and seen_journal else None,
            stock, remaining if disclose_fact else None, deficit, overrun if manager else None,
            component_required, component_received, frozenset(issues),
        ))
    return tuple(result)


def material_deficits(*, access, order_ids):
    """Дефицит на текущих остатках, с независимой оценкой потребности каждого заказа."""
    orders = dict(access.filter_orders(category='material_report').filter(pk__in=order_ids).values_list(
        'pk', 'warehouse_order_id',
    ))
    if not orders:
        return {}
    positions = _material_positions(orders)
    metals = list(metal_order_movements(order_ids=orders.values()))
    goods = list(goods_order_movements(order_ids=orders.values()))
    active = Warehouse.objects.filter(is_active=True)
    stock = _material_stock(positions, metals, goods, active, active)
    by_order, metal_rows, goods_rows = (defaultdict(list) for _ in range(3))
    for row in positions:
        by_order[row.order_id].append(row)
    for row in metals:
        metal_rows[row.order_id].append(row)
    for row in goods:
        goods_rows[row.order_id].append(row)
    return {
        pk: tuple(row for row in _material_rows(by_order[pk], metal_rows[warehouse_id],
                                               goods_rows[warehouse_id], *stock) if row.deficit)
        for pk, warehouse_id in orders.items()
    }

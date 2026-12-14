from decimal import Decimal
from operator import attrgetter

from warehouse.models import GoodsKind

from equipment.models import AssemblyUnit, EquipmentVersion, Part, ProductionOperation, PurchasedComponent
from equipment.services.calculations import _component_groups, _material_groups, _production_area_summary
from equipment.services.structure import _AssemblyTree

from .classifier import PositionType
from .importer import position_source


def preview_composition(analysis, references):
    """Построить состав, который будет записан по результатам анализа."""
    if analysis.workbook is None:
        return None
    workbook_rows = {row.row for row in analysis.workbook.rows}
    invalid = {item.row for item in analysis.errors}
    if invalid - workbook_rows:
        return None
    version = EquipmentVersion()
    nodes, parts, purchases, operations = [], [], [], []
    skipped = 0
    for entry in analysis.positions:
        if entry.source.row in invalid or entry.parent_row in invalid:
            invalid.add(entry.source.row)
            skipped += 1
            continue
        source = position_source(entry, analysis)
        row = entry.source
        fields = {'pk': row.row, 'name': row.name.strip(), 'drawing_number': row.drawing.strip(),
                  'excel_source': source, 'quantity': int(entry.quantity), 'notes': row.notes}
        if entry.is_assembly:
            target = AssemblyUnit(parent_id=entry.parent_row, **fields)
            nodes.append(target)
        elif entry.kind == PositionType.PART:
            target = Part(
                assembly_unit_id=entry.parent_row, material_consumption=entry.consumption,
                consumption_unit=entry.consumption_unit,
                metal_nomenclature=references['metal'].get(entry.nomenclature_id)
                if entry.nomenclature_type == 'metal' else None,
                goods_nomenclature=references['goods'].get(entry.nomenclature_id)
                if entry.nomenclature_type == 'goods' else None, **fields,
            )
            parts.append(target)
        if entry.kind == PositionType.PURCHASED:
            purchases.append(PurchasedComponent(
                pk=row.row, excel_source=source, unit=entry.unit, notes=row.notes,
                assembly_unit_id=row.row if entry.wraps_purchase else entry.parent_row,
                quantity=Decimal(1) if entry.wraps_purchase else entry.quantity,
                goods_nomenclature=references['goods'].get(entry.nomenclature_id),
            ))
        for area_id, description in entry.operations:
            area = references['areas'].get(area_id)
            if area is not None:
                operation = ProductionOperation(area=area, work_description=description)
                if entry.is_assembly:
                    operation.assembly_unit = target
                else:
                    operation.part = target
                operations.append(operation)
    return version, _AssemblyTree(nodes=nodes), parts, purchases, operations, skipped


def preview_reports(analysis, references):
    """Передать неперсистентные позиции в расчёты ведомостей черновика."""
    composition = preview_composition(analysis, references)
    if composition is None:
        return None
    version, tree, parts, purchases, operations, skipped = composition
    material, missing = _material_groups(version, tree, parts)
    purchased = _component_groups(version, tree, purchases)
    production = _production_area_summary(
        version, tree, sorted(operations, key=attrgetter('area.display_order', 'area.name', 'area_id')),
        include_paths=False,
    )
    return {
        'materials': list(material.values()),
        'purchases': list(purchased.values()),
        'production': production,
        'incomplete': {code: [part.pk for part in entries] for code, entries in missing.items()},
        'unlinked_purchases': [item.pk for item in purchases if item.goods_nomenclature_id is None],
        'partial': bool(analysis.errors),
        'skipped': skipped,
    }

"""Снимок версии. Вызывается только внутри транзакции создания заказа."""
from copy import deepcopy
from decimal import Decimal

from equipment.services.calculations import (
    _component_groups, _material_groups, _report_operations, report_components, report_parts,
)
from equipment.services.structure import _AssemblyTree
from orders.models import OrderOperation, OrderPosition, Requirement


def build_snapshot(order, version):
    tree = _AssemblyTree(version.pk)
    parts = list(report_parts(version))
    components = list(report_components(version))
    material_groups, warnings = _material_groups(version, tree, parts)
    component_groups = _component_groups(version, tree, components)
    material_rows = {row.position.pk: (row, group) for group in material_groups.values() for row in group.rows}
    component_rows = {row.position.pk: (row, group) for group in component_groups.values() for row in group.rows}
    positions = {}

    def position(source, kind, parent_id, *, name=None, unit='pcs', extra=None):
        data = {field: deepcopy(getattr(source, field)) for field in (
            'description', 'notes', 'excel_source', 'material_snapshot', 'nomenclature_snapshot',
        ) if hasattr(source, field)}
        data.update(extra or {})
        result = OrderPosition.objects.create(
            order=order, parent=positions.get(('assembly', parent_id)), kind=kind,
            source_id=source.pk, name=name if name is not None else source.name,
            drawing_number=getattr(source, 'drawing_number', ''),
            quantity=source.quantity, effective_quantity=tree.effective_quantity(source),
            unit=unit, display_order=source.display_order, technical_data=data,
        )
        positions[kind, source.pk] = result
        return result

    for pk in tree.order:
        node = tree.nodes[pk]
        position(node, 'assembly', node.parent_id)
    for part in parts:
        row, group = material_rows.get(part.pk, (None, None))
        target = position(part, 'part', part.assembly_unit_id, extra={
            'material_consumption': str(part.material_consumption) if part.material_consumption is not None else None,
            'consumption_unit': part.consumption_unit,
            'material_metadata': deepcopy(group.metadata) if group else {},
            'warnings': [code for code, items in warnings.items() if part in items],
        })
        Requirement.objects.create(
            position=target, metal_id=part.metal_nomenclature_id, goods_id=part.goods_nomenclature_id,
            quantity=row.quantity if row else None, unit=part.consumption_unit,
            blank_length_mm=(part.material_consumption * Decimal(1000)
                             if part.consumption_unit == 'm' and part.material_consumption is not None else None),
        )
    for component in components:
        row, group = component_rows[component.pk]
        target = position(component, 'component', component.assembly_unit_id,
                          name=group.metadata['name'], unit=component.unit,
                          extra={'nomenclature_metadata': deepcopy(group.metadata)})
        Requirement.objects.create(position=target, goods_id=component.goods_nomenclature_id,
                                   quantity=row.quantity if component.unit else None, unit=component.unit)
    for operation in _report_operations(version):
        kind = 'part' if operation.part_id is not None else 'assembly'
        target = positions[kind, operation.part_id or operation.assembly_unit_id]
        OrderOperation.objects.create(
            position=target, source=operation, area=operation.area,
            area_name=operation.area_name_snapshot or operation.area.name,
            description=operation.work_description, display_order=operation.display_order,
            planned_quantity=target.effective_quantity,
        )

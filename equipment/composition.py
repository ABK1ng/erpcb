from collections import Counter, defaultdict
from decimal import Decimal, localcontext

from django.http import Http404

from .permissions import EDIT_ASSIGNED
from .reports import reports_context
from .services.calculations import _report_operations, report_components, report_parts
from .services.structure import _AssemblyTree


def composition_context(version, access, unit_id=None):
    tree = _AssemblyTree(version.pk)
    parts = defaultdict(list)
    components = defaultdict(list)
    operations = defaultdict(list)
    part_operations = defaultdict(list)
    all_operations = list(_report_operations(version))
    for operation in sorted(all_operations, key=lambda item: (
        item.display_order is None, item.display_order, item.pk,
    )):
        if operation.part_id is not None:
            part_operations[operation.part_id].append(operation)
        else:
            operations[operation.assembly_unit_id].append(operation)
    for part in report_parts(version):
        part.display_operations = part_operations[part.pk]
        parts[part.assembly_unit_id].append(part)
    for component in report_components(version):
        components[component.assembly_unit_id].append(component)

    def card(pk):
        node = tree.nodes[pk]
        return {'node': node, 'parts': len(parts[pk]), 'components': len(components[pk]),
                'children': len(tree.children[pk]), 'operations': len(operations[pk])}

    all_parts = [part for rows in parts.values() for part in rows]
    all_goods = [item for rows in components.values() for item in rows]
    unit_quantities = defaultdict(Decimal)
    with localcontext() as decimal_context:
        decimal_context.prec = sum(tree.quantities[item.assembly_unit_id] for item in all_goods).bit_length() + 12
        for item in all_goods:
            unit_quantities[item.get_unit_display() or 'Без единицы'] += tree.effective_quantity(item)
    reports = reports_context(version, tree, all_parts, all_goods, all_operations)
    summaries = reports['production']
    stats = (
        {'label': 'Узлы и подузлы', 'icon': 'assembly', 'count': len(tree.nodes),
         'total': sum(tree.quantities.values()) - 1, 'unit': 'шт'},
        {'label': 'Изготавливаемые детали', 'icon': 'tools', 'count': len(all_parts),
         'total': sum(tree.effective_quantity(part) for part in all_parts
                      if part.assembly_unit_id in tree.quantities), 'unit': 'шт'},
        {'label': 'Покупные комплектующие', 'icon': 'package', 'count': len(all_goods),
         'quantities': unit_quantities.items()},
        {'label': 'Производственные операции', 'icon': 'list-details',
         'count': sum(summary.operation_count for summary in summaries),
         'total': sum(summary.total_operation_executions for summary in summaries), 'unit': 'выполнений'},
    )
    context = {
        'version': version, 'equipment': version.equipment, 'can_edit_structure': access.allows_version(EDIT_ASSIGNED, version),
        'stats': stats, **reports,
        'assembly_cards': [card(pk) for pk in tree.children[None]], 'parts': parts[None], 'components': components[None],
    }
    if unit_id is not None:
        if unit_id not in tree.nodes:
            raise Http404('Сборочный узел не найден в этой версии.')
        groups = Counter()
        for part in parts[unit_id]:
            groups.update({(op.area_id, op.area.display_icon, op.area_name_snapshot or op.area.name)
                           for op in part.display_operations})
        context['unit_panel'] = {
            'node': tree.nodes[unit_id], 'path': tree.path(unit_id), 'parts': parts[unit_id],
            'components': components[unit_id], 'cards': [card(pk) for pk in tree.children[unit_id]],
            'operations': operations[unit_id], 'groups': sorted(groups.items(), key=lambda entry: entry[0][2]),
        }
    return context

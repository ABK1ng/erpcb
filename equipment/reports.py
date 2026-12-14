from django.http import Http404

from .models import Part
from .services.calculations import (
    _component_groups, _material_groups, _production_area_summary, _report_operations,
    report_components, report_parts,
)
from .services.excel_import.matching import MaterialClassifier
from .services.nomenclature import part_material
from .services.structure import _AssemblyTree
from .services.validation import _part_composition_issues


WARNING_LABELS = {
    'missing_material': 'Детали без материала',
    'unlinked_material': 'Импортированные материалы без складской привязки',
    'missing_consumption': 'Детали без нормы расхода',
    'invalid_material_data': 'Другие неполные данные для расчёта материалов',
    'missing_operations': 'Детали без производственных операций',
    'unlinked_component': 'Покупные позиции без складской привязки',
}


def _warnings(material_warnings, parts, components, operated):
    return {
        **material_warnings,
        'missing_operations': [
            part for part in parts if 'missing_operations' in
            _part_composition_issues(part, has_operations=part.pk in operated)
        ],
        'unlinked_component': [item for item in components if item.goods_nomenclature_id is None],
    }


def reports_context(version, tree, parts, components, operations):
    materials, material_warnings = _material_groups(version, tree, parts)
    purchases = _component_groups(version, tree, components)
    production = _production_area_summary(version, tree, operations, include_paths=False)
    warnings = _warnings(material_warnings, parts, components, {op.part_id for op in operations})
    return {
        'materials': materials.values(), 'production': production,
        'linked_purchases': [group for group in purchases.values() if group.linked],
        'unlinked_purchases': [group for group in purchases.values() if not group.linked],
        'purchase_count': len(purchases),
        'material_incomplete': any(material_warnings.values()),
        'purchase_incomplete': bool(warnings['unlinked_component']),
        'production_incomplete': bool(warnings['missing_operations']),
        'composition_warnings': [
            (key, label, len(warnings[key])) for key, label in WARNING_LABELS.items() if warnings.get(key)
        ],
    }


def _path(tree, position):
    return tree.path(position.assembly_unit_id) if position.assembly_unit_id in tree.quantities else None


def report_detail_context(version, kind, key):
    tree = _AssemblyTree(version.pk)
    context = {'report_kind': kind}
    if kind == 'production':
        area_id = int(key) if key.isascii() and key.isdecimal() and len(key) <= 19 else None
        if area_id is None:
            raise Http404
        summaries = _production_area_summary(version, tree, _report_operations(version).filter(area_id=area_id))
        if summaries:
            summary, = summaries
            rows = [('part', 'Деталь', position) for position in summary.parts]
            rows.extend(('assembly', 'Сборочный узел', position) for position in summary.assemblies)
            return {**context, 'report_title': summary.area_name, 'production_rows': rows}
    elif kind in ('material', 'purchase'):
        if kind == 'material':
            groups, _ = _material_groups(version, tree, list(report_parts(version)))
        else:
            groups = _component_groups(version, tree, list(report_components(version)))
        group = next((group for group in groups.values() if group.key == key), None)
        if group is not None:
            return {
                **context, 'report_title': group.metadata['name'], 'group': group,
                'requirement_rows': [(row, _path(tree, row.position)) for row in group.rows],
            }
    elif kind == 'warning' and key in WARNING_LABELS:
        if key == 'unlinked_component':
            rows = report_components(version).filter(goods_nomenclature__isnull=True)
        elif key == 'missing_operations':
            rows = list(report_parts(version).filter(operations__isnull=True))
            if rows:
                classifier = MaterialClassifier()
                for row in rows:
                    row.material_display, _ = part_material(version, row, classifier)
        else:
            _, warnings = _material_groups(version, tree, list(report_parts(version)))
            rows = warnings.get(key, ())
        if rows:
            return {
                **context, 'report_title': WARNING_LABELS[key],
                'warning_rows': [(row, _path(tree, row), 'part' if isinstance(row, Part) else 'component')
                                 for row in rows],
            }
    raise Http404('Расшифровка не найдена в указанной версии.')

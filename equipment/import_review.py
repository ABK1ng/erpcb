from collections import defaultdict
from dataclasses import asdict

from warehouse.models import GoodsKind
from warehouse.models.material_match import grade_key

from .services.excel_import.classifier import PositionType
from .services.excel_import.matching import MaterialClassifier, describe_metal, material_label
from .services.excel_import.structure import resolve_structure


POSITION_LABELS = {
    'assembly': 'Сборочный узел', 'part': 'Изготавливаемая деталь',
    'purchased': 'Покупное комплектующее', 'manual': 'Ручная классификация',
    'excluded': 'Исключена', 'service': 'Служебная строка', 'unknown': 'Структура не определена',
}
STAT_LABELS = {
    'source_rows': 'Исходные строки', 'source_positions': 'Исходные позиции',
    'assemblies': 'Сборочные узлы', 'subassemblies': 'Вложенные узлы',
    'parts': 'Изготавливаемые детали', 'purchased': 'Покупные комплектующие',
    'operations': 'Производственные операции', 'norms': 'Рассчитанные нормы',
    'excluded': 'Исключённые позиции', 'unlinked_materials': 'Материалы без привязки',
    'unlinked_components': 'Покупки без привязки', 'manual': 'Ручная классификация',
    'unresolved': 'Нерешённые позиции', 'errors': 'Критические сообщения', 'warnings': 'Предупреждения',
    'recognized_materials': 'Распознанные материалы',
    'auto_links': 'Автоматические привязки',
    'grade_links': 'Привязки через справочник марок',
    'unknown_marks': 'Неизвестные марки',
    'ambiguous_matches': 'Неоднозначные совпадения',
    'purchased_internals': 'Исключённые внутренние элементы покупок',
}


def review_data(analysis, references):
    tree = _review_tree(analysis, references)
    stats = {
        **analysis.statistics,
        'source_positions': len(tree) - len(analysis.service_rows),
        'norms': sum(item.consumption is not None for item in analysis.positions),
        'excluded': sum(row['kind'] == 'excluded' for row in tree),
        'unresolved': len({issue.row for issue in analysis.errors if issue.row is not None}),
        'errors': len(analysis.errors), 'warnings': len(analysis.warnings),
        'recognized_materials': sum(bool(row['material']) for row in tree),
        'auto_links': sum(row['matchMethod'] in ('direct', 'alias') for row in tree),
        'grade_links': sum(row['matchMethod'] == 'alias' for row in tree),
        'unknown_marks': sum(row['unknownMark'] for row in tree),
        'ambiguous_matches': sum(row['matchMethod'] == 'ambiguous' for row in tree),
        'purchased_internals': sum(row['purchasedInternal'] for row in tree),
    }
    return {
        'stats': {key: [label, stats[key]] for key, label in STAT_LABELS.items()},
        'rows': tree,
        'unknownGrades': unknown_grade_groups(analysis),
        'errors': [asdict(item) for item in analysis.errors],
        'warnings': [asdict(item) for item in analysis.warnings],
        'canImport': analysis.can_import,
    }


def unknown_grade_groups(analysis):
    groups = {}
    for item in analysis.positions:
        if not (item.unknown_mark and item.metal and item.metal.mark):
            continue
        key = grade_key(item.metal.mark)
        group = groups.setdefault(key, {
            'key': key, 'grade': item.metal.mark, 'count': 0, 'types': set(),
        })
        group['count'] += 1
        group['types'].add(item.metal.material_type)
    return [{**group, 'types': sorted(group['types'])}
            for group in sorted(groups.values(), key=lambda item: (-item['count'], item['key']))]


def _review_tree(analysis, references):
    classifier = MaterialClassifier()
    positions = {item.source.row: item for item in analysis.positions}
    service_rows = {row.row for row in analysis.service_rows}
    edits = {item.row: item for item in analysis.corrections}
    flags = defaultdict(list)
    for rows, reason in ((analysis.deletion_rows, 'Пометка «УДАЛИТЬ»'),
                         (analysis.excluded_rows, 'Исключена вручную')):
        for row in rows:
            flags[row.row].append(reason)
    internals = {item.source.row for item in analysis.purchased_descendants}
    for item in analysis.purchased_descendants:
        flags[item.source.row].append(f'Входит в покупное изделие {item.purchased_number}')

    source = {row.row: row for row in analysis.workbook.rows}
    _, parent_rows, _ = resolve_structure(
        {pk: row for pk, row in source.items() if pk not in service_rows}, edits,
        {row.row for row in (*analysis.deletion_rows, *analysis.excluded_rows)},
    )
    children = defaultdict(list)
    for pk in source:
        children[parent_rows.get(pk)].append(pk)
    rows, visited = [], set()

    def append_branch(stack):
        while stack:
            pk, depth, parent = stack.pop()
            if pk in visited:
                continue
            visited.add(pk)
            row, entry = source[pk], positions.get(pk)
            kind = entry.kind if entry else 'unknown'
            if flags[pk]:
                kind = 'excluded'
            elif pk in service_rows:
                kind = 'service'
            data = _row_data(row, entry, edits.get(pk), kind, flags[pk], depth, parent, references, classifier)
            rows.append({**data, 'purchasedInternal': pk in internals})
            stack.extend((child, depth + 1, pk) for child in reversed(children[pk]))

    append_branch([(pk, 0, None) for pk in reversed(children[None])])
    for pk in source:
        if pk not in visited:
            append_branch([(pk, 0, None)])
    return rows


def _row_data(row, entry, edit, kind, reasons, depth, parent, references, classifier):
    link = references.get(entry.nomenclature_type, {}).get(str(entry.nomenclature_id)) if entry else None
    if link and entry.nomenclature_type == 'metal':
        name = link['name']
        link = {**link, 'name': material_label(name, describe_metal(name))}
    metal = entry.metal if entry and entry.kind == PositionType.PART else classifier.describe(row.material)
    label = POSITION_LABELS[kind]
    if entry and entry.requires_rework:
        label = 'Покупное изделие с доработкой'
    elif entry and entry.purchase_group:
        label = 'Покупное изделие с комплектующими'
    return {
        'source': asdict(row), 'kind': kind, 'label': label, 'depth': depth, 'parent': parent,
        'reasons': reasons, 'edit': edit.as_data() if edit else {},
        'assembly': bool(entry and entry.is_assembly),
        'rework': bool(entry and entry.requires_rework),
        'quantity': str(entry.quantity) if entry and entry.quantity is not None else '',
        'unit': dict(GoodsKind.Unit.choices).get(entry.unit, '') if entry else '',
        'consumption': str(entry.consumption) if entry and entry.consumption is not None else '',
        'consumptionUnit': dict(GoodsKind.Unit.choices).get(entry.consumption_unit, '') if entry else '',
        'materialName': material_label(row.material, metal),
        'operations': [
            [references['areas'].get(str(pk), ['Недоступный участок'])[0], description]
            for pk, description in entry.operations
        ] if entry else [],
        'link': link,
        'material': metal.as_data() if entry and entry.metal and metal else None,
        'confirmedGrade': bool(metal and metal.warehouse_mark
                               and grade_key(metal.warehouse_mark) != grade_key(metal.mark)),
        'matchMethod': entry.match_method if entry else '',
        'unknownMark': bool(entry and entry.unknown_mark),
        'unlinked': bool(entry and entry.kind in (PositionType.PART, PositionType.PURCHASED)
                         and entry.nomenclature_id is None),
    }

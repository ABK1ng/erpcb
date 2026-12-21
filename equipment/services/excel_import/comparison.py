import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext
from hashlib import sha256

from warehouse.models import GoodsKind, MetalNomenclature

from equipment.services.calculations import (
    _component_groups, _historical, _material_groups, _production_area_summary, _report_operations,
    report_components, report_parts,
)
from equipment.services.exceptions import InvalidStructure
from equipment.services.nomenclature import metal_nomenclature_name, nomenclature_snapshot, part_material
from equipment.services.structure import _AssemblyTree

from .matching import MaterialClassifier
from .parser import normalized
from .preview import preview_composition


KINDS = {'assembly': 'Сборочный узел', 'part': 'Изготавливаемая деталь', 'purchase': 'Покупное комплектующее'}
UNITS = dict(GoodsKind.Unit.choices)
STATUSES = {
    'added': 'Добавленные', 'removed': 'Удалённые', 'changed': 'Изменённые',
    'unchanged': 'Без изменений', 'ambiguous': 'Неоднозначные',
}
FIELDS = {
    'name': 'Наименование', 'drawing': 'Обозначение чертежа или артикул', 'kind': 'Тип элемента',
    'quantity': 'Количество', 'unit': 'Единица измерения', 'material': 'Материал',
    'consumption': 'Норма расхода на деталь', 'link': 'Складская привязка',
    'operations': 'Производственные операции', 'parent': 'Сборочная ветвь',
    'description': 'Описание', 'notes': 'Примечание',
}


def _number(value):
    if value is None:
        return None
    if isinstance(value, int):
        return str(value)
    result = format(value, 'f')
    return result.rstrip('0').rstrip('.') if '.' in result else result


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


@dataclass
class PositionSnapshot:
    id: int
    kind: str
    identity: str
    branch: str | None
    values: dict
    link: tuple | None
    material_identity: tuple | str
    material_source: str
    manual: bool = False

    @property
    def key(self):
        return (self.kind, self.branch, self.identity) if self.branch is not None and self.identity else None


def _purchase_identity(item):
    source = item.excel_source
    if drawing := normalized(source.get('drawing', '')):
        return 'drawing:' + drawing
    if item.goods_nomenclature_id:
        return f'goods:{item.goods_nomenclature_id}'
    return ''


def _snapshot(version, tree, parts, purchases, operations, *, classifier, saved=False):
    work = defaultdict(list)
    manual = set()
    if saved and version.status == version.Status.DRAFT:
        manual = set(version.change_log.filter(
            action__in=('add', 'update', 'move'),
        ).values_list('object_type', 'object_id'))
        for values in version.change_log.filter(
            action='delete', object_type='productionoperation',
        ).values_list('old_values', flat=True):
            for kind, field in (('part', 'part_id'), ('assemblyunit', 'assembly_unit_id')):
                if pk := values.get(field):
                    manual.add((kind, pk))
    for operation in operations:
        target = ('part', operation.part_id) if operation.part_id is not None else ('assembly', operation.assembly_unit_id)
        area = operation.area_name_snapshot if _historical(version) and operation.area_name_snapshot else operation.area.name
        work[target].append(f'{area} · {operation.work_description}')
        if ('productionoperation', operation.pk) in manual:
            manual.add(('part' if target[0] == 'part' else 'assemblyunit', target[1]))

    sibling_counts = Counter((item.parent_id, normalized(item.drawing_number)) for item in tree.nodes.values())
    branch_keys, branch_names = {None: ''}, {None: ()}

    def make(kind, item, parent_id, drawing, name, identity, material='', link=None, unit='pcs',
             consumption=None, material_identity='', material_source=''):
        if parent_id not in branch_keys:
            raise InvalidStructure('Позиция ссылается на узел за пределами своей версии.')
        values = {
            'name': name, 'drawing': drawing, 'kind': KINDS[kind], 'quantity': _number(item.quantity),
            'unit': UNITS.get(unit, '—'), 'material': material, 'consumption': consumption,
            'link': link[1] if link else '', 'operations': '\n'.join(sorted(work[kind, item.pk])),
            'parent': ' / '.join(branch_names[parent_id]) or 'Верхний уровень',
            'description': getattr(item, 'description', ''), 'notes': item.notes,
        }
        return PositionSnapshot(item.pk, kind, identity, branch_keys[parent_id], values,
                                link[0] if link else None, material_identity, material_source,
                                (item._meta.model_name, item.pk) in manual)

    snapshots = []
    for pk in tree.order:
        item = tree.nodes[pk]
        drawing = normalized(item.drawing_number)
        snapshots.append(make('assembly', item, item.parent_id, item.drawing_number, item.name, drawing))
        parent_key = branch_keys[item.parent_id]
        branch_keys[pk] = (_digest((parent_key, drawing)) if parent_key is not None and drawing
                           and sibling_counts[item.parent_id, drawing] == 1 else None)
        parent_names = branch_names[item.parent_id]
        label = f'{item.name} ({item.drawing_number})' if item.drawing_number else item.name
        branch_names[pk] = (*parent_names[-7:], label)

    for item in parts:
        material = item.metal_nomenclature or item.goods_nomenclature
        display, metal = part_material(version, item, classifier)
        link = _link(version, material, item.material_snapshot)
        consumption = (f'{_number(item.material_consumption)} {UNITS[item.consumption_unit]}'
                       if item.material_consumption is not None and item.consumption_unit in UNITS else None)
        snapshots.append(make('part', item, item.assembly_unit_id, item.drawing_number, item.name,
                              normalized(item.drawing_number), display['name'], link, consumption=consumption,
                              material_identity=metal.identity if metal else normalized(display['name']),
                              material_source=display['raw']))
    for item in purchases:
        drawing = item.excel_source.get('drawing', '')
        link = _link(version, item.goods_nomenclature, item.nomenclature_snapshot)
        name = item.excel_source.get('name') or (link[1] if link else str(item))
        snapshots.append(make('purchase', item, item.assembly_unit_id, drawing, name,
                              _purchase_identity(item), link=link, unit=item.unit))
    return snapshots


def _link(version, item, snapshot):
    if item is None:
        return None
    if isinstance(item, MetalNomenclature):
        return (item._meta.model_name, item.pk), metal_nomenclature_name(item, snapshot if _historical(version) else None)
    label = snapshot.get('name') if _historical(version) else None
    return (item._meta.model_name, item.pk), label or nomenclature_snapshot(item)['name']


def _bucket(positions, key):
    grouped = defaultdict(list)
    for position in positions:
        if (value := key(position)) is not None:
            grouped[value].append(position)
    return grouped


def _record(status, before=None, after=None, *, reason=''):
    position = after or before
    old = before.values if before else {}
    new = after.values if after else {}
    changed = []
    if before and after and status == 'changed':
        changed = [key for key in FIELDS if key not in ('parent', 'material', 'link') and old[key] != new[key]]
        if before.material_identity != after.material_identity:
            changed.append('material')
        if before.branch != after.branch:
            changed.append('parent')
        if before.link != after.link:
            changed.append('link')
    return {
        'status': status, 'name': position.values['name'], 'drawing': position.values['drawing'],
        'kind': position.values['kind'], 'branch': position.values['parent'],
        'manual': bool(before and before.manual and status != 'unchanged'), 'reason': reason,
        'previous_id': before.id if before else None,
        'before': old if status != 'unchanged' else {}, 'after': new if status != 'unchanged' else {},
        'changed': changed,
        'material_source': [before.material_source if before else '', after.material_source if after else '']
        if status != 'unchanged' else [],
    }


def _pair(before, after):
    record = _record('changed', before, after)
    return record if record['changed'] else _record('unchanged', before, after)


def _match_positions(before, after):
    left = _bucket(before, lambda item: item.key)
    right = _bucket(after, lambda item: item.key)
    entries, pending_left, pending_right = [], [], []
    blocked_left, blocked_right = [], []
    for k in sorted(left.keys() | right.keys()):
        old, new = left[k], right[k]
        if max(len(old), len(new)) > 1:
            blocked_left.extend(old)
            blocked_right.extend(new)
            for item in old:
                entries.append(_record('ambiguous', before=item, reason='Обозначение повторяется в одной ветви.'))
            for item in new:
                entries.append(_record('ambiguous', after=item, reason='Обозначение повторяется в одной ветви.'))
        elif old and new:
            entries.append(_pair(old[0], new[0]))
        else:
            pending_left.extend(old)
            pending_right.extend(new)

    def match_unique(key, compatible=None):
        counts_left = _bucket(before, key)
        counts_right = _bucket(after, key)
        candidates = {key(item): item for item in pending_right if key(item) is not None}
        matched_left, matched_right = set(), set()
        for item in pending_left:
            identity = key(item)
            candidate = candidates.get(identity)
            if (candidate is not None and len(counts_left[identity]) == len(counts_right[identity]) == 1
                    and (compatible is None or compatible(item, candidate))):
                entries.append(_pair(item, candidate))
                matched_left.add(id(item))
                matched_right.add(id(candidate))
        pending_left[:] = [item for item in pending_left if id(item) not in matched_left]
        pending_right[:] = [item for item in pending_right if id(item) not in matched_right]

    # Перенос узнаётся только по идентификатору, единственному на каждой стороне.
    match_unique(lambda item: (item.kind, item.identity) if item.identity else None)
    match_unique(lambda item: (item.branch, item.link) if item.key and item.kind == 'purchase' and item.link else None,
                 lambda old, new: not old.values['drawing'] or not new.values['drawing'])
    # Изменение типа узнаётся только по однозначному чертежу в той же ветви.
    match_unique(lambda item: (item.branch, normalized(item.values['drawing']))
                 if item.key and item.values['drawing'] else None)
    for positions, blocked in ((before, blocked_left), (after, blocked_right)):
        blocked.extend(item for item in positions if item.key is None)
    unresolved_left = _bucket((*pending_left, *blocked_left), lambda item: (item.kind, item.identity))
    unresolved_right = _bucket((*pending_right, *blocked_right), lambda item: (item.kind, item.identity))
    for side, positions in (('removed', before), ('added', after)):
        for item in positions:
            kwargs = {'before' if side == 'removed' else 'after': item}
            if item.key is None:
                reason = 'Отсутствует устойчивый идентификатор.' if not item.identity else 'Неоднозначная сборочная ветвь.'
                entries.append(_record('ambiguous', reason=reason, **kwargs))
    for side, positions, opposite in (('removed', pending_left, unresolved_right), ('added', pending_right, unresolved_left)):
        for item in positions:
            kwargs = {'before' if side == 'removed' else 'after': item}
            if opposite.get((item.kind, item.identity)):
                entries.append(_record('ambiguous', reason='Нельзя однозначно определить перенос между ветвями.', **kwargs))
            else:
                entries.append(_record(side, **kwargs))
    return entries


def _report_values(version, tree, parts, purchases, operations, *, classifier):
    material, missing = _material_groups(version, tree, parts, classifier=classifier)
    goods = _component_groups(version, tree, purchases)
    areas = _production_area_summary(
        version, tree, sorted(operations, key=lambda operation: operation.area_id), include_paths=False,
    )
    materials = {key: (item.metadata['name'], item.quantity, item.incomplete) for key, item in material.items()}
    # У неподвязанных строк внутренние ключи отчёта содержат pk; для сравнения используем артикул.
    components = {}
    for index, group in enumerate(goods.values()):
        item = group.rows[0].position
        identity = _purchase_identity(item) if not group.linked else f'goods:{item.goods_nomenclature_id}'
        # Недостоверные идентификаторы никогда не образуют пару до/после.
        key = (identity, group.unit) if identity else (f'unknown:{version.pk}:{index}', group.unit)
        name, quantity, incomplete = components.get(key, (group.metadata['name'], Decimal(0), not identity))
        with localcontext() as precision:
            precision.prec = max(len(quantity.as_tuple().digits), len(group.quantity.as_tuple().digits)) + 8
            components[key] = (name, quantity + group.quantity, incomplete or group.incomplete)
    production = {(area.area_id, unit): (area.area_name, value, False) for area in areas for unit, value in (
        ('positions', area.total_items), ('operations', area.total_operation_executions),
    )}
    return materials, components, production, len(missing.get('missing_material', ()))


def _report_delta(before, after, *, unknown_before=0, unknown_after=0):
    rows = []
    old_identities = {key[:-1] for key in before}
    new_identities = {key[:-1] for key in after}
    for key in dict.fromkeys((*before, *after)):
        unit = key[-1]
        known_old = before.get(key)
        known_new = after.get(key)
        label = (known_new or known_old)[0]
        unknown_identity = str(key[0]).startswith('unknown:')
        old_absent = unknown_before or unknown_identity or key[:-1] in old_identities
        new_absent = unknown_after or unknown_identity or key[:-1] in new_identities
        old = known_old or (label, None if old_absent else 0, False)
        new = known_new or (label, None if new_absent else 0, False)
        difference = None
        if old[1] is not None and new[1] is not None and not (old[2] or new[2] or unknown_before or unknown_after):
            with localcontext() as precision:
                precision.prec = max(len(_number(old[1])), len(_number(new[1]))) + 8
                difference = _number(new[1] - old[1])
        rows.append({
            'name': label, 'unit': UNITS.get(unit, {'positions': 'изделий', 'operations': 'выполнений'}.get(unit, '—')),
            'before': _number(old[1]), 'after': _number(new[1]), 'delta': difference,
            'incomplete_before': old[2] or bool(unknown_before), 'incomplete_after': new[2] or bool(unknown_after),
        })
    return sorted(rows, key=lambda item: (item['name'], item['unit'], str(item['before']), str(item['after'])))


def compare_composition(source, analysis, references):
    tree = _AssemblyTree(source.pk)
    before = (source, tree, list(report_parts(source)), list(report_components(source)), list(_report_operations(source)))
    preview = preview_composition(analysis, references)
    if preview is None or analysis.errors:
        raise InvalidStructure('Сравнение доступно после устранения критических ошибок Excel.')
    after = preview[:5]
    classifier = MaterialClassifier()
    entries = _match_positions(_snapshot(*before, classifier=classifier, saved=True),
                               _snapshot(*after, classifier=classifier))
    old_material, old_goods, old_work, old_missing = _report_values(*before, classifier=classifier)
    new_material, new_goods, new_work, new_missing = _report_values(*after, classifier=classifier)
    counts = Counter(item['status'] for item in entries)
    return {
        'entries': entries,
        'counts': {key: counts[key] for key in STATUSES},
        'field_count': sum(len(item['changed']) for item in entries),
        'manual_count': sum(item['manual'] for item in entries),
        'reports': [
            {'title': 'Материалы', 'rows': _report_delta(old_material, new_material, unknown_before=old_missing,
                                                        unknown_after=new_missing),
             'unknown_before': old_missing, 'unknown_after': new_missing},
            {'title': 'Покупные комплектующие', 'rows': _report_delta(old_goods, new_goods)},
            {'title': 'Производственные участки', 'rows': _report_delta(old_work, new_work)},
        ],
    }, tree


def comparison_fingerprint(comparison):
    return _digest(comparison)

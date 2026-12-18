from enum import StrEnum
import re

from .parser import normalized


class PositionType(StrEnum):
    ASSEMBLY = 'assembly'
    PART = 'part'
    PURCHASED = 'purchased'
    SERVICE = 'service'
    MANUAL = 'manual'


_AREAS = {
    'лазер': 'laser_cutting', 'лазерная резка': 'laser_cutting',
    'гибка': 'bending', 'труборез': 'tube_cutting',
    'токарные работы': 'turning', 'фрезеровка': 'milling',
    'слесарные работы': 'fitting', 'пневматика': 'fitting', 'на стороне': 'outsourcing',
    'сварка': 'welding', 'сборка': 'assembly',
    'электромонтаж': 'electrical', 'заготовка': 'preparation',
}
_PURCHASED = {'покупная позиция', 'покупные изделия', 'покупные', 'покупное комплектующее'}
_SERVICE = {'итого', 'всего', 'примечание', 'примечания'}
_FASTENER = re.compile(r'^(?:болт|винт|гайка|шайба|шпилька|штифт|шплинт|заклепка)\b')
_ASSEMBLY_DRAWING = re.compile(r'(?:^|\s)сб$', re.IGNORECASE)
_DELETE = re.compile(r'\bудалить\b', re.IGNORECASE)
_CYLINDER = re.compile(r'^(?:пневмо[ -]?цилиндр|пневматическ\w*\s+цилиндр|pneumatic\s+cylinder)\b')
_INTERNAL = re.compile(r'(?:[-_](?:cil|pist)\b|\b(?:поршен\w*|шток\w*|гильз\w*)\b)')
_GROUP = re.compile(r'\b(?:груп+а|груп+ы|груп+у|груп+овой)\b')
_PNEUMATIC_ITEM = re.compile(
    r'\b(?:фитинг\w*|шланг\w*|манометр\w*|заглушк\w*|глушител\w*|регулятор\w*|клапан\w*)\b',
)


def marked_for_deletion(row):
    return any(_DELETE.search(value) for value in (row.work, row.name, row.notes))


def operation_tokens(work):
    return [(token.strip(), _AREAS.get(normalized(token)))
            for token in re.split('[,;\n]', work)
            if token.strip() and normalized(token) not in _PURCHASED and not _DELETE.search(token)]


def explicitly_purchased(row):
    return any(normalized(token) in _PURCHASED for token in re.split('[,;\n]', row.work))


def has_production_work(row):
    return bool(operation_tokens(row.work)) or bool(re.search(r'\bдоработ\w*', normalized(row.notes)))


def classify(row, *, has_children):
    name = normalized(row.name)
    work = normalized(row.work)
    if not row.number.strip() and (name.rstrip(':') in _SERVICE or work == 'служебная строка'):
        return PositionType.SERVICE
    if explicitly_purchased(row):
        return PositionType.PURCHASED

    assembly = (bool(_ASSEMBLY_DRAWING.search(row.drawing.strip()))
                or bool(re.search(r'\bв сборе\b', name)) or work in {'сборка', 'сборочный узел'})
    fastener = not (work or row.drawing.strip()) and bool(_FASTENER.match(name))
    manufactured = any(code for _, code in operation_tokens(row.work))
    if has_children and not assembly:
        return PositionType.MANUAL
    if assembly:
        return PositionType.ASSEMBLY
    if fastener or (not has_children and not row.material.strip() and not work
                    and (name or row.drawing.strip())):
        return PositionType.PURCHASED
    if manufactured or (row.drawing.strip() and row.material.strip() and not work):
        return PositionType.PART
    return PositionType.MANUAL


def automatic_branches(rows, parent_rows, excluded, edits):
    """Найти сборочные группы и внутренние детали покупных цилиндров по признакам отчёта."""
    children = {}
    for pk, parent in parent_rows.items():
        children.setdefault(parent, []).append(pk)
    kinds, excluded_internal, promoted = {}, {}, {}
    for pk, child_keys in children.items():
        if pk is None or pk in excluded:
            continue
        row = rows[pk]
        edit = edits.get(pk)
        if edit and (edit.kind is not None or edit.requires_rework is not None):
            continue
        active = [key for key in child_keys if key not in excluded]
        marked = [key for key in child_keys if key in excluded]
        if (classify(row, has_children=bool(active)) != PositionType.ASSEMBLY
                and _is_purchased_cylinder(row, [rows[key] for key in marked])):
            _cylinder_branch(pk, row, active, marked, rows, children, edits, kinds, excluded_internal, promoted)
        elif active and _GROUP.search(normalized(row.name)):
            components = [key for key in active if not any(child not in excluded for child in children.get(key, ()))
                          and _group_component(rows[key], edits.get(key))]
            if len(components) == len(active):
                kinds[pk] = (PositionType.ASSEMBLY, False, False)
                for key in components:
                    kinds[key] = (PositionType.PURCHASED, False, False)
                    if _pneumatic_only(rows[key]):
                        promoted[pk] = ('Пневматика', 'fitting')
    return kinds, excluded_internal, promoted


def _pneumatic_only(row):
    return [normalized(token) for token, _ in operation_tokens(row.work)] == ['пневматика']


def _group_component(row, edit):
    if edit and (edit.kind is not None or edit.requires_rework is not None):
        return False
    return ((classify(row, has_children=False) == PositionType.PURCHASED and not has_production_work(row))
            or (_pneumatic_only(row) and _PNEUMATIC_ITEM.search(normalized(row.name))))


def _is_purchased_cylinder(row, marked):
    return (not row.material.strip() and (
        _CYLINDER.search(normalized(row.name))
        or (explicitly_purchased(row) and any(_INTERNAL.search(normalized(child.name)) for child in marked))
    ))


def _cylinder_branch(pk, row, active, marked, rows, children, edits, kinds, excluded_internal, promoted):
    def internal(key):
        child = rows[key]
        work = operation_tokens(child.work)
        name = normalized(child.name)
        fitting_detail = (work and all(code == 'fitting' for _, code in work) and child.material.strip()
                          and normalized(child.drawing) == name and name)
        return (not children.get(key) and key not in edits and not explicitly_purchased(child)
                and not _PNEUMATIC_ITEM.search(name) and not _FASTENER.match(name)
                and (fitting_detail or _INTERNAL.search(name))
                and all(code == 'fitting' for _, code in work))

    hidden = [key for key in active if internal(key)]
    needs_fitting = any(operation_tokens(rows[key].work) for key in hidden)
    own_work = has_production_work(row)
    if own_work and not all(code == 'fitting' for _, code in operation_tokens(row.work)):
        kinds[pk] = (PositionType.MANUAL, False, False)
        return
    retained = set(active) - set(hidden)
    rework = bool(needs_fitting or own_work)
    if retained and not rework and not all(
        not children.get(key) and _group_component(rows[key], edits.get(key))
        and not _pneumatic_only(rows[key]) for key in retained
    ):
        kinds[pk] = (PositionType.MANUAL, False, False)
        return
    kinds[pk] = (PositionType.PURCHASED, rework, bool(retained) and not rework)
    excluded_internal.update((key, pk) for key in (*hidden, *(key for key in marked if internal(key))))
    if needs_fitting and not own_work:
        promoted[pk] = ('Слесарные работы', 'fitting')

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
    if fastener:
        return PositionType.PURCHASED
    if manufactured or (row.drawing.strip() and row.material.strip() and not work):
        return PositionType.PART
    return PositionType.MANUAL

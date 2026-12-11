from collections import defaultdict, deque
import re

from .parser import Diagnostic


_NUMBER = re.compile(r'[0-9]+(?:\.[0-9]+)*')


def resolve_structure(rows, corrections, excluded):
    """Разрешить ссылки по строкам Excel и выполнить обход от корней к листьям."""
    by_number = defaultdict(list)
    active_by_number = defaultdict(list)
    for row in rows.values():
        number = row.number.strip()
        by_number[number].append(row.row)
        if row.row not in excluded:
            active_by_number[number].append(row.row)

    parents, children, diagnostics = {}, defaultdict(list), []
    for pk, row in rows.items():
        number = row.number.strip()
        correction = corrections.get(pk)
        parent_number = number.rpartition('.')[0]
        candidates = (active_by_number.get(parent_number) or by_number.get(parent_number, [])) if parent_number else []
        parent = candidates[0] if len(candidates) == 1 else None
        if pk not in excluded:
            if not _NUMBER.fullmatch(number):
                diagnostics.append(Diagnostic('invalid_number', 'Неверный иерархический номер позиции.',
                                              pk, row.number))
            if len(active_by_number[number]) > 1:
                diagnostics.append(Diagnostic('duplicate_number', 'Номер позиции повторяется.', pk, row.number))
            if correction is not None and correction.parent_row is not None:
                parent = correction.parent_row or None
                if parent is not None and parent not in rows:
                    diagnostics.append(Diagnostic('missing_parent', f'Нет родительской строки Excel {parent}.',
                                                  pk, row.number))
                    parent = None
            elif parent_number and len(candidates) != 1:
                code = 'ambiguous_parent' if candidates else 'missing_parent'
                message = (f'Номер родителя {parent_number} повторяется.' if candidates
                           else f'Отсутствует родительская позиция {parent_number}.')
                diagnostics.append(Diagnostic(code, message, pk, row.number))
        parents[pk] = parent
        children[parent].append(pk)

    pending = deque(children[None])
    ordered = []
    while pending:
        pk = pending.popleft()
        ordered.append(pk)
        pending.extend(children[pk])
    visited = set(ordered)
    for pk, row in rows.items():
        if pk not in visited:
            diagnostics.append(Diagnostic('parent_cycle', 'В цепочке родительских позиций есть цикл.',
                                          pk, row.number))
    return ordered, parents, diagnostics

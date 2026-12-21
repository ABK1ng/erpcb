from dataclasses import asdict, dataclass
from decimal import Decimal

from .classifier import PositionType
from .parser import Diagnostic


@dataclass(frozen=True)
class PositionCorrection:
    row: int
    kind: PositionType | str | None = None
    requires_rework: bool | None = None
    excluded: bool | None = None
    quantity: Decimal | int | str | None = None
    unit: str | None = None
    area_id: int | None = None
    goods_nomenclature_id: int | None = None
    metal_nomenclature_id: int | None = None
    parent_row: int | None = None
    unlinked: bool | None = None

    def as_data(self):
        data = {key: value for key, value in asdict(self).items() if key != 'row' and value is not None}
        if 'quantity' in data:
            data['quantity'] = str(data['quantity'])
        return data


def index_corrections(corrections, rows, errors):
    by_row = {}
    seen = set()
    for correction in corrections:
        if not isinstance(correction, PositionCorrection) or type(correction.row) is not int:
            errors.append(Diagnostic('invalid_correction', 'Укажите строку Excel для исправления.'))
            continue
        pk = correction.row
        row = rows.get(pk)
        if row is None:
            issue = ('unknown_correction_row', 'В отчёте нет такой строки позиции.')
        elif pk in seen:
            issue = ('duplicate_correction', 'Для строки передано несколько исправлений.')
        elif not _valid_correction(correction):
            issue = ('invalid_correction', 'Недопустимый тип или значение поля исправления.')
        else:
            by_row[pk] = correction
            seen.add(pk)
            continue
        errors.append(Diagnostic(*issue, pk, row.number if row else ''))
    return by_row


def _valid_correction(correction):
    ids = (correction.area_id, correction.goods_nomenclature_id, correction.metal_nomenclature_id)
    parent = correction.parent_row
    return (
        (correction.kind is None or correction.kind in (
            PositionType.ASSEMBLY, PositionType.PART, PositionType.PURCHASED,
        ))
        and all(value is None or type(value) is bool
                for value in (correction.requires_rework, correction.excluded, correction.unlinked))
        and (correction.quantity is None or type(correction.quantity) in (int, str, Decimal))
        and (correction.unit is None or isinstance(correction.unit, str))
        and all(pk is None or (type(pk) is int and pk > 0) for pk in ids)
        and (parent is None or (type(parent) is int and parent >= 0))
        and not (correction.goods_nomenclature_id and correction.metal_nomenclature_id)
        and not (correction.unlinked and (correction.goods_nomenclature_id or correction.metal_nomenclature_id))
    )

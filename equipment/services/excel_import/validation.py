from collections import Counter
from dataclasses import dataclass
from decimal import Decimal, localcontext
import re

from django.core.exceptions import PermissionDenied

from equipment.access import EquipmentAccess
from equipment.models import AssemblyUnit, Part, ProductionArea
from warehouse.models import GoodsKind

from .classifier import PositionType, automatic_branches, classify, has_production_work, marked_for_deletion, operation_tokens
from .corrections import PositionCorrection, index_corrections
from .matching import MetalDescription, _Catalog, material_label
from .parser import Diagnostic, SourceRow, WorkbookError, WorkbookRows, normalized, read_workbook
from .structure import resolve_structure


_DECIMAL = re.compile(r'[0-9]{1,24}(?:[.,][0-9]{1,12})?')
_UNITS = {'шт': 'pcs', 'pcs': 'pcs', 'м': 'm', 'm': 'm', 'кг': 'kg', 'kg': 'kg'}
_LENGTH = re.compile(r'([0-9]{1,24}(?:[.,][0-9]{1,12})?)\s*(мм|м)?', re.IGNORECASE)


@dataclass(frozen=True)
class Position:
    source: SourceRow
    kind: PositionType
    quantity: Decimal | None
    unit: str = ''
    operations: tuple[tuple[int, str], ...] = ()
    metal: MetalDescription | None = None
    nomenclature_type: str = ''
    nomenclature_id: int | None = None
    consumption: Decimal | None = None
    consumption_unit: str = ''
    parent_row: int | None = None
    parent: str = ''
    depth: int = 1
    requires_rework: bool = False
    correction: PositionCorrection | None = None
    match_method: str = ''
    match_rule_id: int | None = None
    unknown_mark: bool = False
    purchase_group: bool = False

    @property
    def number(self):
        return self.source.number.strip()

    @property
    def is_assembly(self):
        return self.kind == PositionType.ASSEMBLY or self.wraps_purchase

    @property
    def wraps_purchase(self):
        return self.requires_rework or self.purchase_group


@dataclass(frozen=True)
class PurchasedDescendant:
    source: SourceRow
    purchased_number: str
    purchased_row: int
    reason: str = 'purchased'


@dataclass(frozen=True)
class ImportAnalysis:
    workbook: WorkbookRows | None
    owner_id: int
    positions: tuple[Position, ...] = ()
    service_rows: tuple[SourceRow, ...] = ()
    deletion_rows: tuple[SourceRow, ...] = ()
    excluded_rows: tuple[SourceRow, ...] = ()
    purchased_descendants: tuple[PurchasedDescendant, ...] = ()
    corrections: tuple[PositionCorrection, ...] = ()
    warnings: tuple[Diagnostic, ...] = ()
    errors: tuple[Diagnostic, ...] = ()
    quantity_basis: str = 'per_parent'
    length_unit: str = 'мм'

    @property
    def can_import(self):
        return bool(self.workbook and self.positions and not self.errors)

    @property
    def unrecognized_operations(self):
        return tuple(issue for issue in self.warnings if issue.code == 'unknown_operation')

    @property
    def ambiguous_positions(self):
        codes = {
            'manual_classification', 'nonassembly_parent', 'missing_parent', 'ambiguous_parent',
            'duplicate_number', 'invalid_number', 'numeric_number', 'deleted_parent',
            'ambiguous_material', 'ambiguous_component', 'purchase_requires_review', 'parent_cycle',
            'suppressed_correction',
        }
        return tuple(issue for issue in (*self.errors, *self.warnings) if issue.code in codes)

    @property
    def statistics(self):
        types = Counter(position.kind for position in self.positions)
        matched = sum(position.nomenclature_id is not None for position in self.positions
                      if position.kind == PositionType.PART)
        return {
            'source_rows': len(self.workbook.rows) if self.workbook else 0,
            'assemblies': sum(position.is_assembly for position in self.positions),
            'subassemblies': sum(position.parent_row is not None for position in self.positions
                                 if position.is_assembly),
            'parts': types[PositionType.PART],
            'purchased': types[PositionType.PURCHASED],
            'operations': sum(len(position.operations) for position in self.positions),
            'max_depth': max((position.depth + position.wraps_purchase
                              for position in self.positions), default=0),
            'matched_materials': matched,
            'unlinked_materials': types[PositionType.PART] - matched,
            'unlinked_components': sum(position.nomenclature_id is None for position in self.positions
                                       if position.kind == PositionType.PURCHASED),
            'service_rows': len(self.service_rows),
            'deletion_rows': len(self.deletion_rows),
            'excluded_rows': len(self.excluded_rows),
            'purchased_descendants': len(self.purchased_descendants),
            'manual': types[PositionType.MANUAL],
        }


def _number(value):
    value = value.strip()
    if _DECIMAL.fullmatch(value):
        return Decimal(value.replace(',', '.'))
    return None


def _stored_decimal(value):
    return 0 < value <= Decimal('999999999.999') and value == value.quantize(Decimal('0.001'))


def _quantity(value, kind, unit, error):
    quantity = _number(value) if isinstance(value, str) else Decimal(value)
    if quantity is None or not quantity.is_finite() or quantity <= 0:
        error('invalid_quantity', 'Количество должно быть положительным числом.')
        return None
    if (kind in (PositionType.ASSEMBLY, PositionType.PART) or unit == 'pcs') and quantity != quantity.to_integral_value():
        error('fractional_count', 'Количество в штуках должно быть целым.')
        return None
    if kind in (PositionType.ASSEMBLY, PositionType.PART):
        fits = quantity <= 2_147_483_647
    else:
        fits = _stored_decimal(quantity)
    if not fits:
        error('quantity_range', 'Количество превышает допустимый размер или точность.')
        return None
    return quantity.normalize()


def _consumption(row, warn):
    value = row.length.strip()
    if value in ('', '-', '–', '—'):
        return None
    match = _LENGTH.fullmatch(value)
    if match is None:
        warn('invalid_length', 'Длина заготовки должна быть неотрицательным числом в миллиметрах.')
        return None
    length = _number(match[1])
    if not length:
        return None
    if normalized(match[2] or '') == 'м':
        warn('conflicting_length_unit', 'В ячейке указаны метры. Формат отчёта использует миллиметры.')
        return None
    result = length / 1000
    if not _stored_decimal(result):
        warn('consumption_range', 'Норма расхода превышает допустимый размер или точность.')
        return None
    return result.normalize()


def _manual_nomenclature(correction, kind, catalog, unit, warn, error):
    if correction.metal_nomenclature_id:
        if kind != PositionType.PART or correction.metal_nomenclature_id not in catalog.metal_ids:
            error('invalid_nomenclature', 'Выберите существующий материал из металла для детали.')
            return '', None
        return 'metal', correction.metal_nomenclature_id
    pk = correction.goods_nomenclature_id
    if kind not in (PositionType.PART, PositionType.PURCHASED) or pk not in catalog.goods_units:
        error('invalid_nomenclature', 'Выберите существующую товарную номенклатуру для детали или комплектующего.')
        return '', None
    if kind == PositionType.PURCHASED and catalog.goods_units[pk] != unit:
        warn('component_unit', 'Единица количества расходится со складской. Позиция оставлена без привязки.')
        return '', None
    return 'goods', pk


def _make_position(row, kind, correction, parent, areas, catalog, warn, error, *,
                   rework, purchase_group=False, promoted=None):
    unit_text = row.unit if correction.unit is None else correction.unit
    unit = _UNITS.get(normalized(unit_text).rstrip('.'), '')
    if kind == PositionType.PURCHASED and not unit_text.strip():
        unit = GoodsKind.Unit.PCS
    if unit_text.strip() and not unit:
        warn('unknown_unit', f'Неизвестная единица количества: {unit_text}.')
        if correction.unit is not None:
            error('invalid_correction_unit', 'Выберите штуки, метры или килограммы.')
    if kind in (PositionType.ASSEMBLY, PositionType.PART) and unit_text.strip() and unit != 'pcs':
        error('invalid_count_unit', 'Для узла или детали количество должно быть указано в штуках.')
    wraps_purchase = rework or purchase_group
    if wraps_purchase and unit != GoodsKind.Unit.PCS:
        error('invalid_rework_unit', 'Количество покупного изделия внутри узла должно быть указано в штуках.')
    value = row.quantity if correction.quantity is None else correction.quantity
    quantity = _quantity(value, PositionType.ASSEMBLY if wraps_purchase else kind, unit, error)

    operations = []
    operation_target = wraps_purchase or kind in (PositionType.ASSEMBLY, PositionType.PART)
    if correction.area_id is not None:
        if correction.area_id not in areas.values() or not operation_target:
            error('invalid_operation_area', 'Для операции выберите существующий действующий участок.')
        else:
            description = 'Доработка покупного изделия' if rework else ' '.join(row.work.split())
            operations.append((correction.area_id, description))
    else:
        tokens = operation_tokens(row.work)
        if promoted and not any(normalized(token) == normalized(promoted[0]) for token, _ in tokens):
            tokens.append(promoted)
        for token, code in tokens:
            if code not in areas:
                warn('unknown_operation', f'Нет сопоставления с действующим участком: {token}.')
            elif operation_target:
                description = 'Сборка пневматики' if normalized(token) == 'пневматика' else token
                if (areas[code], description) not in operations:
                    operations.append((areas[code], description))
    if rework and not operations:
        error('missing_rework_operation', 'Укажите действующий участок для доработки покупного изделия.')

    metal, consumption, nomenclature_id, nomenclature_type = None, None, None, ''
    method, rule, unknown_mark, material_name = '', None, False, ''
    if kind == PositionType.PART:
        metal = catalog.describe(row.material)
        material_name = material_label(row.material, metal)
        unknown_mark = catalog.unknown_mark(metal)
        consumption = _consumption(row, warn)
    if correction.unlinked and kind in (PositionType.PART, PositionType.PURCHASED):
        if kind == PositionType.PART:
            warn('unlinked_material', f'Материал оставлен без складской привязки: {material_name}.' if material_name else
                 'Материал оставлен без складской привязки.')
        else:
            warn('unlinked_component', 'Комплектующее оставлено без складской привязки.')
    elif correction.goods_nomenclature_id or correction.metal_nomenclature_id:
        nomenclature_type, nomenclature_id = _manual_nomenclature(correction, kind, catalog, unit, warn, error)
        if nomenclature_id:
            method = 'manual'
    elif kind == PositionType.PART:
        matches, rule = catalog.material_matches(row.material, metal)
        if len(matches) == 1:
            nomenclature_type, nomenclature_id, _ = matches[0]
            method = 'alias' if rule else 'direct'
        else:
            method = 'ambiguous' if matches else ''
            warning = 'Найдено несколько складских материалов' if matches else 'Складской материал не найден'
            warn('ambiguous_material' if matches else 'unlinked_material',
                 f'{warning}: {material_name}.' if material_name else f'{warning}.')
    elif kind == PositionType.PURCHASED:
        matches = catalog.purchased(row.name, row.drawing)
        compatible = [pk for pk, goods_unit in matches if unit == goods_unit]
        if matches and len(compatible) != len(matches):
            warn('component_unit', 'Единица количества не подтверждена или расходится со складской.')
        if len(compatible) == 1:
            nomenclature_type, nomenclature_id = 'goods', compatible[0]
            method = 'direct'
        elif len(compatible) > 1 or (not unit and len(matches) > 1):
            method = 'ambiguous'
            warn('ambiguous_component', 'Найдено несколько складских комплектующих.')
        elif not matches:
            warn('unlinked_component', 'Складское комплектующее не найдено.')
    return Position(
        row, kind, quantity, unit, tuple(operations), metal, nomenclature_type,
        nomenclature_id, consumption, 'm' if consumption is not None else '',
        parent.source.row if parent else None, parent.number if parent else '',
        parent.depth + 1 if parent else 1, rework, correction, method, rule, unknown_mark, purchase_group,
    )


def _work_in_descendants(ordered, rows, parent_rows, excluded, corrections):
    work_below = {}
    for pk in reversed(ordered):
        row = rows[pk]
        parent = parent_rows[pk]
        correction = corrections.get(pk)
        has_work = has_production_work(row) or (correction is not None and correction.area_id is not None)
        work = row if pk not in excluded and has_work else work_below.get(pk)
        if work is not None and parent is not None:
            work_below[parent] = work
    return work_below


def _corrected_diagnostic(issue, corrections, omitted):
    if issue.row in omitted and issue.code != 'merged_data':
        return True
    correction = corrections.get(issue.row)
    correction_field = {'quantity': 'quantity', 'unit': 'unit', 'work': 'area_id'}.get(issue.field)
    return (correction is not None and correction_field is not None
            and getattr(correction, correction_field) is not None)


def _analyze_rows(workbook, *, owner_id, quantity_basis='', length_unit='', corrections=()):
    warnings, errors = [], []
    corrections = tuple(corrections)
    if quantity_basis not in ('', 'per_parent', 'total') or length_unit not in ('', 'мм', 'м'):
        raise ValueError('Неверный режим интерпретации количеств или единиц.')
    if 'total' in (quantity_basis, workbook.quantity_basis):
        errors.append(Diagnostic('conflicting_header', 'Формат отчёта использует количество на родительский узел.',
                                 workbook.header_row))
    if 'м' in (length_unit, workbook.length_unit):
        errors.append(Diagnostic('conflicting_header', 'Формат отчёта использует длину в миллиметрах.',
                                 workbook.header_row))
    service = tuple(row for row in workbook.rows if classify(row, has_children=False) == PositionType.SERVICE)
    service_set = set(service)
    rows = {row.row: row for row in workbook.rows if row not in service_set}
    edits = index_corrections(corrections, rows, errors)
    deletion_rows = {pk for pk, row in rows.items() if marked_for_deletion(row)}
    user_exclusions = {pk for pk, edit in edits.items() if edit.excluded is True}
    restored_rows = {pk for pk, edit in edits.items() if edit.excluded is False}
    excluded = (deletion_rows - restored_rows) | user_exclusions
    ordered, parent_rows, structural_errors = resolve_structure(rows, edits, excluded)
    errors.extend(structural_errors)
    parents = {parent for pk, parent in parent_rows.items() if pk not in excluded}
    automatic, internal, promoted = automatic_branches(rows, parent_rows, excluded, edits)
    work_below = _work_in_descendants(ordered, rows, parent_rows, excluded, edits)
    areas = dict(ProductionArea.objects.filter(is_active=True).values_list('code', 'pk'))
    catalog = _Catalog()
    by_row, positions = {}, []
    purchased_branches, purchased_descendants = {}, []
    with localcontext() as context:
        context.prec = 48
        for pk in ordered:
            row = rows[pk]
            correction = edits.get(pk, PositionCorrection(pk))

            def warn(code, message):
                warnings.append(Diagnostic(code, message, row.row, row.number))

            def error(code, message):
                errors.append(Diagnostic(code, message, row.row, row.number))

            parent_key = parent_rows[pk]
            if pk in internal:
                root = internal[pk]
                purchased_descendants.append(PurchasedDescendant(row, rows[root].number.strip(), root,
                                                                  'cylinder_internal'))
                continue
            if parent_key in purchased_branches:
                purchased_row = purchased_branches[parent_key]
                purchased_branches[pk] = purchased_row
                purchased_descendants.append(PurchasedDescendant(row, rows[purchased_row].number.strip(), purchased_row))
                if pk in edits and pk not in excluded:
                    error('suppressed_correction', 'Исправленная позиция входит в целиком покупное изделие. '
                          'Перенесите её, явно исключите или укажите доработку для покупного изделия.')
                continue
            if pk in excluded:
                continue
            parent = by_row.get(parent_key)
            inferred = classify(row, has_children=pk in parents)
            inferred, automatic_rework, purchase_group = automatic.get(pk, (inferred, False, False))
            kind = PositionType(correction.kind) if correction.kind is not None else inferred
            if correction.kind is None and correction.requires_rework is not None:
                kind = PositionType.PURCHASED
            rework = kind == PositionType.PURCHASED and (
                correction.requires_rework is True or (correction.requires_rework is None and automatic_rework)
            )
            if correction.requires_rework is not None and kind != PositionType.PURCHASED:
                error('invalid_rework_type', 'Признак доработки применяется только к покупному изделию.')
            if kind == PositionType.PURCHASED:
                work = row if has_production_work(row) else work_below.get(pk)
                needs_decision = (work is not None or (pk in parents and inferred != PositionType.PURCHASED))
                if not (rework or purchase_group) and correction.requires_rework is None and needs_decision and pk not in automatic:
                    message = ('Подтвердите закупку целиком или доработку для позиции с дочерним составом.'
                               if work is None else
                               f'Работа по покупному изделию или его составу указана в строке {work.row}, '
                               f'позиция {work.number}. Требуется решение о доработке.')
                    warn('purchase_requires_review', message)
                    kind = PositionType.MANUAL
                elif not (rework or purchase_group):
                    purchased_branches[pk] = pk
            if kind == PositionType.MANUAL:
                error('manual_classification', 'Тип позиции требует ручной классификации.')
            if parent_key in excluded:
                error('deleted_parent', f'Родительская позиция {rows[parent_key].number} исключена. '
                      'Уточните, куда входит дочерняя позиция.')
            if parent and not parent.is_assembly:
                error('nonassembly_parent', f'Родительская позиция {parent.number} не определена как сборочный узел.')
            if not row.name.strip() and not (
                kind == PositionType.PURCHASED and not (rework or purchase_group) and row.drawing.strip()
            ):
                error('missing_name', 'Не указано наименование позиции.')
            if rework or purchase_group or kind in (PositionType.PART, PositionType.ASSEMBLY):
                model = Part if kind == PositionType.PART else AssemblyUnit
                for field, value in (('name', row.name), ('drawing_number', row.drawing)):
                    if len(value.strip()) > model._meta.get_field(field).max_length:
                        error('field_length', 'Наименование или обозначение превышает допустимую длину.')
            position = _make_position(row, kind, correction, parent, areas, catalog, warn, error,
                                      rework=rework, purchase_group=purchase_group, promoted=promoted.get(pk))
            positions.append(position)
            by_row[pk] = position
    omitted = excluded | {entry.source.row for entry in purchased_descendants}
    warnings.extend(issue for issue in workbook.warnings if not _corrected_diagnostic(issue, edits, omitted))
    errors.extend(issue for issue in workbook.errors if not _corrected_diagnostic(issue, edits, omitted))
    if not positions:
        errors.append(Diagnostic('empty_report', 'В отчёте нет позиций для импорта.'))
    return ImportAnalysis(
        workbook=workbook, owner_id=owner_id, positions=tuple(positions), service_rows=service,
        deletion_rows=tuple(rows[pk] for pk in rows if pk in deletion_rows and pk in excluded),
        excluded_rows=tuple(rows[pk] for pk in rows if pk in user_exclusions),
        purchased_descendants=tuple(purchased_descendants), corrections=corrections,
        warnings=tuple(warnings), errors=tuple(errors),
    )


def _require_import_access(actor, analysis=None, *, mode='create', version=None):
    access = EquipmentAccess.for_user(actor)
    access.require_excel_import(mode, version)
    if analysis is not None and (not isinstance(analysis, ImportAnalysis) or analysis.owner_id != access.user_id):
        raise PermissionDenied('Результат анализа доступен сотруднику, который его создал.')
    return access


def analyze_excel(file, *, filename, actor, quantity_basis='', length_unit='', corrections=(), mode='create', version=None):
    """Проанализировать производственный отчёт; запросы к справочникам выполняются только на чтение."""
    access = _require_import_access(actor, mode=mode, version=version)
    try:
        workbook = read_workbook(file, filename=filename)
    except WorkbookError as exc:
        return ImportAnalysis(None, access.user_id, errors=(Diagnostic('workbook', str(exc)),))
    return _analyze_rows(
        workbook, owner_id=access.user_id, quantity_basis=quantity_basis,
        length_unit=length_unit, corrections=corrections,
    )


def reanalyze_excel(analysis, *, corrections, actor, mode='create', version=None):
    """Повторить анализ исходных строк с полным актуальным набором исправлений."""
    _require_import_access(actor, analysis, mode=mode, version=version)
    if analysis.workbook is None:
        return analysis
    return _analyze_rows(analysis.workbook, owner_id=analysis.owner_id, corrections=corrections)

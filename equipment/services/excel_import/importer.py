from dataclasses import asdict

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from equipment.models import AssemblyUnit, Part, ProductionArea, ProductionOperation, PurchasedComponent
from equipment.services import assembly
from equipment.services.equipment import _UNSET, _lock_category, create_equipment
from equipment.services.exceptions import EquipmentServiceError
from equipment.services.history import _composition_counts, _log_event
from equipment.services.validation import _edit_version, _operations_for_version
from warehouse.models import GoodsNomenclature, MetalNomenclature

from .classifier import PositionType
from .validation import ImportAnalysis, _analyze_rows, _require_import_access


def _insert_position(item):
    # Структура проверена анализом, справочники проверены под блокировкой.
    # Оставляем валидаторы полей и ограничения БД без запросов за каждым FK.
    item.clean_fields(exclude={field.name for field in item._meta.fields if field.many_to_one})
    item.save(force_insert=True)
    return item


def _save_component(version, parent_id, position, source, fields):
    return _insert_position(PurchasedComponent(
        version=version, assembly_unit_id=parent_id, excel_source=source,
        goods_nomenclature_id=position.nomenclature_id, unit=position.unit, **fields,
    ))


def position_source(position, analysis):
    row = position.source
    source = {
        **asdict(row), 'sheet': analysis.workbook.sheet,
        'quantity_basis': analysis.quantity_basis, 'length_unit': analysis.length_unit,
    }
    if position.correction and (changes := position.correction.as_data()):
        source['corrections'] = changes
    if position.metal:
        source['material_requirements'] = position.metal.as_data()
    if position.match_rule_id:
        source['material_match_rule'] = position.match_rule_id
    return source


def _save_imported_position(version, position, parent_id, analysis):
    row = position.source
    source = position_source(position, analysis)
    fields = {'quantity': position.quantity, 'notes': row.notes, 'display_order': row.row}
    if position.kind == PositionType.PURCHASED and not position.wraps_purchase:
        return _save_component(version, parent_id, position, source, fields)

    fields.update(name=row.name.strip(), drawing_number=row.drawing.strip())
    if position.is_assembly:
        unit = _insert_position(AssemblyUnit(
            version=version, parent_id=parent_id, excel_source=source, **fields,
        ))
        if position.wraps_purchase:
            _save_component(
                version, unit.pk, position, source,
                {'quantity': 1, 'notes': row.notes, 'display_order': row.row},
            )
        return unit

    fields.update(material_consumption=position.consumption, consumption_unit=position.consumption_unit)
    if position.nomenclature_type:
        fields[f'{position.nomenclature_type}_nomenclature_id'] = position.nomenclature_id
    return _insert_position(Part(
        version=version, assembly_unit_id=parent_id, excel_source=source, **fields,
    ))


def _save_exclusions(version, analysis):
    excluded = {}
    for reason, rows in (('marked', analysis.deletion_rows), ('manual', analysis.excluded_rows)):
        for row in rows:
            entry = excluded.setdefault(row.row, {'source': asdict(row), 'reasons': []})
            entry['reasons'].append(reason)
    for descendant in analysis.purchased_descendants:
        row = descendant.source
        entry = excluded.setdefault(row.row, {'source': asdict(row), 'reasons': []})
        entry['reasons'].append(descendant.reason)
        entry['purchased_row'] = descendant.purchased_row
    if not excluded and not version.excel_import_exclusions:
        return
    for correction in analysis.corrections:
        if correction.row in excluded:
            excluded[correction.row]['corrections'] = correction.as_data()
    for entry in excluded.values():
        entry['source']['sheet'] = analysis.workbook.sheet
    version.excel_import_exclusions = [entry for _, entry in sorted(excluded.items())]
    version.save(update_fields=['excel_import_exclusions'])


def _verified_analysis(analysis, access):
    if not isinstance(analysis, ImportAnalysis) or not analysis.can_import:
        raise EquipmentServiceError('Для создания черновика требуется анализ без критических ошибок.')
    current = _analyze_rows(
        analysis.workbook, owner_id=access.user_id, quantity_basis=analysis.quantity_basis,
        length_unit=analysis.length_unit, corrections=analysis.corrections,
    )
    if current != analysis:
        raise EquipmentServiceError('Результат анализа изменился. Выполните предварительный анализ повторно.')

    return current


def _lock_composition_references(positions):
    area_ids = {pk for position in positions for pk, _ in position.operations}
    areas = ProductionArea.objects.order_by('pk').select_for_update().in_bulk(area_ids)
    if areas.keys() != area_ids or any(not area.is_active for area in areas.values()):
        raise EquipmentServiceError('Производственные участки изменились. Повторите анализ.')

    goods_ids = {item.nomenclature_id for item in positions if item.nomenclature_type == 'goods'}
    goods = GoodsNomenclature.objects.select_related('kind').order_by('pk').select_for_update().in_bulk(goods_ids)
    if goods.keys() != goods_ids or any(
        item.kind == PositionType.PURCHASED and item.nomenclature_type == 'goods'
        and goods[item.nomenclature_id].unit != item.unit for item in positions
    ):
        raise EquipmentServiceError('Товарная номенклатура изменилась. Повторите анализ.')

    metal_ids = {item.nomenclature_id for item in positions if item.nomenclature_type == 'metal'}
    metals = MetalNomenclature.objects.order_by('pk').select_for_update().in_bulk(metal_ids)
    if metals.keys() != metal_ids:
        raise EquipmentServiceError('Номенклатура металлов изменилась. Повторите анализ.')


def _write_composition(version, current):
    _lock_composition_references(current.positions)
    node_ids = {None: None}
    operations = []
    for position in current.positions:
        try:
            saved = _save_imported_position(version, position, node_ids[position.parent_row], current)
            if position.is_assembly:
                node_ids[position.source.row] = saved.pk
                target = {'assembly_unit_id': saved.pk}
            else:
                target = {'part_id': saved.pk}
            operations.extend(ProductionOperation(area_id=area_id, work_description=description, **target)
                              for area_id, description in position.operations)
        except ValidationError as exc:
            detail = ' '.join(exc.messages)
            raise EquipmentServiceError(
                f'Excel, строка {position.source.row}, позиция {position.source.number}. {detail}'
            ) from exc
    ProductionOperation.objects.bulk_create(operations)
    _save_exclusions(version, current)


@transaction.atomic
def create_draft_from_excel(*, analysis, name, category_id, actor, responsible_designer_id=_UNSET,
                            description='', notes='', icon='', filename=''):
    """Создать новый черновик 1.0 из проверенного сервером результата анализа."""
    if connection.vendor == 'sqlite':
        _lock_category(category_id)
    access = _require_import_access(actor, analysis)
    access.initial_responsible(responsible_designer_id, default=_UNSET)
    current = _verified_analysis(analysis, access)
    version = create_equipment(name=name, category_id=category_id, actor=actor,
                               responsible_designer_id=responsible_designer_id,
                               description=description, notes=notes, icon=icon)
    _write_composition(version, current)
    _log_event(version, actor, 'import_excel', version, new={
        **_composition_counts(version),
        'filename': filename,
        'imported_positions': len(current.positions) + sum(item.wraps_purchase for item in current.positions),
        'corrected_rows': sum(bool(item.as_data()) for item in current.corrections),
        'excluded_rows': len(version.excel_import_exclusions),
        'warnings': [asdict(item) for item in current.warnings],
    })
    return version


def _replace_composition(version, tree):
    levels = tree.branch_levels(None)[1:]
    # Ветка может быть удалена только целиком внутри версии, включая операции.
    contents = assembly._branch_contents(version.pk, levels)
    _operations_for_version(version.pk).delete()
    version.parts.all().delete()
    version.purchased_components.all().delete()
    assembly._delete_assembly_levels(version, levels, contents=contents)


def _write_repeat_import(*, source, target, analysis, actor, mode, filename, comparison_digest):
    from .comparison import compare_composition, comparison_fingerprint
    from .session import reference_objects

    access = _require_import_access(actor, analysis, mode=mode, version=source)
    current = _verified_analysis(analysis, access)
    comparison, tree = compare_composition(source, current, reference_objects(current))
    if comparison_fingerprint(comparison) != comparison_digest:
        raise EquipmentServiceError('Сравнение изменилось. Повторите анализ перед подтверждением.')
    old = _composition_counts(source)
    if mode == 'replace':
        _replace_composition(source, tree)
    _write_composition(target, current)
    _log_event(target, actor, 'replace_draft_excel' if mode == 'replace' else 'create_version_excel',
               target, old=old, new={
                   **_composition_counts(target), 'filename': filename, 'source_number': source.number,
                   'comparison': comparison,
               })
    return target


@transaction.atomic
def import_into_version(*, mode, source_version_id, expected_revision, analysis, actor, filename, comparison_digest):
    """Сохранить результат повторного импорта под блокировкой версии и оборудования."""
    from equipment.services.copying import _allocate_version, _lock_new_version_source

    kwargs = dict(analysis=analysis, actor=actor, mode=mode, filename=filename, comparison_digest=comparison_digest)
    if mode == 'replace':
        with _edit_version(version_id=source_version_id, expected_revision=expected_revision, actor=actor) as source:
            return _write_repeat_import(source=source, target=source, **kwargs)
    if mode == 'new-version':
        source = _lock_new_version_source(source_version_id, expected_revision, actor)
        return _write_repeat_import(source=source, target=_allocate_version(source, actor), **kwargs)
    raise EquipmentServiceError('Неизвестный режим повторного импорта.')

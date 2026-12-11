from dataclasses import asdict

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from equipment.models import AssemblyUnit, Part, ProductionOperation, PurchasedComponent
from equipment.services import assembly, parts
from equipment.services.equipment import _UNSET, _lock_category, create_equipment
from equipment.services.exceptions import EquipmentServiceError
from equipment.services.history import _composition_counts, _log_event
from equipment.services.operations import _save_operation
from equipment.services.validation import _save_position

from .classifier import PositionType
from .validation import ImportAnalysis, _analyze_rows, _require_import_access


def _save_component(version, parent_id, position, source, fields):
    return _save_position(PurchasedComponent(
        version=version, assembly_unit_id=parent_id, excel_source=source,
        goods_nomenclature_id=position.nomenclature_id, unit=position.unit,
    ), fields, parts._COMPONENT_FIELDS)


def _save_imported_position(version, position, parent_id, analysis):
    row = position.source
    source = {
        **asdict(row), 'sheet': analysis.workbook.sheet,
        'quantity_basis': analysis.quantity_basis, 'length_unit': analysis.length_unit,
    }
    if position.correction and (changes := position.correction.as_data()):
        source['corrections'] = changes
    fields = {'quantity': position.quantity, 'notes': row.notes, 'display_order': row.row}
    if position.kind == PositionType.PURCHASED and not position.requires_rework:
        return _save_component(version, parent_id, position, source, fields)

    fields.update(name=row.name.strip(), drawing_number=row.drawing.strip())
    if position.is_assembly:
        unit = _save_position(AssemblyUnit(
            version=version, parent_id=parent_id, excel_source=source,
        ), fields, assembly._FIELDS)
        if position.requires_rework:
            _save_component(
                version, unit.pk, position, source,
                {'quantity': 1, 'notes': row.notes, 'display_order': row.row},
            )
        return unit

    fields.update(material_consumption=position.consumption, consumption_unit=position.consumption_unit)
    if position.nomenclature_type:
        fields[f'{position.nomenclature_type}_nomenclature_id'] = position.nomenclature_id
    return _save_position(Part(
        version=version, assembly_unit_id=parent_id, excel_source=source,
    ), fields, parts._PART_FIELDS)


def _save_exclusions(version, analysis):
    excluded = {}
    for reason, rows in (('marked', analysis.deletion_rows), ('manual', analysis.excluded_rows)):
        for row in rows:
            entry = excluded.setdefault(row.row, {'source': asdict(row), 'reasons': []})
            entry['reasons'].append(reason)
    for descendant in analysis.purchased_descendants:
        row = descendant.source
        entry = excluded.setdefault(row.row, {'source': asdict(row), 'reasons': []})
        entry['reasons'].append('purchased')
        entry['purchased_row'] = descendant.purchased_row
    if not excluded:
        return
    for correction in analysis.corrections:
        if correction.row in excluded:
            excluded[correction.row]['corrections'] = correction.as_data()
    for entry in excluded.values():
        entry['source']['sheet'] = analysis.workbook.sheet
    version.excel_import_exclusions = [entry for _, entry in sorted(excluded.items())]
    version.save(update_fields=['excel_import_exclusions'])


@transaction.atomic
def create_draft_from_excel(*, analysis, name, category_id, actor, responsible_designer_id=_UNSET):
    """Создать новый черновик 1.0 из проверенного сервером результата анализа."""
    if connection.vendor == 'sqlite':
        _lock_category(category_id)
    access = _require_import_access(actor, analysis)
    access.initial_responsible(responsible_designer_id, default=_UNSET)
    if not isinstance(analysis, ImportAnalysis) or not analysis.can_import:
        raise EquipmentServiceError('Для создания черновика требуется анализ без критических ошибок.')
    current = _analyze_rows(
        analysis.workbook, owner_id=access.user_id, quantity_basis=analysis.quantity_basis,
        length_unit=analysis.length_unit, corrections=analysis.corrections,
    )
    if current != analysis:
        raise EquipmentServiceError('Результат анализа изменился. Выполните предварительный анализ повторно.')

    version = create_equipment(name=name, category_id=category_id, actor=actor,
                               responsible_designer_id=responsible_designer_id)

    # Версия только что создана внутри транзакции. Её состав недоступен другим редакторам.
    node_ids = {None: None}
    for position in current.positions:
        try:
            saved = _save_imported_position(version, position, node_ids[position.parent_row], current)
            if position.is_assembly:
                node_ids[position.source.row] = saved.pk
                target = {'assembly_unit_id': saved.pk}
            else:
                target = {'part_id': saved.pk}
            for area_id, description in position.operations:
                _save_operation(ProductionOperation(), version, {
                    **target, 'area_id': area_id, 'work_description': description,
                })
        except ValidationError as exc:
            detail = ' '.join(exc.messages)
            raise EquipmentServiceError(
                f'Excel, строка {position.source.row}, позиция {position.source.number}. {detail}'
            ) from exc
    _save_exclusions(version, current)
    _log_event(version, actor, 'import_excel', version, new=_composition_counts(version))
    return version

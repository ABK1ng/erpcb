from equipment.models import ProductionArea, ProductionOperation

from .exceptions import EquipmentServiceError
from .history import _log_position_change, _log_position_deletion
from .validation import _edit_version, _get_position, _locked_reference, _operations_for_version, _save_position


_FIELDS = {'area_id', 'work_description', 'display_order', 'part_id', 'assembly_unit_id'}


def _save_operation(operation, version, changes):
    part_id = changes.get('part_id', operation.part_id)
    assembly_unit_id = changes.get('assembly_unit_id', operation.assembly_unit_id)
    if (part_id is None) == (assembly_unit_id is None):
        raise EquipmentServiceError('Выберите одну деталь или один сборочный узел.')
    if part_id is not None:
        _get_position(version.parts, part_id)
    else:
        _get_position(version.assembly_units, assembly_unit_id)

    area_id = changes.get('area_id', operation.area_id)
    target_changed = (part_id, assembly_unit_id) != (operation.part_id, operation.assembly_unit_id)
    if operation.pk is None or area_id != operation.area_id or target_changed:
        area = _locked_reference(ProductionArea.objects.filter(pk=area_id), 'is_active')
        if area is None or not area.is_active:
            raise EquipmentServiceError({'area': 'Выберите действующий производственный участок.'})
    return _save_position(operation, changes, _FIELDS)


def add_operation(*, version_id, expected_revision, actor, **fields):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        operation = ProductionOperation()
        with _log_position_change(version, actor, operation, _FIELDS):
            return _save_operation(operation, version, fields)


def update_operation(*, version_id, operation_id, expected_revision, actor, **changes):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        operation = _get_position(_operations_for_version(version.pk), operation_id)
        with _log_position_change(version, actor, operation, _FIELDS):
            return _save_operation(operation, version, changes)


def delete_operation(*, version_id, operation_id, expected_revision, actor):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        operation = _get_position(_operations_for_version(version.pk), operation_id)
        _log_position_deletion(version, actor, operation, _FIELDS)
        return operation.delete()

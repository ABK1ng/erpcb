from equipment.models import Part, PurchasedComponent
from warehouse.models import GoodsNomenclature

from .exceptions import EquipmentServiceError
from .history import _log_position_change, _log_position_deletion
from .validation import _edit_version, _get_position, _save_position


_PART_FIELDS = {
    'name', 'drawing_number', 'quantity', 'assembly_unit_id', 'metal_nomenclature_id',
    'goods_nomenclature_id', 'material_consumption', 'consumption_unit', 'description',
    'notes', 'display_order',
}
_COMPONENT_FIELDS = {'goods_nomenclature_id', 'quantity', 'assembly_unit_id', 'notes', 'display_order'}
_COMPONENT_HISTORY_FIELDS = _COMPONENT_FIELDS | {'unit'}


def add_part(*, version_id, expected_revision, actor, **fields):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        part = Part(version=version)
        with _log_position_change(version, actor, part, _PART_FIELDS):
            return _save_position(part, fields, _PART_FIELDS)


def update_part(*, version_id, part_id, expected_revision, actor, **changes):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        part = _get_position(version.parts, part_id)
        with _log_position_change(version, actor, part, _PART_FIELDS, parent_field='assembly_unit_id'):
            return _save_position(part, changes, _PART_FIELDS)


def move_part(*, version_id, part_id, assembly_unit_id, expected_revision, actor):
    return update_part(
        version_id=version_id, part_id=part_id, assembly_unit_id=assembly_unit_id,
        expected_revision=expected_revision, actor=actor,
    )


def delete_part(*, version_id, part_id, expected_revision, actor):
    from .operations import _FIELDS as operation_fields

    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        part = _get_position(version.parts, part_id)
        for operation in part.operations.all():
            _log_position_deletion(version, actor, operation, operation_fields)
        _log_position_deletion(version, actor, part, _PART_FIELDS)
        return part.delete()


def _save_component(component, changes):
    if component.pk is None or 'goods_nomenclature_id' in changes:
        goods = GoodsNomenclature.objects.select_related('kind').filter(
            pk=changes.get('goods_nomenclature_id'),
        ).first()
        if goods is None:
            raise EquipmentServiceError({'goods_nomenclature': 'Складская номенклатура не найдена.'})
        component.goods_nomenclature = goods
        component.unit = goods.unit
    return _save_position(component, changes, _COMPONENT_FIELDS)


def add_component(*, version_id, expected_revision, actor, **fields):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        component = PurchasedComponent(version=version)
        with _log_position_change(version, actor, component, _COMPONENT_HISTORY_FIELDS):
            return _save_component(component, fields)


def update_component(*, version_id, component_id, expected_revision, actor, **changes):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        component = _get_position(version.purchased_components, component_id)
        with _log_position_change(version, actor, component, _COMPONENT_HISTORY_FIELDS, parent_field='assembly_unit_id'):
            return _save_component(component, changes)


def move_component(*, version_id, component_id, assembly_unit_id, expected_revision, actor):
    return update_component(
        version_id=version_id, component_id=component_id, assembly_unit_id=assembly_unit_id,
        expected_revision=expected_revision, actor=actor,
    )


def delete_component(*, version_id, component_id, expected_revision, actor):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        component = _get_position(version.purchased_components, component_id)
        _log_position_deletion(version, actor, component, _COMPONENT_HISTORY_FIELDS)
        return component.delete()

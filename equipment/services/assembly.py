from dataclasses import dataclass

from django.db.models import Q

from equipment.access import EquipmentAccess
from equipment.models import AssemblyUnit, EquipmentVersion, Part, ProductionOperation, PurchasedComponent
from equipment.permissions import EDIT_ASSIGNED, VIEW_TEMPLATES

from .exceptions import InvalidStructure
from .history import _log_position_change, _log_position_deletion
from .structure import _AssemblyTree
from .validation import _edit_version, _get_position, _operations_for_version, _save_position


_FIELDS = {'name', 'parent_id', 'drawing_number', 'quantity', 'description', 'notes', 'display_order'}


@dataclass(frozen=True)
class BranchContents:
    assembly_unit_ids: tuple[int, ...]
    part_ids: tuple[int, ...]
    component_ids: tuple[int, ...]
    operation_ids: tuple[int, ...]


def add_assembly(*, version_id, expected_revision, actor, **fields):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        unit = AssemblyUnit(version=version)
        with _log_position_change(version, actor, unit, _FIELDS):
            return _save_position(unit, fields, _FIELDS)


def update_assembly(*, version_id, assembly_id, expected_revision, actor, **changes):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        unit = _get_position(version.assembly_units, assembly_id)
        with _log_position_change(version, actor, unit, _FIELDS, parent_field='parent_id'):
            return _save_position(unit, changes, _FIELDS)


def move_assembly(*, version_id, assembly_id, parent_id, expected_revision, actor):
    return update_assembly(
        version_id=version_id, assembly_id=assembly_id, parent_id=parent_id,
        expected_revision=expected_revision, actor=actor,
    )


def _branch_contents(version_id, levels):
    node_ids = tuple(node_id for level in levels for node_id in level)
    if AssemblyUnit.objects.filter(parent_id__in=node_ids).exclude(version_id=version_id).exists():
        raise InvalidStructure('В ветви есть узлы другой версии.')

    parts = Part.objects.filter(assembly_unit_id__in=node_ids)
    components = PurchasedComponent.objects.filter(assembly_unit_id__in=node_ids)
    if parts.exclude(version_id=version_id).exists() or components.exclude(version_id=version_id).exists():
        raise InvalidStructure('В ветви есть детали или комплектующие другой версии.')
    operations = ProductionOperation.objects.filter(
        Q(assembly_unit_id__in=node_ids) | Q(part_id__in=parts.order_by().values('pk')),
    )
    return BranchContents(
        node_ids, tuple(parts.values_list('pk', flat=True)), tuple(components.values_list('pk', flat=True)),
        tuple(operations.values_list('pk', flat=True)),
    )


def inspect_branch(*, version_id, assembly_id, actor):
    """Вернуть идентификаторы всех записей, затрагиваемых удалением ветви."""
    access = EquipmentAccess.for_user(actor)
    access.require(VIEW_TEMPLATES)
    version = _get_position(EquipmentVersion.objects.select_related('equipment'), version_id)
    access.require_version(EDIT_ASSIGNED, version)
    unit = _get_position(version.assembly_units, assembly_id)
    tree = _AssemblyTree(version_id)
    return _branch_contents(version_id, tree.branch_levels(unit.pk))


def _delete_assembly_levels(version, levels, *, contents=None):
    if contents is None:
        contents = _branch_contents(version.pk, levels)
    # Удаляем от листьев к корням, чтобы не увеличивать глубину рекурсии Django Collector.
    for level in reversed(levels):
        version.assembly_units.filter(pk__in=level).delete()
    return contents


def _log_composition_deletions(version, actor, contents=None):
    from .operations import _FIELDS as operation_fields
    from .parts import _COMPONENT_HISTORY_FIELDS, _PART_FIELDS

    for positions, fields, ids in (
        (version.assembly_units.all(), _FIELDS, 'assembly_unit_ids'),
        (version.parts.all(), _PART_FIELDS, 'part_ids'),
        (version.purchased_components.all(), _COMPONENT_HISTORY_FIELDS, 'component_ids'),
        (_operations_for_version(version.pk), operation_fields, 'operation_ids'),
    ):
        if contents is not None:
            positions = positions.filter(pk__in=getattr(contents, ids))
        for position in positions:
            _log_position_deletion(version, actor, position, fields)


def delete_assembly(*, version_id, assembly_id, expected_revision, actor):
    with _edit_version(version_id=version_id, expected_revision=expected_revision, actor=actor) as version:
        unit = _get_position(version.assembly_units, assembly_id)
        tree = _AssemblyTree(version.pk)
        levels = tree.branch_levels(unit.pk)
        contents = _branch_contents(version.pk, levels)
        _log_composition_deletions(version, actor, contents)
        return _delete_assembly_levels(version, levels, contents=contents)

from django.db import connection, transaction

from equipment.access import EquipmentAccess
from equipment.models import AssemblyUnit, EquipmentCategory, EquipmentVersion, Part, ProductionOperation
from equipment.models import PurchasedComponent
from equipment.permissions import COPY_TEMPLATES, VIEW_TEMPLATES

from .equipment import _UNSET, create_equipment
from .exceptions import EquipmentDetailsConflict, EquipmentServiceError, InvalidStructure
from .history import _composition_counts, _log_event
from .lifecycle import _number_key
from .photos import copy_photo, with_photo_transaction
from .structure import _AssemblyTree
from .validation import (
    _edit_version, _get_position, _lock_version, _operations_for_version, _require_revision, _version_equipment,
)


def _copy_fields(instance, *fields):
    return {field: getattr(instance, field) for field in fields}


def _clone_composition(source, target):
    """Записать копию под блокировкой источника и защищённой целью."""
    tree = _AssemblyTree(source.pk)
    node_ids = {None: None}
    for level in tree.branch_levels(None)[1:]:
        nodes = AssemblyUnit.objects.bulk_create([
            AssemblyUnit(
                version=target, parent_id=node_ids[node.parent_id],
                **_copy_fields(node, 'name', 'drawing_number', 'quantity', 'description', 'notes', 'display_order',
                               'excel_source'),
            )
            for node in map(tree.nodes.__getitem__, level)
        ])
        node_ids.update((node_id, node.pk) for node_id, node in zip(level, nodes, strict=True))

    part_ids = {None: None}
    try:
        parts = list(source.parts.all())
        new_parts = Part.objects.bulk_create([
            Part(
                version=target, assembly_unit_id=node_ids[part.assembly_unit_id],
                **_copy_fields(
                    part, 'name', 'drawing_number', 'quantity', 'metal_nomenclature_id', 'goods_nomenclature_id',
                    'material_consumption', 'consumption_unit', 'description', 'notes', 'display_order', 'excel_source',
                ),
            )
            for part in parts
        ])
        part_ids.update((part.pk, new_part.pk) for part, new_part in zip(parts, new_parts, strict=True))

        PurchasedComponent.objects.bulk_create([
            PurchasedComponent(
                version=target, assembly_unit_id=node_ids[component.assembly_unit_id],
                **_copy_fields(component, 'goods_nomenclature_id', 'quantity', 'unit', 'notes', 'display_order',
                               'excel_source'),
            )
            for component in source.purchased_components.all()
        ])
        ProductionOperation.objects.bulk_create([
            ProductionOperation(
                part_id=part_ids[operation.part_id], assembly_unit_id=node_ids[operation.assembly_unit_id],
                **_copy_fields(operation, 'area_id', 'work_description', 'display_order'),
            )
            for operation in _operations_for_version(source.pk)
        ])
    except KeyError as exc:
        raise InvalidStructure('Позиция или операция ссылается на объект за пределами исходной версии.') from exc
    if source.excel_import_exclusions:
        target.excel_import_exclusions = source.excel_import_exclusions
        target.save(update_fields=['excel_import_exclusions'])


@transaction.atomic
def _copy_composition(*, source_version_id, target_version_id, expected_revision, actor):
    """Внутренняя точка входа для заполнения существующего пустого черновика."""
    if source_version_id == target_version_id:
        raise EquipmentServiceError('Для копирования состава выберите другую целевую версию.')
    if connection.vendor == 'postgresql':
        # Общие строки оборудования блокируются в одном порядке при встречном копировании.
        list(_version_equipment((source_version_id, target_version_id))
             .order_by('pk').select_for_update())
    with _edit_version(version_id=target_version_id, expected_revision=expected_revision, actor=actor) as target:
        access = EquipmentAccess.for_user(actor)
        access.require(COPY_TEMPLATES)
        access.require(VIEW_TEMPLATES)
        source = _get_position(EquipmentVersion.objects.select_for_update(), source_version_id)
        if target.assembly_units.exists() or target.parts.exists() or target.purchased_components.exists():
            raise EquipmentServiceError('Для копирования состава требуется пустая версия.')
        _clone_composition(source, target)
        _log_event(target, actor, 'copy_composition', target,
                   new={'source_version_id': source.pk, **_composition_counts(target)})
        return target


@with_photo_transaction(copying=True)
def copy_equipment(*, source_version_id, name, actor, category_id=None, responsible_designer_id=_UNSET,
                   expected_revision=_UNSET, expected_equipment_updated_at=_UNSET, _created_files):
    """Вернуть начальную версию нового шаблона с независимой копией состава."""
    source = _lock_version(source_version_id)
    access = EquipmentAccess.for_user(actor)
    access.require(COPY_TEMPLATES)
    access.require(VIEW_TEMPLATES)
    if source is None:
        raise EquipmentServiceError('Исходная версия оборудования не найдена.')
    if expected_revision is not _UNSET:
        _require_revision(source, expected_revision)
    if expected_equipment_updated_at is not _UNSET and source.equipment.updated_at != expected_equipment_updated_at:
        raise EquipmentDetailsConflict()
    target = create_equipment(
        name=name, category_id=source.equipment.category_id if category_id is None else category_id,
        actor=actor, responsible_designer_id=responsible_designer_id,
        icon=source.equipment.icon,
        description=source.description, notes=source.notes,
    )
    _clone_composition(source, target)
    copy_photo(source.equipment, target.equipment, _created_files)
    if target.equipment.photo:
        _log_event(target, actor, 'update_photo', target.equipment, new={'photo': 'copy'})
    _log_event(target, actor, 'copy_equipment', target,
               new={'source_version_id': source.pk, **_composition_counts(target)})
    return target


def _lock_new_version_source(source_version_id, expected_revision, actor):
    source = _lock_version(source_version_id)
    access = EquipmentAccess.for_user(actor)
    access.require(COPY_TEMPLATES)
    access.require(VIEW_TEMPLATES)
    if source is None or source.status != EquipmentVersion.Status.APPROVED:
        raise EquipmentServiceError('Новая версия создаётся из действующей утверждённой версии.')
    access.require_equipment_edit(source.equipment)
    _require_revision(source, expected_revision)
    return source


def _allocate_version(source, actor):
    """Назначить номер черновику под общей блокировкой оборудования."""
    used_versions = source.equipment.versions.values_list('number', flat=True)
    historical_versions = source.equipment.change_log.filter(
        action__in=('create_version', 'create_version_excel', 'delete_draft'),
    ).exclude(version_number='').values_list('version_number', flat=True)
    major, minor = max(map(_number_key, (*used_versions, *historical_versions)))
    target = EquipmentVersion(
        equipment=source.equipment, number=f'{major}.{minor + 1}', created_by=actor,
        description=source.description, notes=source.notes,
    )
    target.full_clean()
    target.save()
    return target


@transaction.atomic
def create_new_version(*, source_version_id, expected_revision, actor):
    """Создать черновик текущего оборудования на основании его действующей версии."""
    source = _lock_new_version_source(source_version_id, expected_revision, actor)
    target = _allocate_version(source, actor)
    _clone_composition(source, target)
    _log_event(target, actor, 'create_version', target,
               new={'source_version_id': source.pk, **_composition_counts(target)})
    return target

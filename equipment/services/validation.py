from contextlib import contextmanager

from django.db import connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from equipment.access import EquipmentAccess
from equipment.models import Equipment, EquipmentVersion, ProductionOperation
from equipment.permissions import DELETE_ALL, DELETE_OWN, EDIT_ALL, EDIT_ASSIGNED, VIEW_TEMPLATES

from .exceptions import DraftRequired, EquipmentServiceError, RevisionConflict


def _locked_reference(query, field):
    if connection.vendor == 'sqlite':
        # Справочник защищён и на SQLite, где SELECT FOR UPDATE игнорируется.
        query.update(**{field: F(field)})
    return query.select_for_update().first()


def _version_equipment(version_ids):
    return Equipment.objects.filter(pk__in=EquipmentVersion.objects.filter(
        pk__in=version_ids,
    ).order_by().values('equipment_id'))


def _lock_version(version_id):
    # Все операции с существующим шаблоном сначала блокируют общую строку Equipment.
    equipment = _locked_reference(_version_equipment((version_id,)), 'name')
    if equipment is None:
        return None
    version = equipment.versions.select_for_update().filter(pk=version_id).first()
    if version is not None:
        version.equipment = equipment
    return version


def _require_revision(version, expected_revision):
    if type(expected_revision) is not int or expected_revision < 1:
        raise EquipmentServiceError('Укажите положительный целочисленный номер ревизии.')
    if version.revision != expected_revision:
        raise RevisionConflict(expected_revision, version.revision)


@contextmanager
def _edit_version(*, version_id, expected_revision, actor, action=EDIT_ASSIGNED):
    """Заблокировать версию и проверить доступ до сохранения изменений состава."""
    with transaction.atomic():
        version = _lock_version(version_id)

        access = EquipmentAccess.for_user(actor)
        if action == EDIT_ASSIGNED and not access.allows(EDIT_ALL):
            access.require(EDIT_ASSIGNED)
        if action == DELETE_OWN and not access.allows(DELETE_ALL):
            access.require(DELETE_OWN)

        if version is None:
            raise EquipmentServiceError('Версия оборудования не найдена.')
        if action == EDIT_ASSIGNED:
            access.require_equipment_edit(version.equipment)
        if version.status != EquipmentVersion.Status.DRAFT:
            raise DraftRequired('Менять состав можно только в черновике.')
        access.require_version(action, version)
        _require_revision(version, expected_revision)
        version.revision += 1
        version.updated_at = timezone.now()
        version.save(update_fields=['revision', 'updated_at'])
        yield version


def _view_version(version_id, actor):
    EquipmentAccess.for_user(actor).require(VIEW_TEMPLATES)
    return _get_position(EquipmentVersion.objects.all(), version_id)


def _get_position(query, position_id):
    position = query.filter(pk=position_id).first()
    if position is None:
        raise EquipmentServiceError('Позиция не найдена в указанной версии.')
    return position


def _operations_for_version(version_id):
    return ProductionOperation.objects.filter(
        Q(assembly_unit__version_id=version_id) | Q(part__version_id=version_id),
    )


def _part_composition_issues(part, *, has_operations):
    if part.metal_nomenclature_id is None and part.goods_nomenclature_id is None:
        source = part.excel_source
        imported = isinstance(source, dict) and str(source.get('material') or '').strip()
        yield 'unlinked_material' if imported else 'missing_material'
    if part.material_consumption is None:
        yield 'missing_consumption'
    if not has_operations:
        yield 'missing_operations'


def _save_position(position, changes, fields):
    unknown = changes.keys() - fields
    if unknown:
        raise EquipmentServiceError(f'Недоступные для изменения поля: {", ".join(sorted(unknown))}.')
    for field, value in changes.items():
        setattr(position, field, value)
    if 'name' in fields and isinstance(position.name, str):
        position.name = position.name.strip()
    position.full_clean()
    position.save()
    return position

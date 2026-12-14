from django.db import IntegrityError, transaction
from django.utils import timezone

from equipment.access import EquipmentAccess, validate_responsible_designer
from equipment.models import Equipment, EquipmentCategory, EquipmentVersion
from equipment.permissions import ASSIGN_DESIGNER, CREATE_TEMPLATES, DELETE_OWN, EDIT_ALL, EDIT_ASSIGNED

from .assembly import _branch_contents, _delete_assembly_levels, _log_composition_deletions
from .exceptions import DraftRequired, EquipmentDetailsConflict, EquipmentServiceError, InvalidStructure
from .history import _composition_counts, _log_event, _values
from .photos import set_photo, with_photo_transaction
from .structure import _AssemblyTree
from .validation import _edit_version, _locked_reference, _require_revision, _save_position


_UNSET = object()
_FIELDS = {'name', 'category_id', 'responsible_designer_id', 'icon'}


def _lock_category(category_id):
    return _locked_reference(EquipmentCategory.objects.filter(pk=category_id), 'is_active')


def _require_active_category(category):
    if category is None or not category.is_active:
        raise EquipmentServiceError({'category': 'Выберите действующую категорию оборудования.'})
    return category


def _save_equipment(equipment, changes):
    try:
        with transaction.atomic():
            return _save_position(equipment, changes, _FIELDS)
    except IntegrityError as exc:
        # Уникальный индекс защищает и от одновременного создания в разных категориях.
        if Equipment.objects.filter(name=equipment.name).exclude(pk=equipment.pk).exists():
            raise EquipmentServiceError({'name': 'Оборудование с таким наименованием уже существует.'}) from exc
        raise


@with_photo_transaction()
def create_equipment(
    *, name, category_id, actor, responsible_designer_id=_UNSET, description='', notes='', icon='',
    photo=None, _created_files,
):
    """Создать шаблон и вернуть его начальную версию."""
    category = _lock_category(category_id)
    access = EquipmentAccess.for_user(actor)
    access.require(CREATE_TEMPLATES)
    responsible_designer_id = access.initial_responsible(responsible_designer_id, default=_UNSET)
    validate_responsible_designer(responsible_designer_id)
    _require_active_category(category)

    equipment = _save_equipment(Equipment(created_by=actor), {
        'name': name,
        'category_id': category.pk,
        'responsible_designer_id': responsible_designer_id,
        'icon': icon,
    })
    version = EquipmentVersion(
        equipment=equipment, created_by=actor, description=description, notes=notes,
    )
    version.full_clean()
    version.save()
    _log_event(version, actor, 'create_equipment', equipment, new=_values(equipment, _FIELDS))
    if photo is not None:
        _log_event(version, actor, 'update_photo', equipment, new={'photo': set_photo(equipment, photo, _created_files)})
    return version


@with_photo_transaction()
def update_equipment(
    *, equipment_id, actor, name=_UNSET, category_id=_UNSET, responsible_designer_id=_UNSET,
    icon=_UNSET, photo=_UNSET, description=_UNSET, notes=_UNSET, version_id=None, expected_revision=None,
    expected_equipment_updated_at=_UNSET, _created_files,
):
    """Изменить реквизиты шаблона."""
    equipment = _locked_reference(Equipment.objects.filter(pk=equipment_id), 'name')
    access = EquipmentAccess.for_user(actor)
    if not access.allows(EDIT_ALL):
        access.require(EDIT_ASSIGNED)
    if equipment is None:
        raise EquipmentServiceError('Шаблон оборудования не найден.')
    access.require_equipment_edit(equipment)
    if responsible_designer_id is not _UNSET:
        access.require(ASSIGN_DESIGNER)
        validate_responsible_designer(responsible_designer_id)
    draft = equipment.versions.filter(status=EquipmentVersion.Status.DRAFT).first()
    pending = equipment.versions.filter(status=EquipmentVersion.Status.PENDING).first()
    requires_draft = any(field is not _UNSET for field in (name, category_id, icon, photo, description, notes))
    if requires_draft and (draft is None or pending is not None):
        raise DraftRequired('Для изменения реквизитов нужен черновик без версий на согласовании.')
    selected = None
    if version_id is not None:
        selected = equipment.versions.filter(pk=version_id).first()
        if selected is None:
            raise EquipmentServiceError('Версия не найдена в указанном шаблоне.')
        if requires_draft and selected.status != EquipmentVersion.Status.DRAFT:
            raise DraftRequired('Редактировать реквизиты можно из черновика.')
        _require_revision(selected, expected_revision)
    elif any(field is not _UNSET for field in (description, notes, photo)):
        raise DraftRequired('Укажите редактируемый черновик и его ревизию.')
    if expected_equipment_updated_at is not _UNSET and equipment.updated_at != expected_equipment_updated_at:
        raise EquipmentDetailsConflict()
    changes = {}
    if name is not _UNSET:
        changes['name'] = name
    if category_id is not _UNSET:
        changes['category_id'] = _require_active_category(_lock_category(category_id)).pk
    if responsible_designer_id is not _UNSET:
        changes['responsible_designer_id'] = responsible_designer_id
    if icon is not _UNSET:
        changes['icon'] = icon
    changes = {field: value for field, value in changes.items() if getattr(equipment, field) != value}
    version = selected or draft or pending or equipment.approved_version or equipment.versions.first()
    version_changes = {field: value for field, value in (('description', description), ('notes', notes))
                       if value is not _UNSET and getattr(version, field) != value}
    change_photo = photo is not _UNSET and (photo is not None or equipment.photo)
    if not changes and not version_changes and not change_photo:
        return equipment
    if version is None:
        raise DraftRequired('Для изменения реквизитов нужна версия оборудования.')
    old = _values(equipment, changes)
    if changes:
        _save_equipment(equipment, changes)
    new = _values(equipment, changes)
    designer_field = 'responsible_designer_id'
    if old.get(designer_field) != new.get(designer_field):
        _log_event(version, actor, 'assign_designer', equipment,
                   old={designer_field: old[designer_field]}, new={designer_field: new[designer_field]})
    metadata = changes.keys() - {designer_field}
    if any(old[field] != new[field] for field in metadata):
        _log_event(version, actor, 'update_equipment', equipment,
                   old={field: old[field] for field in metadata}, new={field: new[field] for field in metadata})
    if version_changes:
        old_version = _values(version, version_changes)
        for field, value in version_changes.items():
            setattr(version, field, value)
        version.full_clean()
        _log_event(version, actor, 'update_version_details', version, old=old_version,
                   new=_values(version, version_changes))
    if change_photo:
        _log_event(version, actor, 'update_photo', equipment, new={'photo': set_photo(equipment, photo, _created_files)})
    if selected and selected.status == EquipmentVersion.Status.DRAFT:
        version.revision += 1
        version.updated_at = timezone.now()
        version.save(update_fields=[*version_changes, 'revision', 'updated_at'])
    return equipment


def delete_draft(*, version_id, expected_revision, actor):
    """Удалить доступный черновик и сохранить его историю."""
    with _edit_version(
        version_id=version_id, expected_revision=expected_revision, actor=actor, action=DELETE_OWN,
    ) as version:
        tree = _AssemblyTree(version.pk)
        roots = tree.children[None]
        levels = [roots]
        while children := [child for parent in levels[-1] for child in tree.children[parent]]:
            levels.append(children)
        if (
            version.parts.exclude(assembly_unit_id__in=tree.nodes).filter(assembly_unit_id__isnull=False).exists()
            or version.purchased_components.exclude(assembly_unit_id__in=tree.nodes)
            .filter(assembly_unit_id__isnull=False).exists()
        ):
            raise InvalidStructure('Позиция ссылается на узел за пределами своей версии.')
        contents = _branch_contents(version.pk, levels)
        _log_composition_deletions(version, actor)
        _log_event(version, actor, 'delete_draft', version, old={
            **_values(version, ('number', 'status', 'description', 'notes')),
            'revision': expected_revision,
            **_composition_counts(version),
        })
        _delete_assembly_levels(version, levels, contents=contents)
        version.delete()

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from equipment.access import EquipmentAccess
from equipment.models import AssemblyUnit, EquipmentVersion, Part, ProductionOperation, PurchasedComponent
from equipment.permissions import APPROVE, ARCHIVE, RETURN, SUBMIT
from warehouse.models import GoodsKind

from .assembly import _branch_contents
from .exceptions import ActiveVersionConflict, EquipmentServiceError, InvalidStructure
from .history import _log_event, _values
from .nomenclature import GOODS_RELATED, MATERIAL_RELATED, nomenclature_snapshot
from .structure import _AssemblyTree
from .validation import _lock_version, _operations_for_version, _part_composition_issues, _require_revision


_UNSPECIFIED = object()


@dataclass(frozen=True)
class ReadinessIssue:
    code: str
    message: str
    position_id: int | None = None
    position_kind: str | None = None


@dataclass(frozen=True)
class ApprovalReadiness:
    errors: tuple[ReadinessIssue, ...]
    warnings: tuple[ReadinessIssue, ...]

    @property
    def is_ready(self):
        return not self.errors


def _approval_readiness(version):
    errors, warnings = [], []
    equipment = version.equipment
    if equipment.responsible_designer_id is None:
        errors.append(ReadinessIssue('missing_designer', 'Назначьте ответственного конструктора.'))
    if not equipment.name.strip():
        errors.append(ReadinessIssue('missing_name', 'Укажите наименование оборудования.'))
    if equipment.category_id is None:
        errors.append(ReadinessIssue('missing_category', 'Выберите категорию оборудования.'))

    try:
        tree = _AssemblyTree(version.pk)
        _branch_contents(version.pk, [tree.order])
    except InvalidStructure as exc:
        errors.append(ReadinessIssue('invalid_structure', exc.messages[0]))
        tree = None
    nodes = tree.nodes.values() if tree is not None else version.assembly_units.all()
    parts = list(version.parts.all())
    components = list(version.purchased_components.select_related('goods_nomenclature__kind'))
    operations = list(_operations_for_version(version.pk).select_related('part', 'assembly_unit'))
    if not (nodes or parts or components):
        errors.append(ReadinessIssue('empty_composition', 'Добавьте технический состав.'))

    kinds = {AssemblyUnit: 'assembly', Part: 'part', PurchasedComponent: 'component'}
    for position in (*nodes, *parts, *components):
        kind = kinds[type(position)]
        if position.quantity <= 0 or (
            (not isinstance(position, PurchasedComponent) or position.unit == GoodsKind.Unit.PCS)
            and position.quantity != int(position.quantity)
        ):
            errors.append(ReadinessIssue('invalid_quantity', f'Некорректное количество. {position}', position.pk, kind))
        if not isinstance(position, AssemblyUnit) and tree is not None and position.assembly_unit_id not in tree.quantities:
            errors.append(ReadinessIssue('invalid_parent', f'Узел относится к другой версии. {position}', position.pk, kind))

    operated_parts = set()
    for operation in operations:
        targets = [target for target in (operation.part, operation.assembly_unit) if target is not None]
        if len(targets) != 1 or targets[0].version_id != version.pk:
            errors.append(ReadinessIssue('invalid_operation', 'Операция привязана некорректно.', operation.pk))
        elif operation.part_id is not None:
            operated_parts.add(operation.part_id)

    part_messages = {
        'missing_material': 'Укажите материал детали.', 'missing_consumption': 'Укажите норму расхода.',
        'missing_operations': 'У детали нет операций.',
    }
    for part in parts:
        for code in _part_composition_issues(part, has_operations=part.pk in operated_parts):
            code = 'missing_material' if code == 'unlinked_material' else code
            warnings.append(ReadinessIssue(code, f'{part_messages[code]} {part}', part.pk, 'part'))

    # Импорт допускает запись только после повторной проверки исходной структуры.
    # После ручных изменений проверяем сохранённый состав и исходные данные закупки.
    for component in components:
        if component.goods_nomenclature_id is None:
            if not component.source_label:
                errors.append(ReadinessIssue('invalid_purchase_source', 'У комплектующего нет исходного имени или артикула.', component.pk, 'component'))
            warnings.append(ReadinessIssue('unlinked_component', f'Комплектующее не привязано. {component}', component.pk, 'component'))
        elif component.unit != component.goods_nomenclature.unit:
            errors.append(ReadinessIssue('invalid_purchase_unit', f'Изменилась складская единица. {component}', component.pk, 'component'))
    return ApprovalReadiness(tuple(errors), tuple(warnings))


def _transition_version(version_id, expected_revision, actor, action):
    version = _lock_version(version_id)
    access = EquipmentAccess.for_user(actor)
    access.require(action)
    if version is None:
        raise EquipmentServiceError('Версия оборудования не найдена.')
    _require_revision(version, expected_revision)
    access.require_version(action, version)
    return version


@transaction.atomic
def approval_readiness(*, version_id, expected_revision, actor):
    version = _transition_version(version_id, expected_revision, actor, SUBMIT)
    return _approval_readiness(version)


def _require_ready(version):
    readiness = _approval_readiness(version)
    if not readiness.is_ready:
        raise EquipmentServiceError([issue.message for issue in readiness.errors])


def _write_transition(version, actor, action, status, *, comment='', **changes):
    fields = ('status', 'revision', *changes)
    old = _values(version, fields)
    version.status = status
    version.revision += 1
    for field, value in changes.items():
        setattr(version, field, value)
    version.save(update_fields=[*fields, 'updated_at'])
    _log_event(version, actor, action, version, old=old, new=_values(version, fields), comment=comment)
    return version


@transaction.atomic
def submit_for_approval(*, version_id, expected_revision, actor):
    version = _transition_version(version_id, expected_revision, actor, SUBMIT)
    _require_ready(version)
    return _write_transition(
        version, actor, 'submit', EquipmentVersion.Status.PENDING,
        submitted_by_id=actor.pk, submitted_at=timezone.now(),
    )


@transaction.atomic
def return_for_revision(*, version_id, expected_revision, actor, reason):
    version = _transition_version(version_id, expected_revision, actor, RETURN)
    if not isinstance(reason, str) or not reason.strip():
        raise EquipmentServiceError({'reason': 'Укажите причину возврата на доработку.'})
    return _write_transition(
        version, actor, 'return', EquipmentVersion.Status.DRAFT, comment=reason.strip(),
        return_reason=reason.strip(), returned_by_id=actor.pk, returned_at=timezone.now(),
    )


def _number_key(number):
    return tuple(int(component) for component in number.split('.'))


def _snapshot_composition(version):
    parts = list(version.parts.select_related(
        *MATERIAL_RELATED, *(f'goods_nomenclature__{field}' for field in GOODS_RELATED),
    ))
    for part in parts:
        material = part.metal_nomenclature or part.goods_nomenclature
        snapshot = nomenclature_snapshot(material) if material is not None else {}
        part.material_snapshot = {**snapshot, 'consumption_unit': part.consumption_unit}
    Part.objects.bulk_update(parts, ['material_snapshot'])

    components = list(version.purchased_components.select_related(
        *(f'goods_nomenclature__{field}' for field in GOODS_RELATED),
    ))
    for component in components:
        if component.goods_nomenclature_id is not None:
            if component.unit != component.goods_nomenclature.unit:
                raise EquipmentServiceError('Складская единица комплектующего изменилась. Повторите проверку состава.')
            component.nomenclature_snapshot = nomenclature_snapshot(component.goods_nomenclature)
        else:
            component.nomenclature_snapshot = {'name': str(component), 'unit': component.unit}
    PurchasedComponent.objects.bulk_update(components, ['nomenclature_snapshot'])

    operations = list(_operations_for_version(version.pk).select_related('area'))
    for operation in operations:
        operation.area_name_snapshot = operation.area.name
    ProductionOperation.objects.bulk_update(operations, ['area_name_snapshot'])


def _archive(version, actor, *, at, comment=''):
    return _write_transition(
        version, actor, 'archive', EquipmentVersion.Status.ARCHIVED, comment=comment,
        archived_by_id=actor.pk, archived_at=at,
    )


@transaction.atomic
def approve_version(*, version_id, expected_revision, actor, expected_active_id=_UNSPECIFIED):
    version = _transition_version(version_id, expected_revision, actor, APPROVE)
    published = version.equipment.versions.select_for_update().filter(
        status__in=(EquipmentVersion.Status.APPROVED, EquipmentVersion.Status.ARCHIVED),
    )
    previous = None
    for item in published:
        if _number_key(item.number) >= _number_key(version.number):
            raise EquipmentServiceError('Уже утверждалась более новая версия этого оборудования.')
        if item.status == EquipmentVersion.Status.APPROVED:
            previous = item
    active_id = previous.pk if previous is not None else None
    if expected_active_id is not _UNSPECIFIED and active_id != expected_active_id:
        raise ActiveVersionConflict()

    _require_ready(version)
    _snapshot_composition(version)
    now = timezone.now()
    if previous is not None:
        previous.equipment = version.equipment
        _archive(previous, actor, at=now, comment=f'Утверждена версия {version.number}.')
    from .notifications import version_approved

    version = _write_transition(
        version, actor, 'approve', EquipmentVersion.Status.APPROVED,
        approved_by_id=actor.pk, approved_at=now, equipment_name_snapshot=version.equipment.name,
        category_name_snapshot=version.equipment.category.name,
    )
    version_approved(version)
    return version


@transaction.atomic
def archive_version(*, version_id, expected_revision, actor):
    version = _transition_version(version_id, expected_revision, actor, ARCHIVE)
    return _archive(version, actor, at=timezone.now())

from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from equipment.access import EquipmentAccess
from equipment.models import AssemblyUnit, EquipmentVersion, Part, ProductionOperation, PurchasedComponent
from equipment.permissions import APPROVE, ARCHIVE, RETURN, SUBMIT
from warehouse.models import GoodsKind

from .assembly import _branch_contents
from .exceptions import EquipmentServiceError, InvalidStructure
from .history import _log_event, _values
from .structure import _AssemblyTree
from .validation import _lock_version, _operations_for_version, _require_revision


@dataclass(frozen=True)
class ReadinessIssue:
    code: str
    message: str
    position_id: int | None = None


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

    for position in (*nodes, *parts, *components):
        if position.quantity <= 0 or (
            (not isinstance(position, PurchasedComponent) or position.unit == GoodsKind.Unit.PCS)
            and position.quantity != int(position.quantity)
        ):
            errors.append(ReadinessIssue('invalid_quantity', f'Некорректное количество. {position}', position.pk))
        if not isinstance(position, AssemblyUnit) and tree is not None and position.assembly_unit_id not in tree.quantities:
            errors.append(ReadinessIssue('invalid_parent', f'Узел относится к другой версии. {position}', position.pk))

    operated_parts = set()
    for operation in operations:
        targets = [target for target in (operation.part, operation.assembly_unit) if target is not None]
        if len(targets) != 1 or targets[0].version_id != version.pk:
            errors.append(ReadinessIssue('invalid_operation', 'Операция привязана некорректно.', operation.pk))
        elif operation.part_id is not None:
            operated_parts.add(operation.part_id)

    for part in parts:
        if part.metal_nomenclature_id is None and part.goods_nomenclature_id is None:
            warnings.append(ReadinessIssue('missing_material', f'Укажите материал детали. {part}', part.pk))
        if part.material_consumption is None:
            warnings.append(ReadinessIssue('missing_consumption', f'Укажите норму расхода. {part}', part.pk))
        if part.pk not in operated_parts:
            warnings.append(ReadinessIssue('missing_operations', f'У детали нет операций. {part}', part.pk))

    # Импорт допускает запись только после повторной проверки исходной структуры.
    # После ручных изменений проверяем сохранённый состав и исходное имя закупки.
    for component in components:
        if component.goods_nomenclature_id is None:
            if not (isinstance(component.excel_source, dict) and str(component.excel_source.get('name') or '').strip()):
                errors.append(ReadinessIssue('invalid_purchase_source', 'У комплектующего нет исходного имени.', component.pk))
            warnings.append(ReadinessIssue('unlinked_component', f'Комплектующее не привязано. {component}', component.pk))
        elif component.unit != component.goods_nomenclature.unit:
            errors.append(ReadinessIssue('invalid_purchase_unit', f'Изменилась складская единица. {component}', component.pk))
    return ApprovalReadiness(tuple(errors), tuple(warnings))


def _transition_version(version_id, expected_revision, actor, action):
    version = _lock_version(version_id)
    access = EquipmentAccess.for_user(actor)
    access.require(action)
    if version is None:
        raise EquipmentServiceError('Версия оборудования не найдена.')
    access.require_version(action, version)
    _require_revision(version, expected_revision)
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


def _goods_snapshot(goods):
    spec = goods.spec
    return {
        'name': goods.name_display, 'unit': goods.unit, 'kind': goods.kind.name,
        'size': spec.name if spec is not None else '',
        'type': spec.type.name if spec is not None and spec.type_id else '',
        'mark': spec.mark.name if spec is not None and spec.mark_id else '',
    }


def _snapshot_composition(version):
    parts = list(version.parts.select_related(
        'metal_nomenclature__kind', 'metal_nomenclature__mark', 'metal_nomenclature__type',
        'goods_nomenclature__kind', 'goods_nomenclature__spec__kind', 'goods_nomenclature__spec__mark',
        'goods_nomenclature__spec__type',
    ))
    for part in parts:
        material = part.metal_nomenclature
        if material is not None:
            snapshot = {
                'name': material.name_display, 'kind': material.kind.name, 'mark': material.mark.name,
                'unit': material.arrival_unit, 'type': material.type.name, 'size': material.size_display,
                'geometry': {
                    field: str(value) for field in ('thickness_mm', 'width_mm', 'height_mm', 'diameter_mm')
                    if (value := getattr(material, field)) is not None
                },
            }
        elif part.goods_nomenclature_id is not None:
            snapshot = _goods_snapshot(part.goods_nomenclature)
        else:
            snapshot = {}
        part.material_snapshot = {**snapshot, 'consumption_unit': part.consumption_unit}
    Part.objects.bulk_update(parts, ['material_snapshot'])

    components = list(version.purchased_components.select_related(
        'goods_nomenclature__kind', 'goods_nomenclature__spec__kind', 'goods_nomenclature__spec__mark',
        'goods_nomenclature__spec__type',
    ))
    for component in components:
        if component.goods_nomenclature_id is not None:
            if component.unit != component.goods_nomenclature.unit:
                raise EquipmentServiceError('Складская единица комплектующего изменилась. Повторите проверку состава.')
            component.nomenclature_snapshot = _goods_snapshot(component.goods_nomenclature)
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
def approve_version(*, version_id, expected_revision, actor):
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

    _require_ready(version)
    _snapshot_composition(version)
    now = timezone.now()
    if previous is not None:
        previous.equipment = version.equipment
        _archive(previous, actor, at=now, comment=f'Утверждена версия {version.number}.')
    return _write_transition(
        version, actor, 'approve', EquipmentVersion.Status.APPROVED,
        approved_by_id=actor.pk, approved_at=now, equipment_name_snapshot=version.equipment.name,
        category_name_snapshot=version.equipment.category.name,
    )


@transaction.atomic
def archive_version(*, version_id, expected_revision, actor):
    version = _transition_version(version_id, expected_revision, actor, ARCHIVE)
    return _archive(version, actor, at=timezone.now())

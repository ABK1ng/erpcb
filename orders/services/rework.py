"""Отдельные задания без изменения нормативного выпуска."""
from django.db import transaction

from orders.models import Inspection, InspectionResult, OrderPosition, ReworkDetail, WorkTask

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .team import _assign, _members


def rework_tasks(*, actor, order_id):
    return OrderAccess.for_user(actor).filter_tasks(order_id).filter(
        is_rework=True, rework__isnull=False,
    ).select_related('rework').order_by('pk')


def has_open_rework(*, actor, order_id, assembly_id=None, part_id=None):
    access = OrderAccess.for_user(actor)
    access.require('readiness', order_id)
    tasks = WorkTask.objects.filter(order_id=order_id, is_rework=True).exclude(status=WorkTask.Status.COMPLETED)
    if assembly_id is not None:
        access.require_related(order_id, OrderPosition, assembly_id)
        tasks = tasks.filter(assembly_id=assembly_id)
    if part_id is not None:
        access.require_related(order_id, OrderPosition, part_id)
        tasks = tasks.filter(rework__part_id=part_id)
    return tasks.exists()


def _target(order, access, assembly_id, part_id, original_id):
    original = part = None
    if original_id is not None:
        access.require_related(order.pk, WorkTask, original_id)
        original = order.tasks.get(pk=original_id)
        if original.is_rework or (assembly_id is not None and assembly_id != original.assembly_id):
            raise OrderServiceError('Укажите исходное основное задание соответствующего узла.')
        assembly_id = original.assembly_id
    if part_id is not None:
        access.require_related(order.pk, OrderPosition, part_id)
        part = order.positions.get(pk=part_id)
        if part.kind != OrderPosition.Kind.PART or (assembly_id is not None and assembly_id != part.parent_id):
            raise OrderServiceError('Укажите деталь соответствующего узла.')
        if original and not original.items.filter(operation__position=part).exists():
            raise OrderServiceError('Деталь отсутствует в исходном задании.')
        assembly_id = part.parent_id
    if assembly_id is not None:
        access.require_related(order.pk, OrderPosition, assembly_id)
        if not order.positions.filter(pk=assembly_id, kind=OrderPosition.Kind.ASSEMBLY).exists():
            raise OrderServiceError('Укажите сборочный узел.')
    return assembly_id, part, original


@concurrency_errors
@transaction.atomic
def create_rework(*, actor, order_id, expected_revision, area_id, member_ids, description, reason,
                  explanation='', assembly_id=None, part_id=None, original_id=None, remark_id=None,
                  planned_minutes=None):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('rework', order)
    if not isinstance(description, str) or not description.strip() or reason not in ReworkDetail.Reason.values:
        raise OrderServiceError('Укажите описание и причину из списка.')
    if not isinstance(explanation, str) or (reason == ReworkDetail.Reason.OTHER and not explanation.strip()):
        raise OrderServiceError('Поясните причину «Другое».')
    if planned_minutes is not None and (type(planned_minutes) is not int or not 0 < planned_minutes <= 2147483647):
        raise OrderServiceError('Укажите положительное целое количество человеко-минут.')
    if type(area_id) is not int or area_id <= 0:
        raise OrderServiceError('Укажите производственный участок.')
    if remark_id is not None:
        access.require_related(order_id, InspectionResult, remark_id)
        if not InspectionResult.objects.filter(
            pk=remark_id, verdict=InspectionResult.Verdict.FAILED, inspection__status=Inspection.Status.RETURNED,
            resolution__isnull=True,
        ).exists():
            raise OrderServiceError('Выберите открытое замечание завершённой проверки ОТК.')
    elif reason == ReworkDetail.Reason.INSPECTION:
        raise OrderServiceError('Укажите замечание ОТК.')
    members = _members(order_id, member_ids, access)
    assembly_id, part, original = _target(order, access, assembly_id, part_id, original_id)
    task = order.tasks.create(assembly_id=assembly_id, area_id=area_id, is_rework=True)
    detail = ReworkDetail.objects.create(
        task=task, part=part, original=original, description=description.strip(), reason=reason,
        explanation=explanation.strip(), planned_minutes=planned_minutes, remark_id=remark_id,
    )
    task.items.create(description=detail.description, planned_quantity=1)
    event(order, actor, 'rework_created', {}, {'task': task.pk, 'detail': detail.pk})
    _assign(order, actor, [task], members)
    return order

"""Выпуск по позиции и неизменяемая история поправок."""
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, OuterRef, Q, Sum
from django.utils import timezone
from django.db.models.functions import Coalesce

from orders.models import (
    ExternalProcessing, OrderOperation, ProductionOrder, ResultCorrection,
    TaskItem, WorkResult, WorkTask,
)

from .access import OrderAccess, executable_items, internal_remaining
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderConflict, OrderServiceError
from .notifications import track_work
from .readiness import _load_readiness
from .schedule import check_expiry
from .execution import _assignment, close_intervals


def _item(order, task_id, item_id):
    item = executable_items().select_for_update(of=('self',)).filter(
        pk=item_id, task_id=task_id, task__order=order,
    ).select_related('task', 'operation__position').first()
    if not item:
        raise PermissionDenied('Позиция недоступна.')
    item.check_links()
    return item


def _effective(item):
    latest = ResultCorrection.objects.filter(result_id=OuterRef('pk')).order_by('-pk').values('quantity')[:1]
    return item.results.annotate(current=Coalesce(latest, F('quantity')))


def allowed_total(item, *, readiness=None):
    permission = item.task.permission
    if permission == WorkTask.Permission.ALLOWED:
        return item.planned_quantity
    if permission == WorkTask.Permission.WHEN_READY and item.operation_id:
        state = readiness if readiness is not None else _load_readiness(item.task.order_id)
        return state.operations[item.operation_id].preauthorized_total or 0
    return 0


def _apply(order, actor, item, delta, allowed_total):
    total = item.completed_quantity + delta
    if delta > 0 and total > allowed_total:
        raise OrderServiceError('Превышено разрешённое количество.')
    if not 0 <= total <= item.planned_quantity:
        raise OrderServiceError('Количество выходит за пределы плана.')
    if _effective(item).aggregate(total=Sum('current'))['total'] != total:
        raise OrderConflict('Счётчик не совпадает с историей сдач.')
    with track_work(order, readiness_changes=True):
        item.completed_quantity = total
        item.save(update_fields=['completed_quantity'])
        update_task_status(order, actor, item.task)


def update_task_status(order, actor, task):
    incomplete = task.items.filter(completed_quantity__lt=F('planned_quantity')).exists()
    status = WorkTask.Status.STARTED if incomplete else WorkTask.Status.COMPLETED
    if not internal_remaining().filter(task=task).exists():
        now = close_intervals([task])
        task.assignments.filter(finished_at=None, intervals__isnull=False).update(finished_at=now)
    if task.status == status:
        return
    before = {'task': task.pk, 'status': task.status}
    task.status = status
    task.save(update_fields=['status'])
    event(order, actor, 'task_status', before, {'task': task.pk, 'status': status})


@check_expiry
@concurrency_errors
@transaction.atomic
def record_result(*, actor, order_id, expected_revision, task_id, item_id, quantity, joint_id=None):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    tasks = access._work_candidates(order_id).exclude(permission=WorkTask.Permission.BLOCKED)
    assignment = _assignment(access, order, task_id, tasks=tasks)
    active = assignment.intervals.filter(Q(limit=None) | Q(limit__gt=timezone.now()), user=actor, end=None)
    if order.status != ProductionOrder.Status.PRODUCTION or assignment.finished_at or not active.exists():
        raise PermissionDenied('Сдача возможна только во время работы.')
    access.require_related(order_id, TaskItem, item_id)
    item = _item(order, task_id, item_id)
    limit = allowed_total(item)
    if limit <= item.completed_quantity:
        raise PermissionDenied('Позиция пока недоступна для сдачи.')
    if type(quantity) is not int or not 0 < quantity <= item.planned_quantity - item.completed_quantity:
        raise OrderServiceError('Укажите целое положительное количество в пределах остатка.')
    if joint_id is not None:
        try:
            joint_id = UUID(str(joint_id))
        except ValueError as exc:
            raise OrderServiceError('Укажите UUID совместной сдачи.') from exc
        if item.results.filter(joint_id=joint_id).exists():
            raise OrderConflict('Совместная сдача уже учтена.')
    result = WorkResult.objects.create(item=item, reported_by=assignment, quantity=quantity, joint_id=joint_id)
    _apply(order, actor, item, quantity, limit)
    event(order, actor, 'result_recorded', {}, {'item': item.pk, 'result': result.pk, 'quantity': quantity})
    return order


def _check_dependencies(item, manager):
    # Без технологического маршрута учитываем возможный конфликт внутри позиции
    # и структурную зависимость сборок от дочерних позиций.
    position = item.operation.position
    branch = []
    while position:
        branch.append(position.pk)
        position = position.parent
    others = OrderOperation.objects.filter(position_id__in=branch).exclude(pk=item.operation_id)
    if others.filter(external_processing__status__in=[
        ExternalProcessing.Status.SENT, ExternalProcessing.Status.RETURNED,
    ]).exists():
        raise OrderServiceError('Есть связанная сторонняя обработка. Обратитесь к руководителю.')
    if not manager and others.filter(taskitem__completed_quantity__gt=0).exists():
        raise OrderServiceError('Возможен конфликт с выполненными операциями. Обратитесь к руководителю.')


@concurrency_errors
@transaction.atomic
def correct_result(*, actor, order_id, expected_revision, result_id, quantity, reason, own_only=False):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    manager = not own_only and access.allows('correct_results', order_id)
    results = WorkResult.objects.filter(item__task__order=order)
    if not manager:
        if order.status != ProductionOrder.Status.PRODUCTION or order.inspections.exists():
            raise PermissionDenied('Состояние заказа не допускает самостоятельное исправление. Обратитесь к руководителю.')
        results = access.own_results(order_id)
    access.require_related(order_id, WorkResult, result_id)
    result = results.select_related('item').filter(pk=result_id).first()
    if not result:
        raise PermissionDenied('Исправление чужой сдачи запрещено.')
    item = _item(order, result.item.task_id, result.item_id)
    previous = _effective(item).get(pk=result.pk).current
    if type(quantity) is not int or not 0 <= quantity <= item.planned_quantity or previous == quantity:
        raise OrderServiceError('Укажите новое целое количество от нуля до плана.')
    if not isinstance(reason, str) or not reason.strip():
        raise OrderServiceError('Укажите причину исправления.')
    if quantity < previous and item.operation_id:
        _check_dependencies(item, manager)
    correction = ResultCorrection.objects.create(
        result=result, author=actor, previous_quantity=previous, quantity=quantity, reason=reason.strip(),
    )
    delta = quantity - previous
    _apply(order, actor, item, delta, allowed_total(item) if delta > 0 else 0)
    event(order, actor, 'result_corrected', {'result': result.pk, 'quantity': previous},
          {'result': result.pk, 'correction': correction.pk, 'quantity': quantity})
    return order

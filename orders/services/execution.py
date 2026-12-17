"""Команды исполнителей и разрешения производственных заданий."""
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone

from orders.models import ProductionOrder, TaskAssignment, WorkInterval, WorkTask

from .access import OrderAccess, internal_remaining
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .schedule import close_interval, schedule, check_expiry
from .lifecycle import _start_production
from .notifications import track_work
from .team import _current, _ids


def close_intervals(tasks):
    intervals = WorkInterval.objects.select_for_update().filter(
        assignment__task__in=tasks, end=None,
    ).order_by('pk')
    opened = list(intervals)
    now = timezone.now()
    for interval in opened:
        close_interval(interval, now)
    return now


@concurrency_errors
@transaction.atomic
def authorize_tasks(*, actor, order_id, expected_revision, task_ids, permission):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('authorize_tasks', order)
    if (order.status not in (ProductionOrder.Status.RELEASED, ProductionOrder.Status.PRODUCTION)
            or not order.released_at or not order.released_by_id):
        raise OrderServiceError('Сначала разрешите производство заказа.')
    if permission not in WorkTask.Permission.values:
        raise OrderServiceError('Неизвестный режим разрешения.')
    ids = _ids(task_ids)
    access.require_related(order_id, WorkTask, *ids)
    tasks = order.tasks.filter(pk__in=ids).filter(pk__in=internal_remaining().values('task_id')).exclude(
        status=WorkTask.Status.COMPLETED,
    ).exclude(area__code='outsourcing')
    before = list(tasks.order_by('pk').values('pk', 'permission'))
    if len(before) != len(ids):
        raise OrderServiceError('Выберите незавершённые внутренние задания.')
    if permission != WorkTask.Permission.ALLOWED:
        close_intervals(tasks)
    with track_work(order):
        tasks.update(permission=permission)
    event(order, actor, 'tasks_authorized', {'tasks': before}, {'tasks': sorted(ids), 'permission': permission})
    return order


def _assignment(access, order, task_id, *, tasks, claim=False):
    if type(task_id) is not int or not tasks.filter(pk=task_id).exists():
        raise PermissionDenied('Задание недоступно.')
    member = _current(order.pk).get(user_id=access.user_id)
    assignment = member.assignments.select_related('task').filter(task_id=task_id).first()
    if assignment is None:
        if not claim:
            raise PermissionDenied('Задание не назначено.')
        assignment = TaskAssignment.objects.create(member=member, task_id=task_id)
        event(order, member.user, 'tasks_assigned', {}, {'tasks': [task_id], 'members': [member.pk]})
    return assignment


def _switch(order, actor, assignment):
    # Блокировка сотрудника сериализует старты даже для разных заказов.
    get_user_model().objects.select_for_update().get(pk=actor.pk)
    active = WorkInterval.objects.filter(user=actor, end=None)
    previous_id = active.values_list('assignment__task__order_id', flat=True).first()
    previous = order
    if previous_id and previous_id != order.pk:
        previous = ProductionOrder.objects.select_for_update().get(pk=previous_id)
    interval = active.select_for_update().first()
    now = timezone.now()
    if interval:
        if interval.assignment_id == assignment.pk:
            raise OrderServiceError('Работа уже начата.')
        if previous.pk != order.pk:
            models.QuerySet.update(ProductionOrder.objects.filter(pk=previous.pk), revision=models.F('revision') + 1)
        close_interval(interval, now)
        event(previous, actor, 'work_paused', {'interval': interval.pk}, {'automatic': True})
    return WorkInterval.objects.create(user=actor, assignment=assignment, start=now, **schedule(assignment, now))


@check_expiry
@concurrency_errors
@transaction.atomic
def _begin(*, actor, order_id, expected_revision, task_id, resume):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    tasks = access.filter_available_tasks(order_id, task_id=task_id) if type(task_id) is int else order.tasks.none()
    assignment = _assignment(access, order, task_id, tasks=tasks, claim=not resume)
    paused = assignment.finished_at is None and assignment.intervals.exists()
    if paused != resume:
        raise OrderServiceError('Проверьте состояние работы перед началом или продолжением.')
    interval = _switch(order, actor, assignment)
    _start_production(order, interval.start, actor)
    if assignment.finished_at or not assignment.enabled:
        assignment.finished_at = None
        assignment.enabled = True
        assignment.save(update_fields=['finished_at', 'enabled'])
    task = assignment.task
    if task.status == WorkTask.Status.PENDING:
        task.status = WorkTask.Status.STARTED
        task.save(update_fields=['status'])
    event(order, actor, 'work_resumed' if resume else 'work_started', {},
          {'task': task_id, 'assignment': assignment.pk, 'interval': interval.pk})
    return order


def start_task(*, actor, order_id, expected_revision, task_id):
    return _begin(actor=actor, order_id=order_id, expected_revision=expected_revision, task_id=task_id, resume=False)


def resume_task(*, actor, order_id, expected_revision, task_id):
    return _begin(actor=actor, order_id=order_id, expected_revision=expected_revision, task_id=task_id, resume=True)


@check_expiry
@concurrency_errors
@transaction.atomic
def _stop(*, actor, order_id, expected_revision, task_id, finish):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    tasks = access._work_candidates(order_id).exclude(permission=WorkTask.Permission.BLOCKED)
    assignment = _assignment(access, order, task_id, tasks=tasks)
    interval = assignment.intervals.select_for_update().filter(user=actor, end=None).first()
    if assignment.finished_at or not (interval or (finish and assignment.intervals.exists())):
        raise OrderServiceError('Нет начатой работы.')
    now = timezone.now()
    if interval:
        close_interval(interval, now)
    if finish:
        assignment.finished_at = now
        assignment.save(update_fields=['finished_at'])
    event(order, actor, 'work_finished' if finish else 'work_paused',
          {'interval': interval.pk if interval else None}, {'task': task_id, 'assignment': assignment.pk})
    return order


def pause_task(*, actor, order_id, expected_revision, task_id):
    return _stop(actor=actor, order_id=order_id, expected_revision=expected_revision, task_id=task_id, finish=False)


def finish_work(*, actor, order_id, expected_revision, task_id):
    return _stop(actor=actor, order_id=order_id, expected_revision=expected_revision, task_id=task_id, finish=True)

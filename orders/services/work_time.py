"""Расчёт человеко-времени без соединений с позициями и сдачами."""
from collections import defaultdict
from datetime import time, timedelta

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from orders.models import OrderPosition, TaskAssignment, TimeCorrection, TimeKind, WorkInterval, WorkTask

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .lifecycle import _start_production
from .schedule import START, at, local, lock_employee, schedule


def _log_time(interval, actor, start, end, reason, approximate, *, initial=False):
    if not isinstance(reason, str) or not reason.strip() or type(approximate) is not bool:
        raise OrderServiceError('Проверьте причину и признак приблизительной оценки.')
    return TimeCorrection.objects.create(
        interval=interval, author=actor, reason=reason.strip(), created_at=timezone.now(),
        previous_start=interval.start, previous_end=None if initial else interval.end, previous_kind=interval.kind,
        previous_manual=False if initial else interval.manual,
        previous_approximate=False if initial else interval.approximate,
        start=start, end=end, kind=interval.kind, approximate=approximate,
    )


@concurrency_errors
@transaction.atomic
def record_rework_time(*, actor, order_id, expected_revision, assignment_id, start, end, reason, approximate=False):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('correct_time', order)
    access.require_locked('rework', order)
    access.require_related(order_id, TaskAssignment, assignment_id)
    assignment = TaskAssignment.objects.select_related('task', 'member').filter(
        pk=assignment_id, task__is_rework=True, task__rework__isnull=False,
        task__permission=WorkTask.Permission.ALLOWED, member__order=order,
    ).first()
    if not assignment or not order.released_at or type(approximate) is not bool:
        raise OrderServiceError('Проверьте назначение, допуск и признак приблизительной оценки.')
    start, end = local(start), local(end)
    member = assignment.member
    lock_employee(member.user_id)
    bounds = schedule(assignment, start)
    if not max(order.released_at, member.joined_at) <= start < end <= min(
        bounds['limit'], timezone.now(), member.left_at or bounds['limit'],
    ):
        raise OrderServiceError('Укажите прошедший интервал в пределах смены и участия в заказе.')
    interval = WorkInterval.objects.create(
        user_id=member.user_id, assignment=assignment, start=start, end=end,
        manual=True, approximate=approximate, **bounds,
    )
    correction = _log_time(interval, actor, start, end, reason, approximate, initial=True)
    _start_production(order, start, actor)
    if assignment.task.status == WorkTask.Status.PENDING:
        assignment.task.status = WorkTask.Status.STARTED
        assignment.task.save(update_fields=['status'])
    event(order, actor, 'rework_time_recorded', {}, {
        'task': assignment.task_id, 'interval': interval.pk, 'correction': correction.pk,
    })
    return order


@concurrency_errors
@transaction.atomic
def correct_time(*, actor, order_id, expected_revision, interval_id, start, end, reason, approximate=False):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('correct_time', order)
    access.require_related(order_id, WorkInterval, interval_id)
    intervals = WorkInterval.objects.filter(pk=interval_id)
    lock_employee(intervals.get().user_id)
    interval = intervals.select_for_update().get()
    if not interval.end:
        raise OrderServiceError('Сначала остановите учёт.')
    start, end = local(start), local(end)
    day = local(interval.start).date()
    lower = interval.shift.start if interval.shift_id else at(day, START)
    upper = interval.shift.end if interval.shift_id else interval.limit
    if upper is None:
        # Закрытые записи до 5.3 не имели графика.
        lower, upper = at(day, time.min), at(day, time.max)
    latest = min(upper, timezone.now())
    member = interval.assignment.member
    lower = max(lower, member.joined_at, order.released_at or lower)
    latest = min(latest, member.left_at or latest)
    if not lower <= start < end <= latest:
        raise OrderServiceError('Укажите прошедший интервал в пределах исходной смены.')
    correction = _log_time(interval, actor, start, end, reason, approximate)
    interval.start, interval.end, interval.limit = start, end, upper
    interval.manual, interval.approximate = True, approximate
    interval.save(update_fields=['start', 'end', 'limit', 'manual', 'approximate'])
    event(order, actor, 'time_corrected', {'interval': interval.pk}, {'correction': correction.pk})
    return order


def _duration(interval, begin, finish):
    left = max(interval.start, begin) if begin else interval.start
    right = min(finish, interval.end or finish, interval.limit or finish)
    if right <= left:
        return timedelta()
    midnight = at(local(interval.start).date(), time.min)
    duration = right - left
    for a, b in interval.breaks:
        overlap = min(right, midnight + timedelta(minutes=b)) - max(left, midnight + timedelta(minutes=a))
        duration -= max(timedelta(), overlap)
    return duration


def measured_intervals(intervals, begin, finish):
    """Первичные интервалы и начисленное за период время без размножающих соединений."""
    if finish <= begin:
        return
    for interval in intervals.exclude(end__lte=begin).filter(start__lt=finish).iterator():
        elapsed = _duration(interval, begin, finish)
        if elapsed:
            yield interval, elapsed


def _active_own_interval(intervals, now):
    return intervals.filter(end=None, start__lte=now).filter(Q(limit=None) | Q(limit__gt=now)).annotate(
        task_id=F('assignment__task_id'), order_revision=F('assignment__task__order__revision'),
    ).first()


def current_work_interval(access, now):
    intervals = WorkInterval.objects.filter(user_id=access.user_id, assignment__in=access.own_assignments())
    return _active_own_interval(intervals, now)


def own_workday_time(access, now):
    intervals = WorkInterval.objects.filter(user_id=access.user_id, assignment__in=access.own_assignments())
    active = _active_own_interval(intervals, now)
    begin = at(local(now).date(), time.min)
    today = dict.fromkeys(TimeKind.values, timedelta())
    task_time = timedelta()
    scope = Q(end=None) | Q(end__gt=begin)
    if active:
        scope |= Q(assignment_id=active.assignment_id)
    for interval in intervals.filter(scope, start__lt=now).iterator():
        today[interval.kind] += _duration(interval, begin, now)
        if active and interval.assignment_id == active.assignment_id:
            task_time += _duration(interval, None, now)
    return active, task_time, today


def _subtree(order_id, root):
    children = {}
    for pk, parent in OrderPosition.objects.filter(
        order_id=order_id, kind=OrderPosition.Kind.ASSEMBLY,
    ).values_list('pk', 'parent_id'):
        children.setdefault(parent, []).append(pk)
    nodes = [root]
    for node in nodes:
        nodes.extend(children.get(node, ()))
    return nodes


def grouped_order_time(*, actor, order_id, task_ids=None, by_employee=False):
    access = OrderAccess.for_user(actor)
    if not access.can_view(order_id, 'personal_time'):
        access.require('own_time', order_id)
    intervals = access.filter_intervals(order_id)
    if task_ids is not None:
        intervals = intervals.filter(assignment__task_id__in=task_ids)
    now = timezone.now()
    totals = defaultdict(lambda: dict.fromkeys(TimeKind.values, timedelta()))
    for interval in intervals.filter(start__lt=now).select_related('assignment').iterator():
        key = (interval.assignment.task_id, interval.user_id) if by_employee else interval.assignment.task_id
        totals[key][interval.kind] += _duration(interval, None, now)
    return totals


def time_totals(*, actor, order_id=None, user_id=None, task_id=None, area_id=None, is_rework=None,
                assembly_id=None, include_children=False, begin=None, end=None):
    """Суммы timedelta по видам времени за полуоткрытый период."""
    access = OrderAccess.for_user(actor)
    if order_id is None:
        access.require('personal_time')
        intervals = WorkInterval.objects.filter(
            assignment__task__order_id__in=access.filter_orders(category='personal_time').values('pk'),
        )
    else:
        if not access.can_view(order_id, 'personal_time'):
            access.require('own_time', order_id)
            if user_id is not None and user_id != access.user_id:
                raise PermissionDenied('Недоступны чужие трудозатраты.')
        intervals = access.filter_intervals(order_id)
    if is_rework is not None:
        intervals = intervals.filter(assignment__task__is_rework=is_rework)
    if user_id is not None:
        intervals = intervals.filter(user_id=user_id)
    if task_id is not None:
        intervals = intervals.filter(assignment__task_id=task_id)
    if area_id is not None:
        intervals = intervals.filter(assignment__task__area_id=area_id)
    if assembly_id is not None:
        if order_id is None:
            raise OrderServiceError('Для узла укажите заказ.')
        nodes = _subtree(order_id, assembly_id) if include_children else [assembly_id]
        intervals = intervals.filter(assignment__task__assembly_id__in=nodes)
    now = timezone.now()
    finish = local(end) if end is not None else now
    if begin is not None:
        begin = local(begin)
        if begin >= finish:
            raise OrderServiceError('Проверьте границы периода.')
        intervals = intervals.exclude(end__lte=begin)
    finish = min(now, finish)
    totals = dict.fromkeys(TimeKind.values, timedelta())
    for interval in intervals.filter(start__lt=finish).iterator():
        totals[interval.kind] += _duration(interval, begin, finish)
    return totals

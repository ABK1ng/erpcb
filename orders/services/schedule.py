"""Производственные сутки и границы личных таймеров."""
from datetime import date, datetime, time, timedelta
from functools import wraps

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from orders.models import CalendarException, ExtraShift, ShiftAssignment, TimeKind, WorkInterval

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderConflict, OrderServiceError
from .team import _ids

BREAKS = [[500, 510], [620, 630], [720, 760], [860, 870]]
START = time(7)
END = time(16)


def local(value):
    if not isinstance(value, datetime) or timezone.is_naive(value):
        raise OrderServiceError('Требуется дата и время с часовым поясом.')
    return timezone.localtime(value, timezone.get_default_timezone())


def at(day, clock):
    if not isinstance(clock, time) or clock.tzinfo is not None:
        raise OrderServiceError('Укажите местное время.')
    return datetime.combine(day, clock, timezone.get_default_timezone())


def regular_end_from_exception(day, exception):
    if exception:
        return at(day, exception.shift_end or END) if exception.working else None
    return at(day, END) if day.weekday() < 5 else None


def regular_end(day):
    return regular_end_from_exception(day, CalendarException.objects.filter(date=day).first())


@concurrency_errors
@transaction.atomic
def set_calendar_day(*, actor, day, working, shift_end=None, reason=''):
    OrderAccess.for_user(actor).require('manage_calendar')
    if type(day) is not date or type(working) is not bool or day < local(timezone.now()).date():
        raise OrderServiceError('Проверьте дату и вид дня.')
    if shift_end is not None and (not working or not at(day, START) < at(day, shift_end) <= at(day, END)):
        raise OrderServiceError('Проверьте окончание сокращённой смены.')
    begin = at(day, time.min)
    finish = begin + timedelta(days=1)
    active_intervals = WorkInterval.objects.filter(start__lt=finish).filter(
        Q(end__gt=begin) | Q(end=None) & (Q(limit=None) | Q(limit__gt=begin)),
    )
    if ExtraShift.objects.filter(start__lt=finish, end__gt=begin).exists() or active_intervals.exists():
        raise OrderServiceError('На дату уже назначены смены или начат учёт.')
    return CalendarException.objects.update_or_create(
        date=day, defaults=dict(working=working, shift_end=shift_end, reason=reason),
    )[0]


def lock_employee(user_id):
    get_user_model().objects.select_for_update().get(pk=user_id)


def workday(user_id, now):
    day = local(now).date()
    end = regular_end(day)
    midnight = at(day, time.min)
    shifts = list(ExtraShift.objects.filter(
        user_id=user_id, kind=TimeKind.OVERTIME if end else TimeKind.WEEKEND,
        start__gte=midnight, start__lt=at(day + timedelta(days=1), time.min),
    ).order_by('start'))
    return end, shifts


def shift_bounds(now, end, shifts):
    if end and at(local(now).date(), START) <= now < end:
        return dict(kind=TimeKind.REGULAR, limit=end, breaks=BREAKS)
    for shift in shifts:
        if shift.start <= now < shift.end:
            return dict(kind=shift.kind, shift=shift, limit=shift.end, breaks=shift.breaks)
    return None


def break_end(now, breaks):
    midnight = at(local(now).date(), time.min)
    for left, right in breaks:
        if midnight + timedelta(minutes=left) <= now < midnight + timedelta(minutes=right):
            return midnight + timedelta(minutes=right)
    return None


def schedule(assignment, now):
    bounds = shift_bounds(now, *workday(assignment.member.user_id, now))
    if not bounds or (bounds['kind'] == TimeKind.WEEKEND and not bounds['shift'].assignments.filter(
        pk=assignment.pk,
    ).exists()):
        raise PermissionDenied('Нет действующей смены для этого задания.')
    return bounds


def close_interval(interval, now):
    end = min(now, interval.limit or now)
    if end <= interval.start:
        raise OrderConflict('Проверьте время открытого интервала.')
    interval.end = end
    interval.save(update_fields=['end'])


@concurrency_errors
@transaction.atomic
def pause_expired(*, user_id=None):
    now = timezone.now()
    due = WorkInterval.objects.filter(end=None, limit__lte=now)
    if user_id is not None:
        due = due.filter(user_id=user_id)
    count = 0
    # Пустая проверка истечения не должна брать блокировки таблиц заказов и заданий.
    for interval in due.select_for_update().order_by('pk'):
        close_interval(interval, now)
        event(interval.assignment.task.order, interval.user, 'work_paused',
              {'interval': interval.pk}, {'automatic': True, 'end': interval.end.isoformat()})
        count += 1
    return count


def check_expiry(command):
    # Фиксируем истечение даже при отказе в последующей операции.
    @wraps(command)
    def checked(*, actor, **kwargs):
        if getattr(actor, 'is_authenticated', False) and actor.pk:
            pause_expired(user_id=actor.pk)
        return command(actor=actor, **kwargs)
    return checked


def _check_free(user_id, start, end):
    if ExtraShift.objects.filter(user_id=user_id, start__lt=end, end__gt=start).exists():
        raise OrderServiceError('Дополнительные смены пересекаются.')


def _breaks(day, start, end, breaks):
    if breaks is None:
        return BREAKS
    result = []
    previous = start
    if not isinstance(breaks, (tuple, list)):
        raise OrderServiceError('Укажите список перерывов.')
    for pair in breaks:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise OrderServiceError('Укажите начало и конец каждого перерыва.')
        left, right = pair
        if not previous <= at(day, left) < at(day, right) <= end or any(
            t.second or t.microsecond for t in (left, right)
        ):
            raise OrderServiceError('Проверьте порядок и границы перерывов.')
        result.append([t.hour * 60 + t.minute for t in (left, right)])
        previous = at(day, right)
    return result


@concurrency_errors
@transaction.atomic
def assign_weekend(*, actor, order_id, expected_revision, day, start, end, user_ids, task_ids, breaks=None):
    from .notifications import publish

    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_tasks', order)
    users, tasks = _ids(user_ids), _ids(task_ids)
    if actor.pk in users:
        raise PermissionDenied('Нельзя назначить себе выходную смену.')
    if type(day) is not date or regular_end(day):
        raise OrderServiceError('Выберите нерабочий день.')
    begin, finish = at(day, start), at(day, end)
    if not timezone.now() <= begin < finish:
        raise OrderServiceError('Смену нужно назначить заранее в пределах дня.')
    pauses = _breaks(day, begin, finish, breaks)
    for user_id in sorted(users):
        worker = OrderAccess(user_id)
        if worker.filter_available_tasks(order_id).filter(pk__in=tasks).count() != len(tasks):
            raise PermissionDenied('Проверьте доступ сотрудника к заданиям.')
    for user_id in sorted(users):
        lock_employee(user_id)
        _check_free(user_id, begin, finish)
        shift = ExtraShift.objects.create(user_id=user_id, created_by=actor, kind=TimeKind.WEEKEND,
                                          start=begin, end=finish, breaks=pauses)
        member = order.members.get(user_id=user_id, left_at=None)
        added = 0
        for task_id in sorted(tasks):
            assignment, created = member.assignments.get_or_create(task_id=task_id)
            added += created
            ShiftAssignment.objects.create(shift=shift, assignment=assignment)
        record = event(order, actor, 'weekend_assigned', {}, {'shift': shift.pk, 'tasks': sorted(tasks)})
        if added:
            publish(order, 'tasks-assigned', f'event:{record.pk}', [user_id], f'Новых назначений: {added}.')
    return order


@concurrency_errors
@transaction.atomic
def start_overtime(*, actor, end):
    access = OrderAccess.for_user(actor)
    if not access.filter_orders(category='own_tasks').exists():
        raise PermissionDenied('Нет доступа к производственным заданиям.')
    lock_employee(actor.pk)
    now = local(timezone.now())
    day = now.date()
    boundary = regular_end(day)
    finish = at(day, end)
    if not boundary or not boundary <= now < finish:
        raise OrderServiceError('Переработка возможна после смены до конца рабочего дня.')
    pause_expired(user_id=actor.pk)
    _check_free(actor.pk, now, finish)
    return ExtraShift.objects.create(user=actor, created_by=actor, kind=TimeKind.OVERTIME, start=now, end=finish)


@concurrency_errors
@transaction.atomic
def change_overtime(*, actor, shift_id, end=None):
    if not getattr(actor, 'is_authenticated', False) or not actor.pk:
        raise PermissionDenied('Требуется авторизация.')
    lock_employee(actor.pk)
    shift = ExtraShift.objects.select_for_update().filter(pk=shift_id, user=actor, kind=TimeKind.OVERTIME).first()
    now = local(timezone.now())
    if not shift or not shift.start <= now < shift.end:
        raise PermissionDenied('Нет действующей переработки.')
    finish = now if end is None else at(now.date(), end)
    if finish <= shift.start or (end is not None and finish <= shift.end):
        raise OrderServiceError('Проверьте новое окончание переработки.')
    if end is not None:
        _check_free(actor.pk, shift.end, finish)
    shift.end = finish
    shift.save(update_fields=['end'])
    WorkInterval.objects.filter(shift=shift, end=None).update(limit=finish)
    if end is None:
        pause_expired(user_id=actor.pk)
    return shift

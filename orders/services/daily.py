from collections import defaultdict
from datetime import date, timedelta

from django.db import transaction
from django.db.models import F, OuterRef, Q
from django.db.models.functions import Coalesce, TruncDate
from django.utils import timezone

from orders.models import (
    CalendarException, DailyAssignment, OrderEvent, ResultCorrection, TaskAssignment, WorkInterval, WorkResult, WorkTask,
)

from .access import OrderAccess, internal_remaining
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .schedule import local
from .team import _ids, employee_area_pairs


def daily_rows(assignments, days):
    """Ежедневный план и его переходящий остаток по рабочим дням."""
    if not days:
        return {}
    first, last = min(days), max(days)
    today = local(timezone.now()).date()
    next_workday = today
    if last > today:
        exceptions = dict(CalendarException.objects.filter(date__gt=today, date__lte=last).values_list('date', 'working'))
        next_workday += timedelta(days=1)
        while next_workday <= last and not exceptions.get(next_workday, next_workday.weekday() < 5):
            next_workday += timedelta(days=1)
    ids = assignments.order_by().values('pk')
    plans = defaultdict(set)
    for pk, day in DailyAssignment.objects.filter(assignment_id__in=ids, date__lte=last).order_by(
        'date',
    ).values_list('assignment_id', 'date'):
        plans[pk].add(day)
    revisions = defaultdict(list)
    order_ids = assignments.order_by().values('task__order_id')
    for stamp, before, after in OrderEvent.objects.filter(
        order_id__in=order_ids, action='daily_plan_changed', occurred_at__date__gt=first,
    ).order_by('-occurred_at', '-pk').values_list('occurred_at', 'before', 'after'):
        if 'assignments' not in before:
            continue
        target = date.fromisoformat(after['date'])
        if target <= last:
            previous = set(before['assignments'])
            for pk in after['assignments']:
                revisions[pk].append((local(stamp).date(), target, pk in previous))
    # Поправки отражаются в состоянии того дня, на который они уже были зарегистрированы.
    tz = timezone.get_default_timezone()
    results = WorkResult.objects.filter(
        reported_by_id__in=ids, reported_at__date__range=(first, last),
    ).annotate(day=TruncDate('reported_at', tzinfo=tz))
    corrections = ResultCorrection.objects.annotate(day=TruncDate('created_at', tzinfo=tz)).filter(
        result_id=OuterRef('pk'), day__lte=OuterRef('day'),
    ).order_by('-pk')
    reported = set(results.annotate(
        effective=Coalesce(corrections.values('quantity')[:1], F('quantity')),
    ).filter(effective__gt=0).values_list('reported_by_id', 'day'))
    worked = set(WorkInterval.objects.filter(
        assignment_id__in=ids, start__date__range=(first, last),
    ).annotate(day=TruncDate('start', tzinfo=tz)).values_list('assignment_id', 'day'))
    relevant = set(plans) | set(revisions) | {pk for pk, _ in reported | worked}
    remaining = internal_remaining().order_by().values('task_id')
    assignments = assignments.filter(Q(pk__in=relevant) | Q(finished_at__date__range=(first, last))).select_related(
        'task__order__warehouse_order', 'task__area', 'task__assembly', 'member__user',
    )
    open_tasks = set(remaining.filter(task_id__in=assignments.order_by().values('task_id')).distinct().values_list(
        'task_id', flat=True,
    ))
    statuses = defaultdict(list)
    for stamp, before, after in OrderEvent.objects.filter(
        order_id__in=order_ids, action='task_status',
    ).order_by('occurred_at', 'pk').values_list('occurred_at', 'before', 'after'):
        statuses[after['task']].append((local(stamp).date(), before['status'], after['status']))
    rows = {day: [] for day in days}
    for assignment in assignments:
        pk = assignment.pk
        finished = local(assignment.finished_at).date() if assignment.finished_at else None
        left = local(assignment.member.left_at).date() if assignment.member.left_at else None
        for day, working in days.items():
            planned_dates = plans[pk].copy()
            for changed, target, was_planned in revisions[pk]:
                if changed <= day:
                    break
                if was_planned:
                    planned_dates.add(target)
                else:
                    planned_dates.discard(target)
            planned = day in planned_dates
            original = min((value for value in planned_dates if value <= day), default=None)
            history = statuses[assignment.task_id]
            status = history[0][1] if history else assignment.task.status
            for changed, _, state in history:
                if changed > day:
                    break
                status = state
            task_done = status == WorkTask.Status.COMPLETED
            open_on_day = not task_done and (assignment.task_id in open_tasks or bool(history))
            carried = bool(
                not planned and original and working and (not left or day < left)
                and (day <= today or (day == next_workday and original <= today))
                and ((finished and day <= finished) or (not finished and assignment.enabled and open_on_day))
            )
            has_result, has_work = (pk, day) in reported, (pk, day) in worked
            if planned or carried or has_result or has_work or finished == day:
                rows[day].append({
                    'assignment': assignment, 'planned': planned, 'carried': carried, 'original': original,
                    'completed_by_date': task_done or bool(finished and finished <= day),
                    'reported': has_result, 'worked': has_work,
                })
    return rows


@concurrency_errors
@transaction.atomic
def plan_daily(*, actor, order_id, expected_revision, day, assignment_ids, planned):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('plan', order)
    ids = _ids(assignment_ids)
    access.require_related(order_id, TaskAssignment, *ids)
    if type(day) is not date or type(planned) is not bool:
        raise OrderServiceError('Укажите дату и действие с планом.')
    on_day = DailyAssignment.objects.filter(assignment_id__in=ids, date=day)
    previous = sorted(on_day.values_list('assignment_id', flat=True))
    if planned:
        assignments = TaskAssignment.objects.filter(
            pk__in=ids, enabled=True, member__left_at=None, finished_at=None,
            task_id__in=internal_remaining().values('task_id'),
        ).exclude(task__status=WorkTask.Status.COMPLETED)
        pairs = list(assignments.values_list('member__user_id', 'task__area_id'))
        skills = employee_area_pairs({user_id for user_id, _ in pairs})
        if len(pairs) != len(ids) or any(pair not in skills for pair in pairs):
            raise OrderServiceError('Выберите действующие незавершённые назначения сотрудников.')
        for pk in sorted(ids):
            DailyAssignment.objects.get_or_create(assignment_id=pk, date=day)
    else:
        on_day.delete()
    event(order, actor, 'daily_plan_changed', {'assignments': previous},
          {'assignments': sorted(ids), 'date': day.isoformat(), 'planned': planned})
    return order


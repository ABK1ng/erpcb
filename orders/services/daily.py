from datetime import date

from django.db import transaction

from orders.models import DailyAssignment, TaskAssignment, WorkTask

from .access import OrderAccess, internal_remaining
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .team import _ids, employee_area_pairs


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
        DailyAssignment.objects.filter(assignment_id__in=ids, date=day).delete()
    event(order, actor, 'daily_plan_changed', {}, {'assignments': sorted(ids), 'date': day.isoformat(), 'planned': planned})
    return order


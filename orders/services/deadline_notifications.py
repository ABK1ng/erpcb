from datetime import timedelta

from django.db import models, transaction
from django.db.models import F, Max, Q
from django.urls import reverse
from django.utils import timezone

from notifications.services import notify
from orders.models import DailyAssignment, PlanStage, ProductionOrder, WorkTask

from .notifications import RESPONSIBLE_LEADERS, employees_with_roles
from .production_dates import ProductionDates


S = ProductionOrder.Status
IN_PRODUCTION = (S.PREPARATION, S.RELEASED, S.PRODUCTION)
SHIPPING_OFFSETS = (7, 3, 1, 0, -1)
WORK_OFFSETS = (1, -1)


def _dates(today, offsets):
    return [today + timedelta(days=offset) for offset in offsets]


def ongoing_daily_plans():
    return DailyAssignment.objects.filter(
        assignment__enabled=True, assignment__finished_at=None,
        assignment__member__left_at=None, assignment__member__joined_at__lte=timezone.now(),
        assignment__task__order__status__in=IN_PRODUCTION,
    ).exclude(assignment__task__status=WorkTask.Status.COMPLETED)


def ongoing_work_stages():
    return PlanStage.objects.filter(
        Q(task_id__isnull=False) | Q(assembly_id__isnull=False),
        order__status__in=IN_PRODUCTION, actual_end=None,
    ).exclude(task__status=WorkTask.Status.COMPLETED)


def _deadline(order, recipients, kind, target_id, due, today, label):
    offset = (due - today).days
    title = 'Срок просрочен' if offset < 0 else 'Наступил срок' if not offset else 'Приближается срок'
    return notify(
        recipients=recipients, target=order, category='deadlines', event_type=f'{kind}-deadline',
        event_key=f'orders:deadline:{kind}:{order.pk}:{target_id}:{due}:{offset}',
        title=title, text=f'Заказ №{order.warehouse_order.number}. {label} — {due:%d.%m.%Y}.',
        url=reverse('orders:detail', args=[order.pk]),
        access_scope='shipping-deadline' if kind == 'shipping' else 'work-deadline',
    )


@transaction.atomic
def _check_order(order_id, today, recipients):
    # Сериализуем проверку с планированием, завершением и другими запусками, включая SQLite.
    order_row = ProductionOrder.objects.filter(pk=order_id)
    if not models.QuerySet.update(order_row, revision=F('revision')):
        return 0
    order = order_row.select_related('warehouse_order').get()
    created = 0
    if order.status != S.SHIPPED and not order.shipped_at and order.planned_shipping in _dates(today, SHIPPING_OFFSETS):
        created += _deadline(order, recipients, 'shipping', order.pk, order.planned_shipping, today, 'Отгрузка')
    if order.status not in IN_PRODUCTION:
        return created

    work_dates = _dates(today, WORK_OFFSETS)
    stages = list(ongoing_work_stages().filter(order=order, planned_end__in=work_dates).select_related('task'))
    daily = ongoing_daily_plans().filter(assignment__task__order=order).values(
        'assignment_id', 'assignment__task_id',
    ).annotate(due=Max('date')).filter(due__in=work_dates)
    due_tasks = {(row['assignment__task_id'], row['due']) for row in daily}
    facts = ProductionDates([order.pk]) if stages else None
    for stage in stages:
        _, end, _ = facts.stage(stage)
        if end:
            continue
        if stage.task_id:
            due_tasks.add((stage.task_id, stage.planned_end))
        else:
            created += _deadline(order, recipients, 'assembly', stage.assembly_id, stage.planned_end, today,
                                 f'Узел №{stage.assembly_id}')
    for task_id, due in sorted(due_tasks):
        created += _deadline(order, recipients, 'task', task_id, due, today, f'Задание №{task_id}')
    return created


def check_deadlines():
    today = timezone.localdate()
    recipients = employees_with_roles(RESPONSIBLE_LEADERS)
    if not recipients:
        return 0
    work_dates = _dates(today, WORK_OFFSETS)
    candidates = ProductionOrder.objects.filter(
        Q(planned_shipping__in=_dates(today, SHIPPING_OFFSETS), shipped_at=None) & ~Q(status=S.SHIPPED)
        | Q(pk__in=ongoing_work_stages().filter(planned_end__in=work_dates).values('order_id'))
        | Q(pk__in=ongoing_daily_plans().filter(date__in=work_dates).values('assignment__task__order_id')),
    )
    return sum(_check_order(pk, today, recipients) for pk in candidates.order_by('pk').values_list('pk', flat=True))

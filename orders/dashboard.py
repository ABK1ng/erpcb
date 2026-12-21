"""Сводки производства на текущих данных и журнале фактических событий."""
from collections import defaultdict
from datetime import time, timedelta
from urllib.parse import urlencode

from django.db.models import Count, Exists, F, Max, OuterRef, Q, Subquery, Sum
from django.db.models.functions import TruncDate
from django.urls import reverse
from django.utils import timezone

from orders.management_queries import employee_name
from orders.models import (
    DailyAssignment, ExternalProcessing, OrderEvent, OrderMember, OrderOperation, PlanStage, ProductionOrder,
    TimeKind, WorkInterval, WorkTask,
)
from orders.services.access import active_employments, internal_links
from orders.services.inspection import readiness_blockers
from orders.services.materials import material_deficits
from orders.services.planning import outside_order
from orders.services.production_dates import ProductionDates, operation_movements
from orders.services.readiness import _operation_rows, _percent, readiness_overview
from orders.services.schedule import at, break_end, local
from orders.services.work_time import measured_intervals


STATUS = ProductionOrder.Status
DONE = WorkTask.Status.COMPLETED
IN_PRODUCTION = (STATUS.RELEASED, STATUS.PRODUCTION)
METRICS = {
    'active': 'Активные заказы', 'production': 'В производстве', 'inspection': 'На приёмке ОТК',
    'shipping': 'Готовы к отгрузке', 'overdue': 'Просроченные заказы',
    'busy': 'Сотрудники с активными заданиями', 'completed': 'Выполненные задания за период',
}


def order_url(pk, section='overview', **params):
    return reverse('orders:detail', args=[pk]) + '?' + urlencode({'section': section, **params})


def task_url(order_id, task_id, is_rework):
    return order_url(order_id, 'rework' if is_rework else 'tasks', task=task_id)


def minutes(seconds):
    value = int(seconds) // 60
    return f'{value // 60} ч {value % 60:02d} мин'


def _series(title, rows, labels, *, scale=None, empty='Нет данных за выбранный период.'):
    if scale is None:
        scale = max((abs(value) for _, values in rows for value in values if value is not None), default=0)
    return {
        'title': title, 'labels': labels, 'empty': empty,
        'rows': [
            {'label': label, 'bars': [
                {'label': legend, 'value': value,
                 'width': min(100, round(abs(value) * 100 / scale, 2)) if scale and value is not None else 0}
                for legend, value in zip(labels, values)
            ]} for label, values in rows
        ],
    }


def operation_chart(order_ids, area_id=None):
    operations = _operation_rows(order_ids)
    if area_id:
        operations = operations.filter(area_id=area_id)
    rows = operations.values('area__name', 'area_id').annotate(
        planned=Sum('planned_quantity'), done=Sum('completed'),
        unknown=Count('pk', filter=Q(taskitem__isnull=True) | Q(
            area__code='outsourcing', external_processing__isnull=True,
        )),
    ).order_by('area__name', 'area_id')
    return _series('Выполнение операций по участкам', [
        (row['area__name'] + (' · неполный факт' if row['unknown'] else ''), (row['planned'], row['done']))
        for row in rows
    ], ('План, ед.', 'Подтверждено, ед.'))


def _dated_totals(query, field, expression, start, end, *, operation=None):
    if operation is None:
        query = query.filter(**{f'{field}__gte': start})
    keys = ('day', operation) if operation else ('day',)
    return query.filter(**{f'{field}__lt': end}).order_by().annotate(
        day=TruncDate(field, tzinfo=timezone.get_default_timezone()),
    ).values(*keys).annotate(amount=Sum(expression)).values_list(*keys, 'amount')


def production_history(order_ids, begin, finish, *, area_id=None, cumulative=False):
    """Дельты выпуска по датам факта. Корректировки отражаются на дату внесения."""
    deltas, operation_totals = defaultdict(int), defaultdict(int)
    for query, field, operation, expression in operation_movements(order_ids, area_id):
        for day, *op, value in _dated_totals(query, field, expression, begin, finish,
                                             operation=operation if cumulative else None):
            deltas[day] += value
            if op:
                operation_totals[op[0]] += value
    return sorted(deltas.items()), operation_totals


def history_chart(order_ids, begin, finish, *, area_id=None, readiness=None, display_end=None):
    cumulative = readiness is not None
    quantities, totals = production_history(order_ids, begin, finish, area_id=area_id, cumulative=cumulative)
    rows, total = [], 0
    # Если журнал не объясняет текущее количество, проценты прошлого восстановить нельзя.
    checkable = (
        cumulative and all(op.execution_known and totals[pk] == op.completed
                           for pk, op in readiness.operations.items())
    )
    planned = readiness.equipment.planned_operations if cumulative else None
    for day, delta in quantities:
        total += delta
        if day < local(begin).date() or (display_end and day >= local(display_end).date()):
            continue
        if cumulative:
            percent = _percent(total, planned) if checkable and 0 <= total <= planned else None
            rows.append((day, (percent,)))
        else:
            rows.append((day, (max(0, delta), min(0, delta))))
    if cumulative:
        return _series('Динамика выполнения операций', rows if checkable else [], ('Накопленный выпуск, %',),
                       scale=100, empty='Нет событий в периоде или журнал не позволяет восстановить процент.')
    return _series('Динамика выполнения операций', rows, ('Чистый прирост, ед.', 'Чистое снижение, ед.'))


def order_history_chart(order, readiness, begin, end, now):
    # Для закрытого периода проверяем полноту журнала на текущий момент.
    return history_chart([order.pk], begin, now, readiness=readiness, display_end=end)


def time_breakdown(intervals, begin, finish):
    totals = defaultdict(int)
    by_work = defaultdict(int)
    by_area = defaultdict(int)
    by_employee = defaultdict(int)
    detail = defaultdict(lambda: {'seconds': 0, 'approximate': False})
    for interval, elapsed in measured_intervals(intervals, begin, finish):
        task = interval.assignment.task
        seconds = elapsed.total_seconds()
        totals[interval.kind] += seconds
        by_work[task.is_rework] += seconds
        by_area[task.area.name, task.area_id] += seconds
        by_employee[interval.user_id] += seconds
        key = (employee_name(interval.user), interval.user_id, task.area.name, task.area_id,
               task.order.warehouse_order.number, task.order_id,
               task.assembly.name if task.assembly_id else 'Без узла', task.assembly_id or 0,
               task.is_rework, interval.kind)
        row = detail[key]
        row['seconds'] += seconds
        row['approximate'] |= interval.approximate
    rows = []
    for key, value in sorted(detail.items()):
        employee, employee_id, area, area_id, number, order_id, node, node_id, rework, kind = key
        rows.append(dict(employee=employee, employee_id=employee_id, area=area, area_id=area_id,
                         number=number, node=node, rework=rework,
                         kind=TimeKind(kind).label, **value,
                         url=order_url(order_id, 'structure', position=node_id) if node_id else None))
    charts = [
        _series('Трудозатраты по участкам', [(key[0], (value,)) for key, value in sorted(by_area.items())],
                ('Человеко-время',)),
        _series('Основные работы и доработки', [('Основные работы', (by_work[False],)),
                                               ('Доработки', (by_work[True],))] if totals else [], ('Человеко-время',)),
        _series('Рабочее время по видам', [(kind.label, (totals[kind],)) for kind in TimeKind] if totals else [],
                ('Человеко-время',)),
    ]
    for chart in charts:
        chart['duration'] = True
    return {'seconds': sum(totals.values()), 'charts': charts, 'detail': rows}, by_employee


def interval_details(intervals):
    return intervals.select_related(
        'user', 'assignment__task__area', 'assignment__task__assembly', 'assignment__task__order__warehouse_order',
    )


def _daily_plan(tasks, first, last, today):
    rows = DailyAssignment.objects.filter(assignment__task__in=tasks, date__range=(first, last)).order_by()
    rows = rows.annotate(finished_on=TruncDate('assignment__finished_at', tzinfo=timezone.get_default_timezone()))
    rows = rows.values('date').annotate(
        planned=Count('pk'), done=Count('pk', filter=Q(finished_on__lte=F('date'))),
    ).order_by('date')
    return _series('Выполнение ежедневного плана', [
        (row['date'], (row['planned'], row['done'] if row['date'] <= today else None))
        for row in rows
    ], ('Назначения в плане', 'Завершено к концу дня'))


def _shipping_chart(orders, first, last):
    by_day = defaultdict(lambda: [None, None])
    orders = orders.annotate(shipped_on=TruncDate('shipped_at', tzinfo=timezone.get_default_timezone()))
    for index, field in enumerate(('planned_shipping', 'shipped_on')):
        values = orders.filter(**{f'{field}__range': (first, last)}).order_by().values(field)
        for row in values.annotate(count=Count('pk')):
            by_day[row[field]][index] = row['count']
    return _series('План и факт отгрузки', sorted(by_day.items()), ('Запланировано', 'Отгружено'))


def stages_for(orders, area_id=None):
    stages = PlanStage.objects.filter(order_id__in=orders)
    if area_id:
        assembly_tasks = WorkTask.objects.filter(
            order_id=OuterRef('order_id'), assembly_id=OuterRef('assembly_id'), area_id=area_id,
        )
        stages = stages.filter(Q(area_id=area_id) | Q(operation__area_id=area_id) |
                               Q(task__area_id=area_id) | Exists(assembly_tasks))
    return stages


def stage_dates(orders, first=None, last=None, area_id=None, *, stage_id=None, include_empty=False, facts=None):
    stages = stages_for(orders, area_id)
    if stage_id:
        stages = stages.filter(pk=stage_id)
    stages = list(stages.select_related(
        'area', 'assembly', 'operation__position', 'order__warehouse_order', 'task',
    ).order_by('order_id', 'pk'))
    dates = facts if facts is not None else ProductionDates(orders)
    rows = []
    for stage in stages:
        actual_start, actual_end, _ = dates.stage(stage)
        days = (stage.planned_start, stage.planned_end, actual_start, actual_end)
        if not include_empty and not any(day and (first is None or first <= day <= last) for day in days):
            continue
        if stage.task_id:
            label = f'Задание № {stage.task_id}'
        elif stage.area_id:
            label = stage.area.name
        elif stage.assembly_id:
            label = stage.assembly.name
        else:
            label = f'{stage.operation.position.name} · {stage.operation.area_name}'
        rows.append({
            'label': label, 'number': stage.order.warehouse_order.number,
            'planned_start': stage.planned_start, 'planned_end': stage.planned_end,
            'actual_start': actual_start, 'actual_end': actual_end,
            'stage_id': stage.pk,
            'warning': outside_order(stage.planned_start, stage.planned_end,
                                     stage.order.planned_start, stage.order.planned_end),
            'url': order_url(stage.order_id, 'planning', stage=stage.pk),
        })
    return rows


def _stage_chart(stages, first, last):
    by_day = defaultdict(lambda: [None, None])
    for row in stages:
        for index, field in enumerate(('planned_end', 'actual_end')):
            day = row[field]
            if day and first <= day <= last:
                by_day[day][index] = (by_day[day][index] or 0) + 1
    return _series('План и факт окончания этапов', sorted(by_day.items()), ('План', 'Факт'))


def _completed_tasks(tasks, order_ids, begin, finish):
    changes = OrderEvent.objects.filter(
        order_id__in=order_ids, occurred_at__gte=begin, occurred_at__lt=finish,
        action='task_status', after__status=DONE,
    ).order_by().values('order_id', 'after__task').annotate(completed_at=Max('occurred_at'))
    dates = {(row['order_id'], row['after__task']): row['completed_at'] for row in changes}
    return [{
        'number': task.order.warehouse_order.number, 'area': task.area.name, 'id': task.pk,
        'rework': task.is_rework, 'date': dates[task.order_id, task.pk],
        'url': task_url(task.order_id, task.pk, task.is_rework),
    } for task in tasks.filter(pk__in={pk for _, pk in dates if type(pk) is int}).select_related(
        'area', 'order__warehouse_order',
    ).order_by('order_id', 'pk') if (task.order_id, task.pk) in dates]


def _occupancy(orders, tasks, totals, now, *, area_id, all_staff):
    members = OrderMember.objects.filter(
        order_id__in=orders, joined_at__lte=now, left_at=None,
    ).values('user_id')
    links = internal_links()
    if area_id:
        links = links.filter(area_id=area_id)
    employments = active_employments().filter(positions__area_links__in=links)
    if not all_staff:
        employments = employments.filter(user_id__in=members)
    roster = defaultdict(set)
    for user_id, area in employments.order_by().values_list('user_id', 'positions__area_links__area__name'):
        roster[user_id].add(area)

    latest = WorkInterval.objects.filter(user_id=OuterRef('user_id'), start__lte=now).order_by('-start', '-pk')
    users = active_employments().filter(user_id__in=roster).select_related('user').order_by(
        'user__last_name', 'user__first_name', 'user_id',
    )
    latest_ids = users.order_by().annotate(latest=Subquery(latest.values('pk')[:1])).values('latest')
    current = interval_details(WorkInterval.objects.filter(
        pk__in=latest_ids, assignment__task__in=tasks,
    ).select_related('assignment__member'))
    current = {row.user_id: row for row in current}
    manual_pauses = set(OrderEvent.objects.filter(
        order_id__in=orders, action='work_paused', after__assignment__isnull=False,
        before__interval__in=[row.pk for row in current.values() if row.end and not row.manual],
    ).values_list('before__interval', flat=True))
    rows = []
    for employment in users:
        user_id = employment.user_id
        interval = current.get(user_id)
        row = dict(employee=employee_name(employment.user), area=', '.join(sorted(roster[user_id])),
                   state='no_task', seconds=totals.get(user_id, 0))
        if interval is not None:
            if interval.end is None and (interval.limit is None or interval.limit > now):
                row['state'] = 'break' if break_end(now, interval.breaks) else 'working'
            elif (interval.pk in manual_pauses and interval.assignment.enabled
                  and interval.assignment.finished_at is None and interval.assignment.member.left_at is None
                  and interval.assignment.task.status != DONE and interval.assignment.task.order.status in IN_PRODUCTION):
                row['state'] = 'paused'
            if row['state'] != 'no_task':
                task = interval.assignment.task
                row.update(area=task.area.name, number=task.order.warehouse_order.number, task=task.pk,
                           url=task_url(task.order_id, task.pk, task.is_rework))
        rows.append(row)
    return rows


def _problem_rows(access, by_id, tasks, today, area_id, stages):
    active = [pk for pk, row in by_id.items() if row['status'] != STATUS.SHIPPED]
    work_orders = [pk for pk in active if by_id[pk]['status'] in IN_PRODUCTION]
    problems = defaultdict(list)

    def add(pk, label, target):
        problems[pk].append({'label': label, 'url': target})

    for pk, rows in material_deficits(access=access, order_ids=active).items():
        for row in rows:
            add(pk, f'Дефицит · {row.nomenclature}', order_url(pk, 'materials', catalog=row.catalog,
                                                              material=row.nomenclature_id, deficit=1))
    unfinished = tasks.filter(order_id__in=active).exclude(status=DONE).order_by('pk')
    for pk, task, area in unfinished.filter(is_rework=True).values_list('order_id', 'pk', 'area__name'):
        add(pk, f'Доработка № {task} · {area}', task_url(pk, task, True))

    pending = ExternalProcessing.objects.filter(
        operation__position__order_id__in=active, status__in=(ExternalProcessing.Status.PLANNED,
                                                            ExternalProcessing.Status.SENT),
    )
    if area_id:
        pending = pending.filter(operation__area_id=area_id)
    external_history = access.allows('external_history')
    for pk, operation, position_id, position in pending.order_by('pk').values_list(
        'operation__position__order_id', 'operation_id', 'operation__position_id', 'operation__position__name',
    ):
        add(pk, f'Сторонняя обработка · {position}',
            order_url(pk, 'external', operation=operation) if external_history else
            order_url(pk, 'structure', position=position_id))

    late = [row['stage_id'] for row in stages if row['stage_id'] and row['planned_end']
            and row['planned_end'] < today and not row['actual_end']]
    deadlines = PlanStage.objects.filter(pk__in=late, order_id=OuterRef('order_id'))
    next_plan = DailyAssignment.objects.filter(assignment_id=OuterRef('assignment_id'), date__gte=today)
    missed_daily = DailyAssignment.objects.filter(
        assignment__task_id=OuterRef('pk'), assignment__finished_at=None,
        assignment__enabled=True, assignment__member__left_at=None, date__lt=today,
    ).filter(~Exists(next_plan))
    missed = unfinished.filter(order_id__in=work_orders).filter(
        Exists(deadlines.filter(area_id=OuterRef('area_id'))) |
        Exists(deadlines.filter(assembly_id=OuterRef('assembly_id'))) |
        Exists(deadlines.filter(task_id=OuterRef('pk'))) |
        Exists(deadlines.filter(operation__taskitem__task_id=OuterRef('pk'),
                                operation__taskitem__completed_quantity__lt=F('operation__planned_quantity'))),
    )
    for pk, task, rework in missed.values_list('order_id', 'pk', 'is_rework'):
        add(pk, f'Просроченное задание № {task}', task_url(pk, task, rework))
    for pk, task, rework in unfinished.filter(order_id__in=work_orders).filter(
        Exists(missed_daily),
    ).values_list('order_id', 'pk', 'is_rework'):
        add(pk, f'Не завершён исходный дневной план · задание № {task}', task_url(pk, task, rework))
    for pk in active:
        row = by_id[pk]
        if row['planned'] and today <= row['planned'] <= today + timedelta(days=7):
            add(pk, f'Отгрузка до {row["planned"].strftime("%d.%m.%Y")}', order_url(pk, 'overview'))

    inspection_ids = [pk for pk in work_orders if by_id[pk]['status'] == STATUS.PRODUCTION]
    blocked = set(WorkTask.objects.filter(order_id__in=inspection_ids).exclude(status=DONE).values_list(
        'order_id', flat=True,
    ))
    blocked.update(WorkInterval.objects.filter(
        assignment__task__order_id__in=inspection_ids, end=None,
    ).values_list('assignment__task__order_id', flat=True))
    from orders.presentation import ISSUES
    for pk, readiness in readiness_overview(access=access, order_ids=inspection_ids).items():
        reasons = readiness_blockers(readiness)
        if pk in blocked:
            reasons |= {'unfinished_work'}
        if reasons:
            add(pk, 'Передача в ОТК · ' + ', '.join(ISSUES[key].lower() for key in sorted(reasons)),
                order_url(pk, 'overview'))
    return [{'number': by_id[pk]['number'], 'url': order_url(pk), 'issues': issues} for pk, issues in problems.items()]


def dashboard_data(access, filters, *, now):
    first, last = filters['first'], filters['last']
    today = local(now).date()
    begin, end = at(first, time.min), at(last + timedelta(days=1), time.min)
    finish = min(end, now)
    orders = access.filter_orders(category='analytics')
    for field, name in (('version__equipment_id', 'equipment'), ('pk', 'order'), ('status', 'status')):
        if filters.get(name):
            orders = orders.filter(**{field: filters[name]})
    area_id = filters.get('area')
    if area_id:
        orders = orders.filter(
            Exists(WorkTask.objects.filter(order_id=OuterRef('pk'), area_id=area_id)) |
            Exists(OrderOperation.objects.filter(position__order_id=OuterRef('pk'), area_id=area_id)),
        )
    rows = list(orders.order_by('warehouse_order__number', 'pk').values(
        'pk', number=F('warehouse_order__number'), equipment=F('equipment_name'),
        state=F('status'), planned=F('planned_shipping'), actual=F('shipped_at'),
    ))
    status_labels = dict(STATUS.choices)
    counts = dict.fromkeys(status_labels, 0)
    by_id = {}
    for row in rows:
        pk, status = row.pop('pk'), row.pop('state')
        row.update(status=status, status_label=status_labels[status], url=order_url(pk),
                   overdue=bool(status != STATUS.SHIPPED and not row['actual'] and row['planned'] and row['planned'] < today))
        counts[status] += 1
        by_id[pk] = row
    tasks = WorkTask.objects.filter(order_id__in=by_id)
    if area_id:
        tasks = tasks.filter(area_id=area_id)
    intervals = interval_details(WorkInterval.objects.filter(assignment__task__in=tasks))
    time_data, totals = time_breakdown(intervals, begin, finish)
    occupancy = _occupancy(by_id, tasks, totals, now, area_id=area_id,
                           all_staff=not any(filters.get(key) for key in ('order', 'equipment', 'status')))
    completed = _completed_tasks(tasks, by_id, begin, finish)
    matches = {
        'active': [row for row in rows if row['status'] != STATUS.SHIPPED],
        'production': [row for row in rows if row['status'] == STATUS.PRODUCTION],
        'inspection': [row for row in rows if row['status'] == STATUS.INSPECTION],
        'shipping': [row for row in rows if row['status'] == STATUS.STORED],
        'overdue': [row for row in rows if row['overdue']],
        'busy': [row for row in occupancy if row['state'] in ('working', 'break')],
        'completed': completed,
    }
    metric = filters.get('metric')
    facts = ProductionDates(by_id)
    stage_rows = stage_dates(by_id, area_id=area_id, facts=facts)
    for order in orders.select_related('warehouse_order'):
        if order.planned_start or order.planned_end:
            actual_start, actual_end, _ = facts.order(order)
            stage_rows.append({
                'stage_id': None, 'label': 'Производственный заказ', 'number': order.warehouse_order.number,
                'planned_start': order.planned_start, 'planned_end': order.planned_end,
                'actual_start': actual_start, 'actual_end': actual_end, 'url': order_url(order.pk, 'planning'),
            })
    stages = [row for row in stage_rows if any(
        row[key] and first <= row[key] <= last for key in ('planned_start', 'planned_end', 'actual_start', 'actual_end')
    )]
    return {
        'cards': [{'key': key, 'label': label, 'value': len(matches[key])} for key, label in METRICS.items()],
        'charts': [
            _series('Заказы по статусам', [(label, (counts[key],)) for key, label in STATUS.choices] if rows else [],
                    ('Заказы',)),
            operation_chart(by_id, area_id), _daily_plan(tasks, first, last, today),
            history_chart(by_id, begin, finish, area_id=area_id), _shipping_chart(orders, first, last),
            _stage_chart(stages, first, last), *time_data['charts'],
        ],
        'orders': matches[metric] if metric and metric not in ('busy', 'completed') else rows,
        'occupancy': matches['busy'] if metric == 'busy' else occupancy, 'completed': completed,
        'time': time_data, 'problems': _problem_rows(access, by_id, tasks, today, area_id, stage_rows),
        'stages': stages,
    }


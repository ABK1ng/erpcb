"""Представления рабочего календаря и диаграммы Ганта."""
from collections import defaultdict
from datetime import time, timedelta

from django.db.models import Exists, OuterRef

from orders.dashboard import order_url, task_url
from orders.management_queries import employee_name
from orders.models import (
    CalendarException, ExtraShift, Inspection, OrderOperation, OrderPosition, PlanStage, ShiftAssignment,
    TaskAssignment, TimeKind, WorkInterval, WorkTask,
)
from orders.services.daily import daily_rows
from orders.services.planning import outside_order
from orders.services.production_dates import ProductionDates, local_date
from orders.services.schedule import END, at, local, regular_end_from_exception


def calendar_scope(access, filters):
    management = access.allows('analytics')
    assignments = TaskAssignment.objects.all() if management else access.own_assignments()
    orders = access.filter_orders().select_related('warehouse_order')
    for field, name in (('version__equipment_id', 'equipment'), ('pk', 'order'), ('status', 'status')):
        if filters.get(name):
            orders = orders.filter(**{field: filters[name]})
    tasks = WorkTask.objects.filter(order__in=orders)
    area = filters.get('area')
    employee = filters.get('employee')
    if area:
        tasks = tasks.filter(area_id=area)
    if employee:
        assignments = assignments.filter(member__user_id=employee)
    if employee or not management:
        tasks = tasks.filter(Exists(assignments.filter(task_id=OuterRef('pk'))))
    if area or employee:
        operations = OrderOperation.objects.filter(position__order_id=OuterRef('pk'), area_id=area)
        has_tasks = Exists(tasks.filter(order_id=OuterRef('pk')))
        orders = orders.filter(has_tasks | Exists(operations) if area and management and not employee else has_tasks)
    return orders.order_by('warehouse_order__number', 'pk'), tasks, assignments.filter(task__in=tasks)


def _number(order):
    return f'№ {order.warehouse_order.number} · {order.equipment_name}'


def _task_link(task, management):
    if management:
        return task_url(task.order_id, task.pk, task.is_rework)
    return order_url(task.order_id, 'tasks', task=task.pk)


def _stage_row(order, kind, pk, label, url, actual, stage=None):
    start = stage.planned_start if stage else None
    end = stage.planned_end if stage else None
    return {
        'key': f'{kind}:{pk}', 'label': label, 'url': url, 'start': start, 'end': end,
        'actual_start': actual[0], 'actual_end': actual[1], 'percent': actual[2],
        'warning': outside_order(start, end, order.planned_start, order.planned_end),
    }


def _order_row(order, actual):
    start, end, percent = actual
    return {
        'key': 'order', 'label': _number(order), 'url': order_url(order.pk), 'order_id': order.pk,
        'start': order.planned_start, 'end': order.planned_end, 'actual_start': start, 'actual_end': end,
        'percent': percent, 'shipping': order.planned_shipping, 'shipped': local_date(order.shipped_at),
    }


def _row_dates(row, first, last, today):
    row['overdue'] = bool(row['end'] and row['end'] < today and not row['actual_end'])
    row['shipping_overdue'] = bool(row.get('shipping') and row['shipping'] < today and not row.get('shipped'))
    count = (last - first).days + 1
    bars = []
    for start, end, style, label in (
        (row['start'], row['end'], 'primary', 'План'),
        (row['actual_start'], row['actual_end'], 'info', 'Факт'),
        (row.get('shipping'), row.get('shipping'), 'warning', 'План отгрузки'),
        (row.get('shipped'), row.get('shipped'), 'success', 'Факт отгрузки'),
    ):
        if not (start or end):
            continue
        left, right = start or end, end or start
        if left <= last and right >= first:
            bars.append({
                'left': (max(first, left) - first).days * 100 / count,
                'width': ((min(last, right) - max(first, left)).days + 1) * 100 / count,
                'style': style, 'label': label, 'start': start, 'end': end,
                'lane': {'primary': 0, 'info': 1, 'warning': 2, 'success': 3}[style],
            })
    row['bars'] = bars
    return row


def _schedule_rows(orders, tasks, filters, *, detailed):
    ids = [order.pk for order in orders]
    dates = ProductionDates(ids)
    if not detailed:
        return [(order, _order_row(order, dates.order(order)), []) for order in orders]
    stages = {}
    for stage in PlanStage.objects.filter(order_id__in=ids).select_related('task'):
        for kind in ('area', 'assembly', 'operation', 'task'):
            pk = getattr(stage, f'{kind}_id')
            if pk:
                stages[stage.order_id, kind, pk] = stage
                break
    nodes = defaultdict(list)
    for node in OrderPosition.objects.filter(order_id__in=ids, kind=OrderPosition.Kind.ASSEMBLY).order_by('display_order', 'pk'):
        nodes[node.order_id].append(node)
    order_tasks = defaultdict(list)
    for task in tasks.select_related('area', 'assembly').order_by('area__name', 'pk'):
        order_tasks[task.order_id].append(task)
    operations = OrderOperation.objects.filter(position__order_id__in=ids).select_related('position', 'area')
    if filters.get('area'):
        operations = operations.filter(area_id=filters['area'])
    if filters.get('employee'):
        operations = operations.filter(taskitem__task__in=tasks)
    order_ops = defaultdict(list)
    for op in operations.order_by('area_name', 'pk'):
        order_ops[op.position.order_id].append(op)

    result = []
    for order in orders:
        def row(kind, pk, label, url):
            key = {f'{kind}_id': pk}
            stage = stages.get((order.pk, kind, pk)) or PlanStage(order_id=order.pk, **key)
            return _stage_row(order, kind, pk, label, url, dates.stage(stage), stage)

        areas, branches = {}, defaultdict(list)
        included_nodes = set()
        for task in order_tasks[order.pk]:
            areas[task.area_id] = task.area.name
            included_nodes.add(task.assembly_id)
            if (order.pk, 'task', task.pk) not in stages:
                stages[order.pk, 'task', task.pk] = PlanStage(order_id=order.pk, task=task)
            branches[task.assembly_id].append(row('task', task.pk, f'Задание № {task.pk} · {task.area.name}',
                                                  _task_link(task, True)))
        for op in order_ops[order.pk]:
            areas[op.area_id] = op.area_name
            node = op.position_id if op.position.kind == OrderPosition.Kind.ASSEMBLY else op.position.parent_id
            included_nodes.add(node)
            branches[node].append(row('operation', op.pk, f'{op.position.name} · {op.area_name}',
                                      order_url(order.pk, 'structure', position=op.position_id)))
        filtered = filters.get('area') or filters.get('employee')
        parents = {node.pk: node.parent_id for node in nodes[order.pk]}
        for node in tuple(included_nodes):
            parent = parents.get(node)
            while parent is not None and parent not in included_nodes:
                included_nodes.add(parent)
                parent = parents.get(parent)
        assemblies = [node for node in nodes[order.pk] if not filtered or node.pk in included_nodes]
        for node in assemblies:
            stage = row('assembly', node.pk, node.name, order_url(order.pk, 'structure', position=node.pk))
            stage['children'] = branches[node.pk]
            branches[node.parent_id].append(stage)
        area_rows = [
            row('area', pk, f'Участок · {name}', order_url(order.pk, 'tasks', area=pk))
            for pk, name in sorted(areas.items(), key=lambda pair: pair[1])
        ]
        result.append((order, _order_row(order, dates.order(order)), area_rows + branches[None]))
    return result


def _calendar_days(first, last):
    exceptions = CalendarException.objects.in_bulk(field_name='date', id_list=list(
        first + timedelta(days=offset) for offset in range((last - first).days + 1)
    ))
    days = {}
    for offset in range((last - first).days + 1):
        day = first + timedelta(days=offset)
        exception = exceptions.get(day)
        end = regular_end_from_exception(day, exception)
        days[day] = {'day': day, 'exception': exception, 'working': bool(end), 'events': [], 'daily': [],
                     'shortened': end.time() if end and end.time() < END else None}
    return days


def calendar_data(access, filters, *, first, last, today, gantt=False):
    order_query, tasks, assignments = calendar_scope(access, filters)
    management = access.allows('analytics')
    orders = list(order_query)
    if gantt:
        schedule = _schedule_rows(orders, tasks, filters, detailed=bool(filters.get('order')))
        def decorate(rows, order):
            for row in rows:
                _row_dates(row, first, last, today)
                row['order_id'], row['editable'] = order.pk, order.status in (
                    order.Status.PREPARATION, order.Status.RELEASED, order.Status.PRODUCTION,
                )
                decorate(row.get('children', ()), order)

        rows = [dict(row, children=children) for _, row, children in schedule]
        for (order, _, _), row in zip(schedule, rows):
            decorate([row], order)
        if not filters.get('order'):
            rows = [row for (order, _, _), row in zip(schedule, rows) if row['bars'] or (
                order.status != order.Status.SHIPPED
                and not any(row[key] for key in ('start', 'end', 'actual_start', 'actual_end', 'shipping', 'shipped'))
            )]
        return {'rows': rows, 'columns': _gantt_columns(first, last), 'day_count': (last - first).days + 1,
                'today_offset': (today - first).days * 100 / ((last - first).days + 1) if first <= today <= last else None}

    days = _calendar_days(first, last)

    def add(day, label, url='', tone='body-secondary'):
        if day in days:
            days[day]['events'].append({'label': label, 'url': url, 'tone': tone})

    def markers(row, *, order=False):
        for field, label, style in (
            ('start', 'Начало по плану', 'primary'), ('end', 'Окончание по плану', 'primary'),
            ('actual_start', 'Фактическое начало', 'info'), ('actual_end', 'Фактическое окончание', 'info'),
            ('shipping', 'План отгрузки', 'warning'), ('shipped', 'Фактическая отгрузка', 'success'),
        ):
            day = row.get(field)
            late = (field == 'end' and day and day < today and not row['actual_end']) or (
                field == 'shipping' and day and day < today and not row.get('shipped')
            )
            add(day, f'{label} · {row["label"]}' + (' · просрочено' if late else ''), row['url'],
                'danger' if late else style)
            if late:
                add(today, f'Просрочено · {label.lower()} · {row["label"]}', row['url'], 'danger')
        if order:
            record = row['record']
            add(local_date(record.created_at), f'Создан заказ · {row["label"]}', row['url'])
            add(local_date(record.released_at), f'Производство разрешено · {row["label"]}', row['url'], 'info')
            add(local_date(record.stored_at), f'Принят на склад · {row["label"]}', row['url'], 'success')

    if management:
        schedule = _schedule_rows(orders, tasks, filters, detailed=True)
        def mark_children(items, order_label):
            for item in items:
                markers(dict(item, label=f'{order_label} · {item["label"]}'))
                mark_children(item.get('children', ()), order_label)

        for order, row, children in schedule:
            markers(dict(row, record=order), order=True)
            mark_children(children, row['label'])
        inspections = Inspection.objects.filter(order__in=order_query).select_related('order__warehouse_order')
        for inspection in inspections.filter(submitted_at__date__range=(first, last)):
            add(local_date(inspection.submitted_at), f'Передан в ОТК · {_number(inspection.order)}',
                order_url(inspection.order_id, 'overview'), 'info')
        for inspection in inspections.filter(decided_at__date__range=(first, last)):
            add(local_date(inspection.decided_at), f'Решение ОТК · {_number(inspection.order)}',
                order_url(inspection.order_id, 'overview'), 'info')
    else:
        shipping_ids = set(access.filter_orders(order_query, category='shipping').values_list('pk', flat=True))
        calendar_ids = set(access.filter_orders(order_query, category='calendar_orders').values_list('pk', flat=True))
        for order in orders:
            if order.pk in calendar_ids:
                add(local_date(order.created_at), f'Создан заказ · {_number(order)}', order_url(order.pk))
            if order.pk in shipping_ids:
                markers(dict(label=_number(order), url=order_url(order.pk), shipping=order.planned_shipping,
                             shipped=local_date(order.shipped_at)))

    for day, rows in daily_rows(assignments, {day: row['working'] for day, row in days.items()}).items():
        for row in rows:
            assignment = row['assignment']
            task = assignment.task
            row.update(url=_task_link(task, management), person=employee_name(assignment.member.user),
                       label=f'{_number(task.order)} · Задание № {task.pk} · {task.area.name}')
        days[day]['daily'] = rows
    begin, finish = at(first, time.min), at(last + timedelta(days=1), time.min)
    links = ShiftAssignment.objects.filter(
        assignment__in=assignments, shift__kind=TimeKind.WEEKEND,
        shift__start__gte=begin, shift__start__lt=finish,
    ).select_related('shift__user', 'assignment__task__order__warehouse_order')
    for link in links.order_by('shift__start', 'shift_id', 'assignment_id'):
        shift, task = link.shift, link.assignment.task
        add(local_date(shift.start),
            f'Выходная смена {local(shift.start):%H:%M}–{local(shift.end):%H:%M} · '
            f'{employee_name(shift.user)} · {_number(task.order)} · Задание № {task.pk}', _task_link(task, management),
            'info')
    if management or access.can_view_workspace():
        overtime = ExtraShift.objects.filter(kind=TimeKind.OVERTIME, start__gte=begin, start__lt=finish)
        if not management:
            overtime = overtime.filter(user_id=access.user_id)
        if filters.get('employee'):
            overtime = overtime.filter(user_id=filters['employee'])
        intervals = WorkInterval.objects.filter(assignment__in=assignments, shift__in=overtime)
        if any(filters.get(key) for key in ('order', 'area', 'equipment', 'status')):
            overtime = overtime.filter(pk__in=intervals.order_by().values('shift_id'))
        related_tasks = {}
        for interval in intervals.select_related('assignment__task').order_by('start', 'pk'):
            related_tasks.setdefault(interval.shift_id, interval.assignment.task)
        for shift in overtime.select_related('user').order_by('start', 'pk'):
            task = related_tasks.get(shift.pk)
            add(local_date(shift.start),
                f'Переработка {local(shift.start):%H:%M}–{local(shift.end):%H:%M} · {employee_name(shift.user)}',
                _task_link(task, management) if task else '', 'info')
    return {'days': list(days.values())}


def _gantt_columns(first, last):
    count = (last - first).days + 1
    step = 1 if count <= 31 else 7
    return [{'label': first + timedelta(days=i), 'size': min(step, count - i) * 100 / count}
            for i in range(0, count, step)]

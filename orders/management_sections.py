from collections import defaultdict
from datetime import time as clock_time, timedelta

from django.core.paginator import Paginator
from django.db.models import Exists, F, Min, OuterRef, Prefetch, Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from orders.management_forms import ManagementForm, calendar_day, select, string
from orders.management_queries import employee_name, object_id, order_assignments, position_name, task_name
from orders.models import (
    DailyAssignment, ExternalProcessing, Inspection, InspectionResult, OrderEvent, OrderPosition, ProductionOrder,
    ResultCorrection, ShiftAssignment, TaskItem, TimeKind, WorkInterval, WorkResult, WorkTask,
)
from orders.services.access import active_employments, internal_links, internal_remaining
from orders.services.external import external_items
from orders.services.inspection import inspection_blockers, order_inspections
from orders.services.readiness import order_readiness
from orders.services.schedule import at
from orders.services.team import employee_area_pairs, team_history
from orders.services.work_time import grouped_order_time


STATUS = ProductionOrder.Status
WORK_STATES = (STATUS.RELEASED, STATUS.PRODUCTION)


def _page(request, rows, param='page'):
    return Paginator(rows, 25).get_page(request.GET.get(param))


def _filters(request, fields, initial=None):
    selected = request.GET.copy()
    for name, value in (initial or {}).items():
        selected.setdefault(name, value.isoformat())
    return ManagementForm(selected, fields, initial=initial, strict=False)


def _choice(label, rows, *, coerce=int):
    return select(label, rows, required=False, empty='Все', coerce=coerce)


def _valid_data(form):
    return {name: value for name, value in form.cleaned_data.items() if value is not None} if form.is_valid() else {}


def _times(totals):
    return [(label, duration(totals.get(key, timedelta()))) for key, label in TimeKind.choices]


def duration(value):
    minutes = int(value.total_seconds()) // 60
    return f'{minutes // 60} ч {minutes % 60:02d} мин'


def _task_rows(request, access, order, rights, readiness, *, rework=False):
    items = TaskItem.objects.select_related('operation__position__requirement', 'operation__external_processing').annotate(
        remaining_internal=Exists(internal_remaining().filter(pk=OuterRef('pk'))),
    ).order_by('pk')
    tasks = access.filter_tasks(order.pk).select_related('area', 'assembly', 'rework')
    if rework or 'tasks' in rights:
        tasks = tasks.filter(is_rework=rework)
    if 'task' in request.GET:
        tasks = tasks.filter(pk=object_id(request.GET['task']))
    if rework and request.GET.get('state_open') == '1':
        tasks = tasks.exclude(status=WorkTask.Status.COMPLETED)
    assignments = order_assignments(order)
    tasks = tasks.annotate(has_assignments=Exists(assignments.filter(task_id=OuterRef('pk'))))
    team_skills = set()
    if 'tasks' in rights:
        members = order.members.filter(joined_at__lte=timezone.now(), left_at=None)
        team_skills = employee_area_pairs(members.values('user_id'))
    if 'tasks' not in rights:
        assignments = assignments.filter(member__user_id=access.user_id)
    area_options = tasks.order_by('area__name', 'area_id').values_list('area_id', 'area__name').distinct()
    nodes = order.positions.filter(pk__in=tasks.values('assembly_id')).order_by('display_order', 'pk')
    employees = {row.member.user_id: employee_name(row.member.user) for row in assignments} if 'tasks' in rights else {}
    fields = {'area': _choice('Участок', area_options),
              'assembly': _choice('Узел', [(0, 'Без узла'), *((row.pk, position_name(row)) for row in nodes)]),
              'state': _choice('Состояние', WorkTask.Status.choices, coerce=string),
              'day': calendar_day('Дата плана или выполнения', required=False)}
    if not rework:
        fields['ready'] = _choice('Готовность к следующей операции',
                                  [('yes', 'Есть готовые позиции'), ('no', 'Нет готовых позиций')], coerce=string)
    if employees:
        fields['employee'] = _choice('Сотрудник', employees.items())
    filters = _filters(request, fields)
    data = _valid_data(filters)
    if filters.errors:
        tasks = tasks.none()
    if 'area' in data:
        tasks = tasks.filter(area_id=data['area'])
    if 'assembly' in data:
        tasks = tasks.filter(assembly_id=data['assembly'] or None)
    if 'state' in data:
        tasks = tasks.filter(status=data['state'])
    if 'employee' in data:
        tasks = tasks.filter(pk__in=assignments.filter(member__user_id=data['employee']).values('task_id'))
    if 'day' in data:
        day = data['day']
        on_date = assignments
        if 'employee' in data:
            on_date = on_date.filter(member__user_id=data['employee'])
        visible_assignments = on_date.filter(task_id=OuterRef('pk'))
        tasks = tasks.filter(
            Exists(visible_assignments.filter(days__date=day)) |
            Exists(visible_assignments.filter(finished_at__date=day)) |
            Exists(WorkResult.objects.filter(reported_by__in=on_date, item__task_id=OuterRef('pk'), reported_at__date=day)),
        )
    tasks = tasks.prefetch_related(
        Prefetch('items', queryset=items), Prefetch('assignments', queryset=assignments, to_attr='visible_assignments'),
    ).order_by('area__name', 'area_id', 'assembly__display_order', 'assembly_id', 'pk')
    if readiness is None and 'readiness' in rights and tasks.exists() and not rework:
        readiness = order_readiness(actor=request.user, order_id=order.pk)
    available_to_me = (set(access.filter_available_tasks(order.pk, readiness=readiness).values_list('pk', flat=True))
                       if 'tasks' not in rights else set())
    rows = []
    for task in tasks:
        task_items = list(task.items.all())
        remaining = [item for item in task_items if item.remaining_internal]
        ready = any(
            item.operation_id and readiness and
            (readiness.operations[item.operation_id].preauthorized_total or 0) > item.completed_quantity
            for item in remaining
        )
        if 'ready' in data and (data['ready'] == 'yes') != ready:
            continue
        eligible = task.status != WorkTask.Status.COMPLETED and bool(remaining)
        open_queue = not task.is_rework and (task.shared_queue or not task.has_assignments)
        reason = _task_reason(order, rights, task, ready, eligible, available_to_me, open_queue, team_skills)
        rows.append({
            'task': task, 'ready': ready, 'eligible': eligible, 'reason': reason, 'open_queue': open_queue,
            'planned': sum(item.planned_quantity for item in task_items),
            'done': sum(item.completed_quantity for item in task_items),
        })
    page = _page(request, rows)
    totals = {}
    if rights & {'own_time', 'personal_time'}:
        totals = grouped_order_time(actor=request.user, order_id=order.pk, task_ids=[row['task'].pk for row in page])
    for row in page:
        row['times'] = _times(totals.get(row['task'].pk, {})) if rights & {'own_time', 'personal_time'} else []
    task_rows = page.object_list
    page.object_list = [row['task'] for row in task_rows]
    return {'filters': filters, 'page': page, 'task_rows': task_rows,
            'work_released': order.status in WORK_STATES and bool(order.released_at and order.released_by_id)}


def _task_reason(order, rights, task, ready, eligible, available_to_me, open_queue, team_skills):
    if task.status == WorkTask.Status.COMPLETED:
        return 'Работа завершена'
    if order.status == STATUS.PREPARATION or not order.released_at or not order.released_by_id:
        return 'Производство заказа ещё не разрешено'
    if order.status not in WORK_STATES:
        return 'Производственные работы закрыты на текущем этапе заказа'
    if not eligible:
        return 'Нет оставшихся внутренних позиций'
    if task.permission == WorkTask.Permission.BLOCKED:
        return 'Руководитель ещё не разрешил работу'
    if task.permission == WorkTask.Permission.WHEN_READY and not ready:
        return 'Ожидает готовности состава или операций'
    if 'tasks' not in rights:
        return '' if task.pk in available_to_me else 'Задание сейчас недоступно сотруднику'
    if open_queue:
        if not any(area_id == task.area_id for _, area_id in team_skills):
            return 'В команде нет действующих сотрудников участка'
    elif not any(a.enabled and a.member.left_at is None and (a.member.user_id, task.area_id) in team_skills
                 for a in task.visible_assignments):
        return 'Нет действующих исполнителей'
    return ''


def tasks(request, access, order, rights, readiness):
    return _task_rows(request, access, order, rights, readiness)


def reworks(request, access, order, rights, readiness):
    return _task_rows(request, access, order, rights, readiness, rework=True)


def team(request, access, order, rights, readiness):
    members = team_history(actor=request.user, order_id=order.pk).order_by(
        'user__last_name', 'user__first_name', '-joined_at', 'pk',
    )
    users = members.values('user_id')
    employment = active_employments().filter(user_id__in=users)
    positions = defaultdict(set)
    for user_id, name in employment.exclude(positions=None).values_list('user_id', 'positions__name'):
        positions[user_id].add(name)
    user_areas = defaultdict(dict)
    for user_id, area_id, name in employment.filter(positions__area_links__in=internal_links()).values_list(
        'user_id', 'positions__area_links__area_id', 'positions__area_links__area__name',
    ):
        user_areas[user_id][area_id] = name
    areas = {pk: name for values in user_areas.values() for pk, name in values.items()}
    filters = _filters(request, {'area': _choice('Производственный участок', sorted(areas.items(), key=lambda row: row[1]))})
    data = _valid_data(filters)
    if filters.errors:
        members = members.none()
    elif 'area' in data:
        members = members.filter(user_id__in=[pk for pk, values in user_areas.items() if data['area'] in values])
    assignments = order_assignments(order).select_related('member')
    members = members.prefetch_related(Prefetch('assignments', queryset=assignments, to_attr='task_assignments'))
    page = _page(request, members)
    active = {}
    if 'personal_time' in rights:
        active = {row.user_id: row for row in _active_intervals(
            WorkInterval.objects.filter(user_id__in=[member.user_id for member in page],
                                        assignment__task__order__in=access.filter_orders(category='personal_time')),
        ).select_related('assignment__task__area', 'assignment__task__order__warehouse_order')}
    rows = [{'member': member, 'positions': sorted(positions[member.user_id]),
             'areas': sorted(user_areas[member.user_id].values()),
             'active': active.get(member.user_id) if member.left_at is None else None} for member in page]
    return {'page': page, 'rows': rows, 'filters': filters, 'area_settings': access.allows('manage_area_positions')}


def planning(request, access, order, rights, readiness):
    today = timezone.localdate()
    filters = _filters(request, {'day': calendar_day(required=False)}, {'day': today})
    data = _valid_data(filters)
    day = data.get('day', today)
    end = at(day + timedelta(days=1), clock_time.min)
    assignments = order_assignments(order)
    as_of = DailyAssignment.objects.filter(assignment_id=OuterRef('pk'), date__lt=day)
    plans = DailyAssignment.objects.filter(assignment_id=OuterRef('pk'), date=day)
    results = WorkResult.objects.filter(reported_by_id=OuterRef('pk'), reported_at__date=day)
    corrections = ResultCorrection.objects.filter(result_id=OuterRef('pk'), created_at__lt=end).order_by('-pk')
    positive = results.annotate(effective=Coalesce(corrections.values('quantity')[:1], F('quantity'))).filter(effective__gt=0)
    rows = assignments.annotate(
        planned=Exists(plans), carried=Exists(as_of), reported=Exists(positive),
        worked=Exists(WorkInterval.objects.filter(assignment_id=OuterRef('pk'), start__date=day)),
    ).filter(
        Q(planned=True) | Q(reported=True) | Q(worked=True) | Q(finished_at__date=day)
        | Q(carried=True, finished_at__gte=end)
        | Q(carried=True, enabled=True, member__left_at=None, finished_at__isnull=True,
            task__status__in=(WorkTask.Status.PENDING, WorkTask.Status.STARTED)),
    )
    stages = order.stages.select_related('area', 'assembly', 'operation__position').order_by('pk')
    if 'stage' in request.GET:
        stages = stages.filter(pk=object_id(request.GET['stage']))
    page = _page(request, rows if not filters.errors else rows.none())
    for row in page:
        row.completed_by_date = row.finished_at is not None and row.finished_at < end
    return {'filters': filters, 'day': day, 'daily_page': page,
            'stage_page': _page(request, stages, 'stage_page')}


def _active_intervals(intervals):
    return intervals.filter(end=None).filter(Q(limit=None) | Q(limit__gt=timezone.now()))


def time(request, access, order, rights, readiness):
    intervals = access.filter_intervals(order.pk).select_related(
        'user', 'assignment__task__area', 'assignment__task__assembly',
    ).order_by('-start', '-pk')
    assignments = order_assignments(order)
    employees = {row.member.user_id: employee_name(row.member.user) for row in assignments}
    task_options = {row.task_id: task_name(row.task) for row in assignments}
    filters = _filters(request, {'employee': _choice('Сотрудник', employees.items()),
                                 'task': _choice('Задание', task_options.items())})
    data = _valid_data(filters)
    if filters.errors:
        intervals = intervals.none()
        assignments = assignments.none()
    if 'employee' in data:
        intervals = intervals.filter(user_id=data['employee'])
        assignments = assignments.filter(member__user_id=data['employee'])
    if 'task' in data:
        intervals = intervals.filter(assignment__task_id=data['task'])
        assignments = assignments.filter(task_id=data['task'])
    page = _page(request, intervals.prefetch_related('corrections__author'))
    groups = assignments.order_by().values('task_id', 'member__user_id').annotate(first=Min('pk')).values('first')
    summary_page = _page(request, assignments.filter(pk__in=groups), 'summary_page')
    totals = grouped_order_time(actor=request.user, order_id=order.pk, by_employee=True,
                                task_ids={row.task_id for row in summary_page})
    shifts = ShiftAssignment.objects.filter(assignment__task__order=order, shift__kind=TimeKind.WEEKEND).select_related(
        'shift__user', 'assignment__task__area', 'assignment__task__assembly',
    ).order_by('-shift__start', 'shift_id', 'pk')
    return {'filters': filters, 'page': page, 'active': _active_intervals(intervals),
            'summary_page': summary_page,
            'summaries': [(row, _times(totals.get((row.task_id, row.member.user_id), {}))) for row in summary_page],
            'shift_page': _page(request, shifts, 'shift_page')}


def external(request, access, order, rights, readiness):
    states = ExternalProcessing.Status
    base = TaskItem.objects.filter(
        task__order=order, task__is_rework=False, operation__area__code__in=('turning', 'milling'),
    ).select_related(
        'task', 'operation__position', 'operation__area', 'operation__external_processing__sent_by',
        'operation__external_processing__returned_by',
    ).order_by('operation__area__name', 'operation__position__display_order', 'pk')
    eligible = {target: set(external_items(order, target).values_list('pk', flat=True)) for target in states.values}
    page = _page(request, base.filter(operation_id=object_id(request.GET['operation']))
                 if 'operation' in request.GET else base)
    rows = []
    for item in page:
        processing = getattr(item.operation, 'external_processing', None)
        target = (states.PLANNED if not processing else
                  {states.PLANNED: states.SENT, states.SENT: states.RETURNED}.get(processing.status))
        reason = ''
        if 'external_processing' not in rights:
            reason = 'Изменения закрыты на текущем этапе заказа'
        elif not target:
            reason = 'Возврат зарегистрирован'
        elif target == states.SENT and order.status not in WORK_STATES:
            reason = 'Сначала разрешите производство заказа'
        elif target == states.RETURNED and order.status != STATUS.PRODUCTION:
            reason = 'Возврат возможен в производстве'
        elif item.pk not in eligible[target]:
            reason = ('Есть внутреннее выполнение, учтённое время или начата работа по заданию'
                      if target == states.PLANNED else 'Текущее состояние операции не допускает переход')
        rows.append({'item': item, 'processing': processing, 'target': target if not reason else None, 'reason': reason})
    events = OrderEvent.objects.filter(order=order, action='external_processing').select_related('author').order_by('-pk')
    event_page = _page(request, events, 'events_page')
    ids = [event.after.get('operation') for event in event_page]
    operations = {row.operation_id: row.operation for row in base.filter(operation_id__in=ids)}
    return {'page': page, 'rows': rows, 'event_page': event_page,
            'history': [(event, operations.get(event.after.get('operation'))) for event in event_page]}


def inspection(request, access, order, rights, readiness, labels):
    attempts = order_inspections(actor=request.user, order_id=order.pk).select_related(
        'submitted_by', 'started_by', 'inspector',
    ).prefetch_related('results__resolution__confirmed_by', 'results__reworks__task', 'resolutions__confirmed_by').order_by('-number')
    page = _page(request, attempts)
    blockers = (inspection_blockers(actor=request.user, order_id=order.pk) if 'submit_inspection' in rights else ())
    if not blockers and order.status != STATUS.PRODUCTION and 'manage_team' in rights:
        blockers = ['not_in_production']
    verdicts = dict(InspectionResult.Verdict.choices)
    rows = []
    for attempt in page:
        draft = []
        for item in attempt.checklist_snapshot or []:
            result = attempt.draft_results.get(str(item['id']), {})
            draft.append((item, verdicts.get(result.get('verdict')), result.get('remark')))
        rows.append((attempt, draft))
    return {'page': page, 'attempts': rows, 'blockers': [labels.get(key, key) for key in sorted(blockers)],
            'checklist_settings': access.allows('manage_checklist')}


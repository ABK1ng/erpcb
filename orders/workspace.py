from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Prefetch
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST, require_safe

from orders.models import (
    DailyAssignment, Inspection, ProductionOrder, ResultCorrection, TaskItem, TimeKind, WorkInterval, WorkTask,
)
from orders.services import OrderAccess, correct_result, finish_work, pause_task, record_result, resume_task, start_task
from orders.services.access import executable_items
from orders.services.exceptions import OrderConflict
from orders.services.readiness import order_readiness
from orders.services.results import allowed_total
from orders.services.schedule import START, at, break_end, change_overtime, local, shift_bounds, start_overtime, workday
from orders.services.work_time import own_workday_time


def _access(request):
    request.order_access = access = OrderAccess.for_user(request.user)
    if not access.can_view_workspace():
        raise PermissionDenied('Рабочее пространство доступно сотрудникам производственных участков.')
    return access


def _clock_value(value):
    return local(value).strftime('%H:%M')


def _duration_label(duration):
    seconds = int(duration.total_seconds())
    return f'{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}'


def _snapshot(access):
    now = timezone.now()
    day = local(now).date()
    regular_end, shifts = workday(access.user_id, now)
    bounds = shift_bounds(now, regular_end, shifts)
    interval, task_time, today = own_workday_time(access, now)
    shift = bounds.get('shift') if bounds else None
    overtime = shift if shift and shift.kind == TimeKind.OVERTIME else None
    weekend = [s for s in shifts if s.kind == TimeKind.WEEKEND]
    can_start_overtime = bool(regular_end and now >= regular_end and not overtime
                              and _clock_value(now) < '23:59' and access.filter_orders(category='own_tasks').exists())
    breaks = interval.breaks if interval else (bounds['breaks'] if bounds else ())
    pause = break_end(now, breaks)
    if pause:
        label = f'Перерыв до {_clock_value(pause)}'
    elif bounds:
        title = {TimeKind.REGULAR: 'Основная смена', TimeKind.OVERTIME: 'Переработка',
                 TimeKind.WEEKEND: 'Выходная смена'}[bounds['kind']]
        label = f'{title} до {_clock_value(bounds["limit"])}'
    elif regular_end and now < at(day, START):
        label = 'Основная смена ещё не началась'
    elif regular_end:
        label = 'Основная смена завершена'
    elif weekend:
        label = 'Сейчас вне назначенной смены'
    else:
        label = 'Нерабочий день. Смена не назначена'
    return {
        'active_task': interval.task_id if interval else None, 'active_revision': interval.order_revision if interval else None,
        'current_time': _duration_label(task_time),
        'total_time': _duration_label(sum(today.values(), timedelta())),
        'times': {kind: _duration_label(value) for kind, value in today.items()}, 'label': label,
        'day': day.isoformat(), 'shift_kind': bounds['kind'] if bounds else '',
        'shift_id': shift.pk if shift else None, 'shift_end': _clock_value(bounds['limit']) if bounds else '',
        'can_start_overtime': can_start_overtime,
    }, day, weekend, overtime, bool(regular_end)


def _unavailable(task, rows, permitted, snapshot, weekend_ids):
    if task.order.status not in (ProductionOrder.Status.RELEASED, ProductionOrder.Status.PRODUCTION):
        return 'Заказ ещё не разрешён к производству.' if task.order.status == ProductionOrder.Status.PREPARATION else 'Работы по заказу закрыты.'
    if not any(row['internal'] and row['remaining'] for row in rows):
        return 'Нет незавершённых внутренних операций.'
    if task.permission == WorkTask.Permission.BLOCKED:
        return 'Ожидается разрешение руководителя.'
    if task.pk not in permitted:
        return 'Пока нет готового объёма для выполнения.'
    if not snapshot['shift_kind']:
        return 'Сейчас нет действующей смены.'
    if snapshot['shift_kind'] == TimeKind.WEEKEND and task.pk not in weekend_ids:
        return 'Задание не назначено на текущую выходную смену.'
    return ''


def _context(actor, access):
    snapshot, day, weekend, overtime, working_day = _snapshot(access)
    orders = list(access.filter_orders(category='own_tasks').select_related('warehouse_order').annotate(
        has_inspection=Exists(Inspection.objects.filter(order_id=OuterRef('pk'))),
    ).order_by('warehouse_order__number', 'pk'))
    orders_by_id = {order.pk: order for order in orders}
    plans = DailyAssignment.objects.filter(assignment_id=OuterRef('pk'))
    plans = plans.filter(date__lte=day) if working_day else plans.filter(date=day)
    assignments = {a.task_id: a for a in access.own_assignments().filter(task__order_id__in=orders_by_id).annotate(
        started=Exists(WorkInterval.objects.filter(assignment_id=OuterRef('pk'), user_id=access.user_id)),
        daily=Exists(plans),
    )}
    readiness, permitted = {}, set()
    for order in orders:
        if order.tasks.filter(permission=WorkTask.Permission.WHEN_READY).exists():
            readiness[order.pk] = order_readiness(actor=actor, order_id=order.pk)
        permitted.update(access.filter_available_tasks(order.pk, readiness=readiness.get(order.pk)).values_list('pk', flat=True))
    task_ids = permitted | assignments.keys()
    items = TaskItem.objects.select_related('operation__position__requirement').annotate(
        internal=Exists(executable_items().filter(pk=OuterRef('pk'))),
    ).order_by('pk')
    tasks = WorkTask.objects.filter(pk__in=task_ids).select_related('assembly', 'area').prefetch_related(
        Prefetch('items', queryset=items),
    ).order_by('order__warehouse_order__number', 'pk')
    weekend_assignments = {shift.pk: set(shift.assignments.filter(pk__in=access.own_assignments()).values_list('task_id', flat=True))
                           for shift in weekend}
    weekend_ids = weekend_assignments.get(snapshot['shift_id'], set())
    today_ids = set().union(*weekend_assignments.values()) if weekend else set()
    sections = {name: [] for name in ('today', 'available', 'paused', 'completed')}
    current = None
    for task in tasks:
        task.order = orders_by_id[task.order_id]
        assignment = assignments.get(task.pk)
        rows = []
        active = task.pk == snapshot['active_task']
        for item in task.items.all():
            item.task = task
            available = allowed_total(item, readiness=readiness.get(task.order_id)) if item.internal else 0
            rows.append({'item': item, 'internal': item.internal, 'remaining': item.planned_quantity - item.completed_quantity,
                         'available': max(0, available - item.completed_quantity)})
        reason = _unavailable(task, rows, permitted, snapshot, weekend_ids)
        paused = assignment and assignment.started and not assignment.finished_at and task.status != WorkTask.Status.COMPLETED
        section = ('completed' if assignment and assignment.finished_at else 'paused' if paused else
                   'today' if task.pk in today_ids or (assignment and assignment.daily) else 'available')
        can_finish = (paused and task.order.status in (ProductionOrder.Status.RELEASED, ProductionOrder.Status.PRODUCTION)
                      and task.permission != WorkTask.Permission.BLOCKED)
        row = {'task': task, 'rows': rows, 'active': active, 'personal': assignment is not None,
               'reason': '' if active else reason,
               'action': 'resume' if paused else 'start', 'can_finish': can_finish,
               'weekend': [shift for shift in weekend if task.pk in weekend_assignments[shift.pk]],
               'planned': sum(r['item'].planned_quantity for r in rows),
               'done': sum(r['item'].completed_quantity for r in rows)}
        if active:
            current = row
        else:
            sections[section].append(row)
    results = access.own_results().filter(item__task__order_id__in=orders_by_id).select_related(
        'item__operation__position', 'item__task',
    ).prefetch_related(
        Prefetch('corrections', queryset=ResultCorrection.objects.order_by('pk')),
    ).order_by('-reported_at', '-pk')
    history = []
    for result in results:
        order = orders_by_id[result.item.task.order_id]
        corrections = list(result.corrections.all())
        history.append({'result': result, 'order': order, 'corrections': corrections,
                        'quantity': corrections[-1].quantity if corrections else result.quantity,
                        'can_correct': order.status == ProductionOrder.Status.PRODUCTION and not order.has_inspection})
    return {'snapshot': snapshot, 'current': current, 'orders': orders, 'history': history,
            'overtime': overtime, 'weekend': weekend, **sections}


@login_required
@never_cache
@require_safe
def workspace(request):
    access = _access(request)
    template = '_workspace' if request.headers.get('X-Orders-Fragment') == 'workspace' else 'workspace'
    try:
        context = _context(request.user, access)
    except OrderConflict as exc:
        return render(request, 'orders/error.html', {'message': exc.messages[0]}, status=409)
    return render(request, f'orders/{template}.html', context)


@login_required
@never_cache
@require_safe
def workspace_time(request):
    return JsonResponse(_snapshot(_access(request))[0])


def _integer(minimum=1):
    return forms.IntegerField(min_value=minimum, max_value=2 ** 63 - 1)


class TaskCommand(forms.Form):
    order_id = _integer()
    expected_revision = _integer()
    task_id = _integer()


class ResultCommand(TaskCommand):
    item_id = _integer()
    quantity = _integer()
    joint_id = forms.UUIDField(required=False)


class CorrectionCommand(forms.Form):
    order_id = _integer()
    expected_revision = _integer()
    result_id = _integer()
    quantity = _integer(0)
    reason = forms.CharField(max_length=1000)


class OvertimeCommand(forms.Form):
    end = forms.TimeField(input_formats=['%H:%M'])


class ExtendOvertimeCommand(OvertimeCommand):
    shift_id = _integer()


class StopOvertimeCommand(forms.Form):
    shift_id = _integer()


COMMANDS = {
    'start': (TaskCommand, start_task, 'Работа начата.'),
    'resume': (TaskCommand, resume_task, 'Работа продолжена.'),
    'pause': (TaskCommand, pause_task, 'Работа приостановлена.'),
    'finish': (TaskCommand, finish_work, 'Ваша работа завершена.'),
    'result': (ResultCommand, record_result, 'Выпуск зарегистрирован.'),
    'correct': (CorrectionCommand, correct_result, 'Исправление сохранено.'),
    'overtime-start': (OvertimeCommand, start_overtime, 'Переработка начата.'),
    'overtime-extend': (ExtendOvertimeCommand, change_overtime, 'Переработка продлена.'),
    'overtime-stop': (StopOvertimeCommand, change_overtime, 'Переработка завершена.'),
}


@login_required
@never_cache
@require_POST
def workspace_action(request, action):
    access = _access(request)
    if action not in COMMANDS:
        raise Http404
    form_class, command, success = COMMANDS[action]
    data = request.POST.copy()
    if action == 'result' and 'remaining' in data:
        data['quantity'] = data['remaining']
    form = form_class(data)
    status = 422
    if form.is_valid():
        values = form.cleaned_data
        try:
            if 'order_id' in values:
                access.require('own_tasks', values['order_id'])
            command(actor=request.user, **values, **({'own_only': True} if action == 'correct' else {}))
        except PermissionDenied as exc:
            message = str(exc) or 'Действие недоступно.'
            status = 403
        except ValidationError as exc:
            message = ' '.join(exc.messages)
            status = 409 if isinstance(exc, OrderConflict) else 422
        else:
            status, message = 200, success
    else:
        message = ' '.join(msg for errors in form.errors.values() for msg in errors)
    if request.headers.get('X-Orders-Fragment') == 'workspace':
        return JsonResponse({'message': message}, status=status)
    if status == 200:
        messages.success(request, message)
        return redirect('orders:workspace')
    return render(request, 'orders/error.html', {'message': message}, status=status)

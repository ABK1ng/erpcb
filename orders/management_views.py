import re

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from custom_user.models import Position
from equipment.models import ProductionArea
from orders.management_forms import ManagementForm, calendar_day, clock, note, select, string, timestamp, toggle
from orders.management_queries import employee_name, order_assignments, order_remarks, position_name, task_name
from orders.models import (
    AreaPosition, ChecklistItem, Inspection, InspectionResult, OrderPosition, ProductionOrder, ReworkDetail, WorkTask,
)
from orders.services import OrderAccess
from orders.services.access import internal_remaining
from orders.services.components import allocate_component, component_allocation_status
from orders.services.daily import plan_daily
from orders.services.execution import authorize_tasks
from orders.services.external import external_items, plan_external, return_external, send_external
from orders.services.inspection import (
    add_inspection_remark, confirm_inspection_remark, finish_inspection, inspection_checklist,
    record_inspection_result, save_checklist_item, start_inspection, submit_inspection,
)
from orders.services.rework import create_rework
from orders.services.schedule import assign_weekend
from orders.services.team import (
    add_members, assign_tasks, available_employees, configure_area_position, remove_members, set_task_queue, team_members,
)
from orders.services.work_time import correct_time, record_rework_time
from orders.views import _access, _form_errors, _form_response, _orders, command_success


def _task_options(order, *, unfinished=True, main_only=False):
    tasks = order.tasks.select_related('area', 'assembly').order_by('area__name', 'assembly__display_order', 'pk')
    if unfinished:
        tasks = tasks.filter(pk__in=internal_remaining().values('task_id')).exclude(status=WorkTask.Status.COMPLETED)
    if main_only:
        tasks = tasks.filter(is_rework=False)
    return [(task.pk, task_name(task)) for task in tasks]


def _member_options(actor, order, *, users=False):
    return [(member.user_id if users else member.pk, employee_name(member.user))
            for member in team_members(actor=actor, order_id=order.pk).order_by('user__last_name', 'user__first_name')]


def _assignment_options(order, *, rework=False):
    rows = order.tasks.filter(is_rework=True).values('pk') if rework else order.tasks.values('pk')
    assignments = order_assignments(order).filter(task_id__in=rows)
    if not rework:
        # Назначение можно убрать из ежедневного плана и после завершения работы.
        assignments = assignments.filter(Q(enabled=True, member__left_at=None) | Q(days__isnull=False)).distinct()
    return [(row.pk, f'{employee_name(row.member.user)} · {task_name(row.task)}') for row in assignments]


def _add(actor, order):
    return {'user_ids': select('Сотрудники', [(u.pk, employee_name(u)) for u in available_employees(
        actor=actor, order_id=order.pk,
    ).order_by('last_name', 'first_name', 'pk')], multiple=True)}


def _remove(actor, order):
    return {'member_ids': select('Исключить из команды', _member_options(actor, order), multiple=True)}


def _task_fields(actor, order):
    return {'task_ids': select('Задания', _task_options(order), multiple=True)}


def _assign(actor, order):
    return {**_task_fields(actor, order), 'member_ids': select('Исполнители', _member_options(actor, order), multiple=True)}


def _authorize(actor, order):
    permission = select('Допуск', WorkTask.Permission.choices, coerce=string)
    permission.help_text = ('Разрешение руководителя допускает работу при неполной комплектации. '
                            'Предварительное разрешение действует после достижения готовности.')
    return {**_task_fields(actor, order), 'permission': permission}


def _daily(actor, order):
    return {'day': calendar_day(), 'assignment_ids': select(
        'Назначения сотрудников', _assignment_options(order), multiple=True,
    ), 'planned': select('Действие', [(1, 'Включить в план'), (0, 'Убрать из плана')], coerce=lambda value: value == '1')}


def _weekend(actor, order):
    return {'day': calendar_day('Нерабочий день'), 'start': clock('Начало смены'), 'end': clock('Конец смены'),
            'user_ids': select('Сотрудники', [(pk, name) for pk, name in _member_options(actor, order, users=True)
                                             if pk != actor.pk], multiple=True), **_task_fields(actor, order)}


def _correct_time(actor, order):
    rows = OrderAccess.for_user(actor).filter_intervals(order.pk).filter(end__isnull=False).select_related(
        'user', 'assignment__task__area', 'assignment__task__assembly',
    ).order_by('-start', '-pk')
    return {'interval_id': select('Интервал', [
        (row.pk, f'{employee_name(row.user)} · {timezone.localtime(row.start):%d.%m.%Y %H:%M} · '
                 f'{task_name(row.assignment.task)}') for row in rows
    ]), **_time_fields()}


def _time_fields():
    return {'start': timestamp('Начало'), 'end': timestamp('Окончание'), 'reason': note('Причина'),
            'approximate': toggle('Приблизительное время')}


def _manual_time(actor, order):
    return {'assignment_id': select('Назначение на доработку', _assignment_options(order, rework=True)), **_time_fields()}


def _rework(actor, order):
    areas = ProductionArea.objects.filter(is_active=True).exclude(code='outsourcing').order_by('name')
    units = order.positions.filter(kind=OrderPosition.Kind.ASSEMBLY).order_by('display_order', 'pk')
    remarks = order_remarks(order).filter(inspection__status=Inspection.Status.RETURNED, resolution__isnull=True)
    return {
        'reason': select('Причина', ReworkDetail.Reason.choices, coerce=string), 'description': note('Описание'),
        'explanation': note('Пояснение причины', required=False),
        'area_id': select('Участок', [(row.pk, row.name) for row in areas]),
        'assembly_id': select('Узел', [(row.pk, position_name(row)) for row in units], required=False, empty='Без узла'),
        'original_id': select('Исходное задание', _task_options(order, unfinished=False, main_only=True),
                              required=False, empty='Без задания'),
        'remark_id': select('Замечание ОТК', [(row.pk, row.remark) for row in remarks], required=False, empty='Без замечания'),
        'member_ids': select('Исполнители', _member_options(actor, order), multiple=True),
        'planned_minutes': forms.IntegerField(label='План, человеко-минут', min_value=1, max_value=2147483647, required=False),
    }


def _external(target):
    def fields(actor, order):
        rows = external_items(order, target).select_related('operation__position', 'operation__area').order_by('pk')
        return {'operation_ids': select('Операции', [
            (row.operation_id, f'{position_name(row.operation.position)} · {row.operation.area.name}') for row in rows
        ], multiple=True, required=False), 'all_eligible': toggle('Все подходящие операции')}
    return fields


def _allocation(actor, order):
    status = component_allocation_status(actor=actor, order_id=order.pk)
    positions = order.positions.select_related('parent', 'requirement__goods__spec').in_bulk(
        [row[0] for row in status.requirements.values()],
    )
    goods = {position.requirement.goods_id: position.requirement.goods.name_display for position in positions.values()}
    quantity = forms.DecimalField(label='Количество для выбранной пары', min_value=0, max_digits=21,
                                  decimal_places=3, localize=True)
    quantity.help_text = 'Введите итоговое количество для пары «позиция — списание». Ноль снимает распределение.'
    return {'requirement_id': select('Позиция', [
        (pk, f'{position_name(positions[row[0]])} · {position_name(positions[row[0]].parent)}')
        for pk, row in status.requirements.items()
    ]), 'movement_id': select('Списание', [
        (pk, f'№ {pk} · {goods[goods_id]} · {amount:g}') for pk, (goods_id, amount) in status.write_offs.items()
    ]), 'quantity': quantity}


def _submit_inspection(actor, order):
    candidates = order.positions.filter(kind=OrderPosition.Kind.COMPONENT, requirement__goods=None)
    return {'confirmed_component_ids': select('Комплектующие без складской привязки, наличие которых подтверждено', [
        (row.pk, position_name(row)) for row in candidates
    ], multiple=True, required=False), 'confirmation_comment': note('Основание подтверждения наличия', required=False)}


def _inspection_fields(kind):
    def fields(actor, order):
        pending = order.inspections.filter(status=Inspection.Status.PENDING).first()
        options = [(pending.pk, f'Проверка № {pending.number}')] if pending else []
        result = {'inspection_id': select('Попытка ОТК', options)}
        if kind == 'result':
            snapshot = pending.checklist_snapshot or [] if pending else []
            result.update(
                item_id=select('Пункт', [(item['id'], item['text']) for item in snapshot]),
                verdict=select('Результат', InspectionResult.Verdict.choices, coerce=string),
                comment=note('Комментарий', required=False),
            )
        elif kind == 'remark':
            result['comment'] = note('Замечание')
        elif kind == 'confirm':
            remarks = order_remarks(order).filter(inspection__status=Inspection.Status.RETURNED, resolution__isnull=True)
            result.update(remark_id=select('Устранённое замечание', [(row.pk, row.remark) for row in remarks]),
                          comment=note('Комментарий', required=False))
        return result
    return fields


# Действие, раздел для возврата, заголовок, поля, серверная команда.
COMMANDS = {
    'team-add': ('manage_team', 'team', 'Добавить сотрудников', _add, add_members),
    'team-remove': ('manage_team', 'team', 'Исключить сотрудников', _remove, remove_members),
    'assign': ('manage_tasks', 'tasks', 'Назначить исполнителей', _assign, assign_tasks),
    'queue': ('manage_tasks', 'tasks', 'Открыть общую очередь', _task_fields, set_task_queue),
    'restrict': ('manage_tasks', 'tasks', 'Ограничить исполнителями', _assign, set_task_queue),
    'authorize': ('authorize_tasks', 'tasks', 'Изменить разрешение', _authorize, authorize_tasks),
    'daily': ('plan', 'planning', 'Изменить ежедневный план', _daily, plan_daily),
    'weekend': ('manage_tasks', 'time', 'Назначить работу в выходной', _weekend, assign_weekend),
    'time-correct': ('correct_time', 'time', 'Скорректировать время', _correct_time, correct_time),
    'rework-time': ('rework', 'rework', 'Зарегистрировать время доработки', _manual_time, record_rework_time),
    'rework': ('rework', 'rework', 'Создать доработку', _rework, create_rework),
    'external-plan': ('external_processing', 'external', 'Выбрать для сторонней обработки', _external('planned'), plan_external),
    'external-send': ('external_processing', 'external', 'Подтвердить передачу', _external('sent'), send_external),
    'external-return': ('external_processing', 'external', 'Подтвердить возврат', _external('returned'), return_external),
    'allocate': ('allocate_components', 'materials', 'Распределить комплектующие', _allocation, allocate_component),
    'inspection-submit': ('submit_inspection', 'inspection', 'Передать в ОТК', _submit_inspection, submit_inspection),
    'inspection-start': ('accept', 'inspection', 'Начать приёмку', _inspection_fields('start'), start_inspection),
    'inspection-result': ('accept', 'inspection', 'Заполнить пункт листа', _inspection_fields('result'), record_inspection_result),
    'inspection-remark': ('accept', 'inspection', 'Добавить замечание', _inspection_fields('remark'), add_inspection_remark),
    'inspection-confirm': ('accept', 'inspection', 'Подтвердить устранение', _inspection_fields('confirm'), confirm_inspection_remark),
    'inspection-accept': ('accept', 'inspection', 'Принять оборудование', _inspection_fields('finish'), finish_inspection),
    'inspection-return': ('return_to_production', 'inspection', 'Вернуть в производство', _inspection_fields('finish'), finish_inspection),
}


def _initial(request, fields):
    initial = {}
    for name, field in fields.items():
        if name not in request.GET:
            continue
        if isinstance(field, forms.MultipleChoiceField):
            choices = {str(value) for value, _ in field.choices}
            selected = set(request.GET.getlist(name))
            initial[name] = sorted(selected & choices)
            if selected - choices:
                field.help_text = 'Часть выбранных строк недоступна для этого действия. Проверьте список перед сохранением.'
        else:
            initial[name] = request.GET[name]
    return initial


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def order_command(request, pk, action):
    if action not in COMMANDS:
        raise Http404
    permission, section, title, field_builder, command = COMMANDS[action]
    access = _access(request)
    access.require(permission, pk)
    if action == 'rework-time':
        access.require('correct_time', pk)
    order = get_object_or_404(access.filter_orders(_orders()), pk=pk)
    back = reverse('orders:detail', args=[pk], query={'section': section})
    fields = field_builder(request.user, order)
    initial = {'day': timezone.localdate(), **_initial(request, fields)}
    if action == 'inspection-result' and 'item_id' in initial:
        attempt = order.inspections.filter(status=Inspection.Status.PENDING).first()
        saved = attempt.draft_results.get(initial['item_id']) if attempt else None
        if saved:
            initial.update(verdict=saved['verdict'], comment=saved['remark'])
    form = ManagementForm(request.POST if request.method == 'POST' else None, fields,
                          initial=initial, revision=order.revision)
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            data = form.cleaned_data
            revision = data.pop('revision')
            if action in ('queue', 'restrict'):
                data['shared'] = action == 'queue'
            if action in ('inspection-accept', 'inspection-return'):
                data['decision'] = Inspection.Status.ACCEPTED if action == 'inspection-accept' else Inspection.Status.RETURNED
            for name in ('operation_ids', 'confirmed_component_ids'):
                if name in data:
                    data[name] = data[name] or None
            try:
                command(actor=request.user, order_id=pk, expected_revision=revision, **data)
            except ValidationError as exc:
                status = _form_errors(form, exc)
            else:
                if action == 'daily':
                    back = reverse('orders:detail', args=[pk], query={'section': section, 'day': data['day'].isoformat()})
                return command_success(request, back, 'Изменения сохранены.')
    return _form_response(request, form, title, title, order=order, status=status, return_url=back)


@never_cache
@login_required
@require_safe
def inspection_queue(request):
    access = _access(request)
    access.require('inspection')
    rows = access.filter_orders(_orders(), category='inspection').filter(
        status=ProductionOrder.Status.INSPECTION, inspections__status=Inspection.Status.PENDING,
    ).order_by('inspections__submitted_at', 'pk')
    filters = ManagementForm(request.GET, {
        'q': forms.CharField(label='Номер заказа или оборудование', max_length=255, required=False),
    }, strict=False)
    if filters.is_valid():
        if token := re.escape(filters.cleaned_data['q']):
            rows = rows.filter(Q(warehouse_order__number__iregex=token) | Q(equipment_name__iregex=token))
    else:
        rows = rows.none()
    page = Paginator(rows, 25).get_page(request.GET.get('page'))
    return _register(request, 'Очередь ОТК', 'orders/management/inspection_queue.html',
                     {'orders': page, 'page': page, 'filters': filters, 'checklist': access.allows('manage_checklist')})


def _register(request, title, content_template, context):
    template = content_template if request.headers.get('X-Orders-Fragment') == 'catalog' else 'orders/management/register.html'
    return render(request, template, {'title': title, 'content_template': content_template, **context})


@never_cache
@login_required
@require_safe
def configuration(request, kind):
    access = _access(request)
    if kind == 'areas':
        access.require('manage_area_positions')
        return _register(request, 'Должности по участкам', 'orders/management/areas.html',
                         {'links': AreaPosition.objects.select_related('area', 'position').order_by('area__name', 'position__name')})
    if kind == 'checklist':
        access.require('manage_checklist')
        return _register(request, 'Лист проверки ОТК', 'orders/management/checklist.html',
                         {'items': inspection_checklist(actor=request.user)})
    raise Http404


@never_cache
@login_required
@require_http_methods(['GET', 'POST'])
def configure(request, kind, pk=None):
    access = _access(request)
    initial = {}
    if kind == 'areas':
        access.require('manage_area_positions')
        areas = ProductionArea.objects.filter(is_active=True).exclude(code='outsourcing').order_by('name')
        if pk:
            link = get_object_or_404(AreaPosition, pk=pk)
            areas = ProductionArea.objects.filter(pk=link.area_id)
            positions = Position.objects.filter(pk=link.position_id)
            initial.update(area_id=link.area_id, position_id=link.position_id)
        else:
            positions = Position.objects.all()
        fields = {'area_id': select('Производственный участок', areas.values_list('pk', 'name')),
                  'position_id': select('Должность', positions.values_list('pk', 'name'))}
        title = 'Удалить соответствие' if pk else 'Добавить соответствие'
        command = lambda data: configure_area_position(actor=request.user, enabled=pk is None, **data)
    elif kind == 'checklist':
        access.require('manage_checklist')
        fields = {'text': note('Пункт проверки'),
                  'display_order': forms.IntegerField(label='Порядок', min_value=0, max_value=2147483647),
                  'required': toggle('Обязательный пункт'), 'active': toggle('Действующий пункт')}
        initial = {'display_order': 0, 'required': True, 'active': True}
        if pk:
            item = get_object_or_404(ChecklistItem, pk=pk)
            initial = {key: getattr(item, key) for key in fields}
        title = 'Изменить пункт' if pk else 'Добавить пункт'
        command = lambda data: save_checklist_item(actor=request.user, item_id=pk, **data)
    else:
        raise Http404
    back = reverse('orders:configuration', args=[kind])
    form = ManagementForm(request.POST if request.method == 'POST' else None, fields, initial=initial)
    status = 200
    if request.method == 'POST':
        status = 422
        if form.is_valid():
            try:
                command(form.cleaned_data)
            except ValidationError as exc:
                status = _form_errors(form, exc)
            else:
                return command_success(request, back, 'Настройки сохранены.')
    return _form_response(request, form, title, title, status=status, return_url=back)


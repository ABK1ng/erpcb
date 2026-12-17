from collections import defaultdict
from datetime import time, timedelta

from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404
from django.utils import timezone

from orders import management_sections
from orders.dashboard import interval_details, order_history_chart, stage_dates, time_breakdown
from orders.dashboard_views import overview_period
from orders.management_queries import object_id
from orders.models import ExternalProcessing, Inspection, OrderOperation, OrderPosition, ProductionOrder, WorkTask
from orders.services.components import component_allocation_status
from orders.services.inspection import _unfinished_work, readiness_blockers
from orders.services.materials import order_materials
from orders.services.planning import PLAN_ACTION
from orders.services.schedule import at


SECTIONS = {
    'overview': ('Обзор', {'view'}),
    'structure': ('Узлы', {'assemblies'}),
    'tasks': ('Задания', {'tasks', 'own_tasks'}),
    'materials': ('Материалы', {'materials', 'availability'}),
    'team': ('Команда', {'team'}),
    'planning': ('Планирование', {'planning'}),
    'time': ('Трудозатраты', {'personal_time'}),
    'rework': ('Доработки', {'tasks'}),
    'external': ('Сторонняя обработка', {'external_history'}),
    'inspection': ('ОТК', {'inspection'}),
    'history': ('История', {'view'}),
}
S = ProductionOrder.Status
TONES = {S.PREPARATION: 'secondary', S.RELEASED: 'info', S.PRODUCTION: 'primary', S.INSPECTION: 'warning',
         S.ACCEPTED: 'success', S.STORED: 'success', S.SHIPPED: 'dark'}
COMPONENTS = {'not_required': 'Не требуется', 'unknown': 'Недостаточно данных', 'short': 'Неполная',
              'complete': 'Укомплектовано'}
ASSEMBLIES = {
    'unknown': 'Недостаточно данных', 'rework': 'На доработке', 'assembled': 'Собрано',
    'no_own_operations': 'Состав готов', 'in_progress': 'В работе',
    'operations_complete': 'Операции узла выполнены', 'ready_to_start': 'Готов к сборке',
    'waiting_for_inputs': 'Ожидает готовности состава',
}
ISSUES = {
    'unlinked': 'Нет связи со складом', 'unknown_norm': 'Норма неизвестна',
    'incompatible_unit': 'Единицы измерения не совпадают', 'warehouse_scope': 'Данные в пределах доступа к складам',
    'incomplete_norm': 'Часть норм неизвестна', 'incompatible_warehouse_data': 'Складские данные несопоставимы',
    'insufficient_blank_length': 'Недостаточно заготовок подходящей длины',
    'operations_incomplete': 'Основные операции не завершены', 'external_pending': 'Ожидается сторонняя обработка',
    'execution_unknown': 'Результат части операций неизвестен', 'rework_open': 'Есть незавершённые доработки',
    'components_unknown': 'Состояние комплектации неизвестно', 'components_short': 'Комплектация неполная',
    'part_operations_unknown': 'У части деталей нет операций', 'structure_unknown': 'Состав неизвестен',
    'assembly_inputs_incomplete': 'Состав для сборки не готов', 'material_norm_unknown': 'Часть норм неизвестна',
    'material_unlinked': 'Есть материалы без складской привязки',
    'component_unlinked': 'Есть комплектующие без складской привязки',
    'unfinished_work': 'Есть незавершённые задания, доработки или открытые интервалы',
    'not_in_production': 'Заказ должен находиться в производстве',
}
EXTERNAL = dict(ExternalProcessing.Status.choices, untracked='Выпуск неизвестен')
EVENTS = {
    'view': {
        'created': 'Заказ создан', 'details_changed': 'Реквизиты изменены',
        'converted_to_stock': 'Переведён на склад', 'transition': 'Статус изменён',
        'finished_equipment_received': 'Принят на склад готовой продукции',
        'finished_equipment_shipped': 'Заказ отгружен',
    },
    'stock': {'finished_equipment_moved': 'Изменено место хранения'},
    'tasks': {
        'work_generated': 'Сформированы задания', 'tasks_authorized': 'Изменён допуск к заданиям',
        'tasks_assigned': 'Назначены исполнители', 'task_status': 'Состояние задания изменено',
        'task_queue_changed': 'Изменён состав очереди задания',
        'rework_created': 'Создана доработка', 'result_recorded': 'Выпуск зарегистрирован',
        'result_corrected': 'Выпуск скорректирован',
    },
    'personal_time': {
        'work_started': 'Работа начата', 'work_resumed': 'Работа продолжена',
        'work_paused': 'Работа приостановлена', 'work_finished': 'Работа завершена',
        'rework_time_recorded': 'Время доработки зарегистрировано', 'time_corrected': 'Время скорректировано',
        'weekend_assigned': 'Назначена работа в выходной',
    },
    'team': {'members_added': 'Сотрудники добавлены в команду', 'members_removed': 'Сотрудники выведены из команды'},
    'readiness': {'external_processing': 'Состояние сторонней обработки изменено'},
    'material_report': {'allocate_component': 'Распределены комплектующие'},
    'planning': {'daily_plan_changed': 'Изменён ежедневный план', PLAN_ACTION: 'Изменены плановые сроки'},
    'inspection': {
        'inspection_submitted': 'Заказ передан в ОТК', 'inspection_started': 'Проверка начата',
        'inspection_remark': 'Добавлено замечание ОТК', 'inspection_remark_confirmed': 'Устранение замечания подтверждено',
        'inspection_decided': 'Решение ОТК зафиксировано',
    },
}
EVENT_FIELDS = {'customer': 'Заказчик', 'planned_shipping': 'План отгрузки', 'notes': 'Примечание',
                'planned_start': 'Плановое начало', 'planned_end': 'Плановое окончание',
                'purpose': 'Назначение', 'status': 'Статус', 'reason': 'Причина',
                'permission': 'Допуск', 'quantity': 'Количество', 'decision': 'Решение'}


def _branch(branch):
    return {'data': branch, 'components': COMPONENTS[branch.component_state],
            'assembly': ASSEMBLIES.get(branch.assembly_state),
            'issues': [ISSUES[key] for key in sorted(branch.reasons)]}


def _overview(request, access, order, rights, readiness):
    now = timezone.now()
    period = overview_period(request, now) if rights & {'readiness', 'personal_time', 'own_time'} else None
    valid_period = period is not None and period.is_valid()
    context = {'overview_period': period, 'overview_charts': []}
    if valid_period:
        start = at(period.cleaned_data['first'], time.min)
        end = at(period.cleaned_data['last'] + timedelta(days=1), time.min)
    if readiness:
        areas = defaultdict(lambda: {'planned': 0, 'done': 0, 'unknown': False})
        for pk, area, name in OrderOperation.objects.filter(position__order=order).values_list('pk', 'area_id', 'area_name'):
            operation = readiness.operations.get(pk)
            if operation:
                summary = areas[name, area]
                summary['planned'] += operation.planned
                summary['done'] += operation.completed
                summary['unknown'] |= not operation.execution_known
        reasons = readiness_blockers(readiness.equipment)
        if 'tasks' in rights and order.status == S.PRODUCTION and _unfinished_work(order):
            reasons |= {'unfinished_work'}
        assemblies = list(order.positions.filter(kind=OrderPosition.Kind.ASSEMBLY).order_by(
            'display_order', 'pk',
        ).values('pk', 'name', 'drawing_number', 'effective_quantity', 'parent_id'))
        top_level = [{
            **node, 'ready_quantity': readiness.positions[node['pk']].confirmed_assemblies,
            'state': ASSEMBLIES[readiness.positions[node['pk']].assembly_state],
        } for node in assemblies if node['parent_id'] is None and node['pk'] in readiness.positions]
        context.update(summary=_branch(readiness.equipment),
                       areas=[(name, area, data) for (name, area), data in sorted(areas.items())],
                       inspection_reasons=[ISSUES[key] for key in sorted(reasons)],
                       ready_for_inspection=order.status == S.PRODUCTION and not reasons,
                       total_assemblies=sum(node['effective_quantity'] for node in assemblies),
                       assembly_page=Paginator(top_level, 15).get_page(request.GET.get('assemblies_page')),
                       confirmed_assemblies=sum(branch.confirmed_assemblies for branch in readiness.positions.values()),
                       external=[(EXTERNAL[key], readiness.external_counts[key])
                                 for key in EXTERNAL if key in readiness.external_counts])
        if valid_period:
            context['overview_charts'].append(order_history_chart(order, readiness, start, end, now))
    if 'tasks' in rights:
        context['reworks_done'] = order.tasks.filter(is_rework=True, status=WorkTask.Status.COMPLETED).count()
    if valid_period and rights & {'personal_time', 'own_time'}:
        intervals = interval_details(access.filter_intervals(order.pk))
        time_data, _ = time_breakdown(intervals, start, min(end, now))
        context.update(overview_time=time_data, labor_page=Paginator(time_data['detail'], 15).get_page(
            request.GET.get('labor_page'),
        ))
        context['overview_charts'].extend(time_data['charts'])
    if rights & {'materials', 'availability'}:
        context['show_deficits'] = True
        context['deficits'] = [row for row in order_materials(actor=request.user, order_id=order.pk) if row.deficit]
    if 'planning' in rights:
        stages = stage_dates([order.pk])
        context['stage_summary'] = Paginator(stages, 15).get_page(request.GET.get('overview_stages_page'))
    return context


def _structure(request, access, order, rights, readiness):
    positions = order.positions.select_related('requirement').order_by('display_order', 'pk')
    node = None
    if 'position' in request.GET:
        node = get_object_or_404(positions, pk=object_id(request.GET['position']))
    by_id, children = {}, defaultdict(list)
    for position in positions:
        by_id[position.pk] = position
        children[position.parent_id].append(position)
    ancestors = []
    parent = node.parent_id if node else None
    while parent is not None:
        ancestor = by_id[parent]
        ancestors.append(ancestor)
        parent = ancestor.parent_id

    def branch(position):
        state = readiness.positions.get(position.pk) if readiness else None
        return _branch(state) if state else None

    def part_count(root):
        pending = [root]
        count = 0
        while pending:
            position = pending.pop()
            if position.kind == OrderPosition.Kind.PART:
                count += int(position.effective_quantity)
            pending.extend(children.get(position.pk, ()))
        return count

    assemblies, entries = [], []
    for position in children[node.pk if node else None]:
        row = {'position': position, 'branch': branch(position)}
        if position.kind == OrderPosition.Kind.ASSEMBLY:
            row['parts'] = row['branch']['data'].planned_parts if row['branch'] else part_count(position)
            assemblies.append(row)
        else:
            entries.append(row)
    operations = []
    if node:
        for operation in OrderOperation.objects.filter(position=node).order_by('display_order', 'pk'):
            state = readiness.operations.get(operation.pk) if readiness else None
            operations.append((operation, state, EXTERNAL.get(state.external_status) if state else None))
    return {'node': node, 'node_state': branch(node) if node else None, 'ancestors': reversed(ancestors),
            'assemblies': assemblies, 'entries': entries, 'operations': operations}


def _page(request, rows):
    return Paginator(rows, 25).get_page(request.GET.get('page'))


def _materials(request, access, order, rights, readiness):
    rows = order_materials(actor=request.user, order_id=order.pk)
    if 'material' in request.GET:
        pk = object_id(request.GET['material'])
        rows = [row for row in rows if row.catalog == request.GET.get('catalog') and row.nomenclature_id == pk]
    if request.GET.get('deficit') == '1':
        rows = [row for row in rows if row.deficit]
    context = {'page': _page(request, [(row, [ISSUES[key] for key in sorted(row.issues)]) for row in rows])}
    if 'material_report' in rights:
        allocation = component_allocation_status(actor=request.user, order_id=order.pk)
        positions = order.positions.filter(pk__in=[row[0] for row in allocation.requirements.values()]).in_bulk()
        allocated = defaultdict(int)
        by_goods = defaultdict(int)
        by_movement = defaultdict(int)
        pairs = defaultdict(list)
        for pk, (requirement, movement, quantity) in allocation.allocations.items():
            if requirement not in allocation.requirements:
                continue
            pairs[requirement].append((movement, quantity, pk in allocation.conflicts, movement in allocation.write_offs))
            goods = allocation.requirements[requirement][1]
            if movement in allocation.write_offs and allocation.write_offs[movement][0] == goods:
                by_goods[goods] += quantity
                by_movement[movement] += quantity
            if pk not in allocation.conflicts:
                allocated[requirement] += quantity
        movements = defaultdict(list)
        for pk, (goods, amount) in allocation.write_offs.items():
            movements[goods].append((pk, amount, max(0, amount - by_movement[pk])))
        components = []
        for pk, (position, goods, quantity, unit) in allocation.requirements.items():
            received = None if goods in allocation.incompatible else allocation.received.get(goods, 0)
            components.append({
                'pk': pk, 'position': positions[position], 'required': quantity, 'unit': unit,
                'assigned': allocated[pk], 'received': received,
                'free': max(0, received - by_goods[goods]) if received is not None else None,
                'moves': movements[goods], 'pairs': pairs[pk],
            })
        context.update(component_allocation=components, allocation_conflicts=len(allocation.conflicts))
    return context


def _inspection(request, access, order, rights, readiness):
    return management_sections.inspection(request, access, order, rights, readiness, ISSUES)


def _history(request, access, order, rights, readiness):
    labels = {action: label for category, actions in EVENTS.items() if category in rights
              for action, label in actions.items()}
    events = order.events.filter(action__in=labels).order_by('-occurred_at', '-pk')
    fields = {'status', 'purpose', 'permission', 'quantity', 'decision'}
    if 'customer' in rights:
        fields.update(('customer', 'planned_shipping'))
    if 'edit' in rights:
        fields.update(('notes', 'reason'))
    if 'planning' in rights:
        fields.update(('planned_start', 'planned_end'))
    if 'team' in rights:
        events = events.select_related('author')
    page = _page(request, events)

    status_labels = {'task_status': dict(WorkTask.Status.choices), 'external_processing': EXTERNAL}
    value_labels = {'purpose': dict(ProductionOrder.Purpose.choices), 'decision': dict(Inspection.Status.choices),
                    'permission': dict(WorkTask.Permission.choices)}

    rows = []
    for event in page:
        changes = []
        for key, field_label in EVENT_FIELDS.items():
            if key not in fields or key not in event.after or event.before.get(key) == event.after[key]:
                continue
            # Свободный текст из производственных событий не входит в историю реквизитов заказа.
            if key == 'reason' and event.action != 'converted_to_stock':
                continue
            before, after = event.before.get(key), event.after[key]
            translations = (status_labels.get(event.action, dict(ProductionOrder.Status.choices))
                            if key == 'status' else value_labels.get(key))
            if translations:
                before, after = translations.get(before), translations.get(after)
            changes.append((field_label, before, after))
        label = labels[event.action]
        if event.action == PLAN_ACTION:
            label = f'{label} · {event.after["label"]}'
        rows.append((event.occurred_at, label, event.author if 'team' in rights else None, changes))
    return {'page': page, 'history_rows': rows}


_SECTIONS = {
    'overview': _overview, 'structure': _structure, 'tasks': management_sections.tasks, 'materials': _materials,
    'team': management_sections.team, 'planning': management_sections.planning, 'inspection': _inspection,
    'history': _history, 'time': management_sections.time, 'rework': management_sections.reworks,
    'external': management_sections.external,
}


def section_context(request, access, order, rights, section, readiness):
    return _SECTIONS[section](request, access, order, rights, readiness)

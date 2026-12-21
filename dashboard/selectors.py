from dataclasses import dataclass
from datetime import timedelta

from django.db.models import Count, Exists, Max, OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.access import equipment_access
from equipment.models import EquipmentVersion
from equipment.permissions import (
    CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER, MANAGING_DIRECTOR,
    PRODUCTION_HEAD, TECHNICAL_DIRECTOR, VIEW_TEMPLATES,
)
from notifications.services import visible_notifications
from orders.models import Inspection, ProductionOrder, WorkTask
from orders.services.access import INSPECTOR, OrderAccess, active_employments
from orders.services.deadline_notifications import IN_PRODUCTION, ongoing_daily_plans, ongoing_work_stages
from orders.services.schedule import break_end
from orders.services.work_time import current_work_interval
from orders.views import _overdue
from project_chats.unread import unread_counts
from warehouse.models import WarehouseOperation
from warehouse.permissions import warehouse_permissions
from warehouse.services.finished_equipment import (
    can_receive_finished_equipment, finished_equipment_visible, list_finished_equipment,
    pending_finished_equipment, visible_finished_warehouses,
)
from warehouse.views import goods_movement_summaries, metal_movement_summaries


ORDER_STATUS = ProductionOrder.Status
VERSION_STATUS = EquipmentVersion.Status
PRODUCTION_LEADERS = {PRODUCTION_HEAD, DEPUTY_PRODUCTION_HEAD}


@dataclass(frozen=True)
class Card:
    key: str
    label: str
    value: int | str
    icon: str
    url: str
    detail: str = ''


def order_cards(access, roles, is_superuser, today):
    catalog = reverse('orders:catalog')
    if is_superuser or roles & {MANAGING_DIRECTOR, TECHNICAL_DIRECTOR}:
        active = access.filter_orders().exclude(status=ORDER_STATUS.SHIPPED)
        yield Card('active_orders', 'Активные заказы', active.count(), 'clipboard-list', catalog)
        if 'customer' in access.catalog_capabilities():
            shipping = access.filter_orders(category='customer')
            if is_superuser or MANAGING_DIRECTOR in roles:
                yield Card('overdue_orders', 'Просроченные заказы', shipping.filter(_overdue()).count(),
                           'clock-exclamation', catalog)
            if is_superuser or TECHNICAL_DIRECTOR in roles:
                upcoming = shipping.filter(
                    shipped_at=None, planned_shipping__range=(today, today + timedelta(days=7)),
                ).exclude(status=ORDER_STATUS.SHIPPED)
                yield Card('upcoming_shipping', 'Отгрузки в ближайшие 7 дней', upcoming.count(), 'truck', catalog)

    if is_superuser or roles & ({MANAGING_DIRECTOR} | PRODUCTION_LEADERS):
        production = access.filter_orders().filter(status=ORDER_STATUS.PRODUCTION)
        yield Card('production_orders', 'Заказы в производстве', production.count(), 'tools',
                   reverse('orders:catalog', query={'status': ORDER_STATUS.PRODUCTION}))

    if (is_superuser or roles & PRODUCTION_LEADERS) and access.allows('analytics'):
        orders = access.filter_orders(category='tasks').filter(status__in=IN_PRODUCTION)
        tasks = WorkTask.objects.filter(order__in=orders).exclude(status=WorkTask.Status.COMPLETED)
        stage = ongoing_work_stages().filter(task_id=OuterRef('pk'), planned_end__lt=today)
        daily = ongoing_daily_plans().filter(assignment__task_id=OuterRef('pk')).order_by().values(
            'assignment_id',
        ).annotate(due=Max('date')).filter(due__lt=today)
        analytics = reverse('orders:production')
        yield Card('active_tasks', 'Активные производственные задания', tasks.count(), 'list-check', analytics)
        yield Card('overdue_tasks', 'Просроченные производственные задания',
                   tasks.filter(Exists(stage) | Exists(daily)).count(), 'clock-exclamation', analytics)


def equipment_cards(access):
    if not access.allows(VIEW_TEMPLATES):
        return
    catalog = reverse('equipment:catalog')
    versions = EquipmentVersion.objects.order_by()
    drafts = versions.filter(status=VERSION_STATUS.DRAFT)
    draft_url = reverse('equipment:catalog', query={'status': VERSION_STATUS.DRAFT})
    if access.is_superuser or CHIEF_DESIGNER in access.roles:
        yield Card('equipment', 'Доступные шаблоны оборудования', versions.values('equipment_id').distinct().count(),
                   'settings', catalog)
        yield Card('drafts', 'Доступные черновики', drafts.count(), 'file-pencil', draft_url)
    if access.is_superuser or access.roles & {CHIEF_DESIGNER, TECHNICAL_DIRECTOR}:
        yield Card('pending_versions', 'Версии оборудования на согласовании',
                   versions.filter(status=VERSION_STATUS.PENDING).count(), 'file-check',
                   reverse('equipment:catalog', query={'status': VERSION_STATUS.PENDING}))
    if DESIGNER in access.roles:
        assigned = versions.filter(equipment__responsible_designer_id=access.user_id)
        yield Card('assigned_equipment', 'Закреплённые шаблоны оборудования',
                   assigned.values('equipment_id').distinct().count(), 'settings',
                   reverse('equipment:catalog', query={'designer': access.user_id}))
        yield Card('own_drafts', 'Собственные черновики',
                   drafts.filter(created_by_id=access.user_id).count(), 'file-pencil', draft_url)


def worker_cards(access, now, today):
    if not access.has_work_area():
        return
    workspace = reverse('orders:workspace')
    assignments = access.own_assignments()
    yield Card('own_tasks', 'Незавершённые личные задания', access.unfinished_own_assignments().count(),
               'list-check', workspace)
    interval = current_work_interval(access, now)
    if interval:
        state = 'Перерыв' if break_end(now, interval.breaks) else 'В работе'
        yield Card('current_task', 'Текущее задание', f'Задание №{interval.task_id}', 'tools', workspace, state)
    else:
        yield Card('current_task', 'Текущее задание', 'Нет активного задания', 'tools', workspace)
    yield Card('finished_today', 'Личные назначения, завершённые сегодня',
               assignments.filter(finished_at__date=today, finished_at__lte=now).count(), 'checks', workspace)


def warehouse_cards(user, access, warehouse, is_employed, today):
    if not (is_employed or access.is_superuser):
        return
    filters = {'date_from': today, 'date_to': today, 'query': ''}
    journal_sources = [
        summary(filters, warehouse)
        for operation, summary in ((WarehouseOperation.JOURNAL_METAL, metal_movement_summaries),
                                   (WarehouseOperation.JOURNAL_GOODS, goods_movement_summaries))
        if warehouse.allows(operation)
    ]
    if journal_sources:
        yield Card('movements_today', 'Складские движения сегодня', sum(source.count() for source in journal_sources),
                   'arrows-exchange', reverse('warehouse:movements', query={'date_from': today, 'date_to': today}))

    if can_receive_finished_equipment(actor=user, access=access):
        pending = pending_finished_equipment(actor=user).filter(inspections__status=Inspection.Status.ACCEPTED)
        yield Card('pending_receipt', 'Изделия ожидают складской приёмки', pending.distinct().count(), 'package-import',
                   reverse('warehouse:finished', query={'status': ORDER_STATUS.ACCEPTED}))
    if access.allows('shipping') and visible_finished_warehouses(actor=user).exists():
        stored = list_finished_equipment(actor=user).filter(order__status=ORDER_STATUS.STORED)
        yield Card('finished_stock', 'Готовые изделия на складах', stored.count(), 'package',
                   reverse('warehouse:finished', query={'status': ORDER_STATUS.STORED}))


def inspection_cards(access):
    queue = reverse('orders:inspection_queue')
    orders = access.filter_orders(category='inspection')
    pending = Inspection.objects.filter(order__in=orders.filter(status=ORDER_STATUS.INSPECTION),
                                        status=Inspection.Status.PENDING)
    counts = pending.aggregate(waiting=Count('pk', filter=Q(started_at=None)),
                               running=Count('pk', filter=Q(started_at__isnull=False)))
    yield Card('inspection_waiting', 'Изделия ожидают начала проверки', counts['waiting'], 'clipboard-list', queue)
    yield Card('inspection_running', 'Текущие проверки ОТК', counts['running'], 'clipboard-check', queue)
    latest = Inspection.objects.filter(order_id=OuterRef('pk')).order_by('-number')
    rework = orders.filter(status=ORDER_STATUS.PRODUCTION).alias(
        last_inspection=Subquery(latest.values('status')[:1]),
    ).filter(last_inspection=Inspection.Status.RETURNED)
    yield Card('inspection_rework', 'Заказы на доработке после ОТК', rework.count(), 'arrow-back-up',
               reverse('orders:catalog', query={'status': ORDER_STATUS.PRODUCTION}))


def quick_links(user, orders, equipment, warehouse):
    sections = (
        (orders.can_view_catalog(), 'Производственные заказы', 'orders:catalog'),
        (orders.can_view_workspace(), 'Моя работа', 'orders:workspace'),
        (orders.allows('analytics'), 'Аналитика производства', 'orders:production'),
        (orders.allows('inspection'), 'Очередь ОТК', 'orders:inspection_queue'),
        (equipment.allows(VIEW_TEMPLATES), 'Шаблоны оборудования', 'equipment:catalog'),
        (warehouse.capabilities, 'Главная склада', 'warehouse:index'),
        (finished_equipment_visible(actor=user, access=orders), 'Готовая продукция', 'warehouse:finished'),
        (warehouse.allows(WarehouseOperation.VIEW_METAL), 'Остатки металла', 'warehouse:metal_stock'),
        (warehouse.allows(WarehouseOperation.VIEW_GOODS), 'Остатки товара', 'warehouse:goods_stock'),
        (warehouse.allows(WarehouseOperation.JOURNAL_METAL) or warehouse.allows(WarehouseOperation.JOURNAL_GOODS),
         'Складские движения', 'warehouse:movements'),
        (warehouse.allows(WarehouseOperation.INVENTORY), 'Инвентаризация', 'warehouse:inventory_list'),
    )
    return [(label, reverse(route)) for visible, label, route in sections if visible]


def dashboard_context(request):
    user = request.user
    now = timezone.now()
    today = timezone.localdate(now)
    positions = list(Position.objects.filter(employments__in=active_employments().filter(user=user)).distinct())
    request.order_access = orders = OrderAccess.for_user(user)
    equipment = equipment_access(request)
    warehouse = warehouse_permissions(request)
    roles = orders.roles
    is_superuser = orders.is_superuser
    cards = [
        Card('messages', 'Непрочитанные сообщения', sum(unread_counts(request).values()), 'message-circle',
             reverse('project_chats:index')),
        Card('notifications', 'Непрочитанные уведомления', visible_notifications(user).filter(read_at=None).count(), 'bell',
             reverse('notifications:inbox', query={'mode': 'unread'})),
        *order_cards(orders, roles, is_superuser, today),
        *equipment_cards(equipment),
        *worker_cards(orders, now, today),
        *warehouse_cards(user, orders, warehouse, bool(positions), today),
    ]
    if (is_superuser or INSPECTOR in roles) and orders.allows('inspection'):
        cards.extend(inspection_cards(orders))
    return {'today': today, 'positions': positions, 'cards': cards,
            'quick_links': quick_links(user, orders, equipment, warehouse)}

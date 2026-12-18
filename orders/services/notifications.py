from collections import defaultdict
from contextlib import contextmanager

from django.urls import reverse

from equipment.permissions import (
    CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, MANAGING_DIRECTOR, PRODUCTION_HEAD, TECHNICAL_DIRECTOR,
)
from notifications.services import notify, register_target
from orders.models import OrderPosition, ProductionOrder, WorkTask

from .access import INSPECTOR, STOREKEEPER, OrderAccess, active_employments
from .readiness import _load_readiness
from .team import _current, employee_area_pairs


PRODUCTION_LEADERS = {MANAGING_DIRECTOR, PRODUCTION_HEAD, DEPUTY_PRODUCTION_HEAD}
RESPONSIBLE_LEADERS = PRODUCTION_LEADERS | {TECHNICAL_DIRECTOR}
LEADERS = RESPONSIBLE_LEADERS | {CHIEF_DESIGNER}
S = ProductionOrder.Status

EVENTS = {
    'created': ('orders', 'Создан производственный заказ', 'leaders'),
    'released': ('work', 'Производство разрешено', 'released'),
    'team-added': ('work', 'Вас добавили в команду заказа', 'team'),
    'tasks-assigned': ('work', 'Вам назначены задания', 'team'),
    'tasks-available': ('work', 'Доступны новые задания', 'team'),
    'assembly-ready': ('work', 'Узел готов', 'readiness'),
    'inspection-submitted': ('quality', 'Заказ передан в ОТК', 'inspectors'),
    'inspection-returned': ('quality', 'Заказ возвращён на доработку', 'production-leaders'),
    'inspection-accepted': ('quality', 'Заказ принят ОТК', 'accepted'),
    'stock-received': ('warehouse', 'Заказ принят на склад', 'leaders'),
    'shipped': ('warehouse', 'Заказ отгружен', 'leaders'),
}


def order_targets(user, scope):
    access = OrderAccess.for_user(user)
    roles = access.roles
    orders = access.filter_orders()
    if scope == 'team':
        return orders.filter(pk__in=access._members().values('order_id'))
    if scope == 'released':
        return orders if access.is_superuser or roles & RESPONSIBLE_LEADERS else order_targets(user, 'team')
    if scope == 'readiness':
        return orders if roles & LEADERS else access.filter_orders(category='readiness')
    required = {
        'leaders': LEADERS, 'production-leaders': PRODUCTION_LEADERS, 'inspectors': {INSPECTOR},
        'accepted': LEADERS | {STOREKEEPER}, 'shipping-deadline': RESPONSIBLE_LEADERS,
        'work-deadline': RESPONSIBLE_LEADERS,
    }.get(scope, set())
    if required and (access.is_superuser or roles & required):
        category = {'shipping-deadline': 'customer', 'work-deadline': 'planning'}.get(scope, 'view')
        return orders if category == 'view' else access.filter_orders(category=category)
    return orders.none()


def register():
    register_target(ProductionOrder, order_targets)


def employees_with_roles(roles):
    return [pk for pk in active_employments().values_list('user_id', flat=True).distinct()
            if OrderAccess(pk).roles & roles]


def publish(order, kind, key, recipients, text=''):
    category, title, scope = EVENTS[kind]
    return notify(
        recipients=recipients, target=order, category=category, event_type=kind, access_scope=scope,
        event_key=f'orders:{key}', title=title, url=reverse('orders:detail', args=[order.pk]),
        text=f'Заказ №{order.warehouse_order.number}. {text}'.strip(),
    )


def publish_order_event(record, order):
    action, data = record.action, record.after
    kind = {'created': 'created', 'finished_equipment_received': 'stock-received',
            'finished_equipment_shipped': 'shipped'}.get(action)
    roles = LEADERS
    members = []
    new_members = ()
    if action == 'created':
        new_members = _current(order.pk).values_list('user_id', flat=True)
    elif action in ('members_added', 'work_generated'):
        new_members = data['users']
    if new_members:
        publish(order, 'team-added', f'event:{record.pk}:team', new_members)
    if action == 'transition':
        kind, roles = {
            (S.PREPARATION, S.RELEASED): ('released', RESPONSIBLE_LEADERS),
            (S.PRODUCTION, S.INSPECTION): ('inspection-submitted', {INSPECTOR}),
            (S.INSPECTION, S.PRODUCTION): ('inspection-returned', PRODUCTION_LEADERS),
            (S.INSPECTION, S.ACCEPTED): ('inspection-accepted', LEADERS | {STOREKEEPER}),
        }.get((record.before['status'], data['status']), (None, set()))
        if kind == 'released':
            members = list(_current(order.pk).values_list('user_id', flat=True))
    if kind:
        publish(order, kind, f'event:{record.pk}', set(employees_with_roles(roles)) | set(members))


def _available(order, users, readiness):
    return {
        pk: set(OrderAccess(pk).filter_available_tasks(order.pk, readiness=readiness).values_list('pk', flat=True))
        for pk in users
    }


def _readiness_for_tracking(order, readiness_changes, users):
    if readiness_changes or (users and order.tasks.filter(permission=WorkTask.Permission.WHEN_READY).exists()):
        return _load_readiness(order.pk)
    return None


@contextmanager
def track_work(order, *, readiness_changes=False):
    users = list(_current(order.pk).values_list('user_id', flat=True))
    before = _readiness_for_tracking(order, readiness_changes, users)
    available = _available(order, users, before)
    yield
    current = _current(order.pk)
    users = list(current.values_list('user_id', flat=True))
    after = _readiness_for_tracking(order, readiness_changes, users)
    for pk, task_ids in _available(order, users, after).items():
        new = task_ids - available.get(pk, set())
        if new:
            publish(order, 'tasks-available', f'available:{order.pk}:{order.revision}', [pk],
                    f'Новых доступных заданий: {len(new)}.')
    if not readiness_changes:
        return
    ready = {pk for pk, row in after.positions.items()
             if row.kind == OrderPosition.Kind.ASSEMBLY and row.ready and not before.positions[pk].ready}
    if not ready:
        return
    leaders = set(employees_with_roles(LEADERS))
    skills = employee_area_pairs(users)
    executors = defaultdict(set)
    assignments = current.filter(assignments__enabled=True).values_list(
        'user_id', 'assignments__task__area_id', 'assignments__task__assembly_id',
    )
    for user, area, position in assignments:
        if (user, area) in skills:
            while position is not None:
                if position in ready:
                    executors[position].add(user)
                position = after.positions[position].parent_id
    for assembly in order.positions.filter(pk__in=ready):
        publish(order, 'assembly-ready', f'assembly:{assembly.pk}:{order.revision}', leaders | executors[assembly.pk],
                f'Узел «{assembly.name}».')

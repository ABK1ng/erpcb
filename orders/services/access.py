"""Серверная политика заказов. Сохраняем только идентификатор, не кэшируем права."""
from collections import defaultdict

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from custom_user.models import Employment
from equipment.permissions import (
    CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER, MANAGING_DIRECTOR,
    PRODUCTION_HEAD, ROLE_MARKERS, TECHNICAL_DIRECTOR,
)
from orders import models as m
from warehouse.models import Warehouse, WarehouseAccess, WarehouseOperation

from .exceptions import OrderServiceError
from .readiness import _load_readiness


STOREKEEPER = 'storekeeper'
INSPECTOR = 'inspector'
_ORDER_MARKERS = {'order_role_storekeeper': STOREKEEPER, 'order_role_inspector': INSPECTOR}
_EQUIPMENT_MARKERS = {code: role for role, code in ROLE_MARKERS.items()}
S = m.ProductionOrder.Status

_TECHNICAL = {'view', 'technical', 'assemblies'}
_PERSONAL = {'own_tasks', 'own_time'}
_WORKER = _TECHNICAL | _PERSONAL | {'readiness', 'availability', 'chat'}
_MANAGEMENT = _TECHNICAL | {
    'customer', 'readiness', 'availability', 'materials', 'material_report', 'tasks', 'personal_time',
    'plan', 'planning', 'team',
}
_PRODUCTION = _MANAGEMENT | {
    'analytics', 'report', 'export',
    'manage_calendar', 'manage_team', 'manage_tasks', 'authorize_tasks', 'correct_results', 'rework', 'correct_time',
    'submit_inspection', 'allocate_components', 'inspection', 'manage_area_positions',
}
_GRANTS = {
    TECHNICAL_DIRECTOR: _MANAGEMENT | {
        'create', 'edit', 'convert_to_stock', 'release', 'external_processing', 'analytics', 'report', 'export',
        'manage_checklist', 'external_history', 'manage_calendar',
    },
    PRODUCTION_HEAD: _PRODUCTION,
    DEPUTY_PRODUCTION_HEAD: _PRODUCTION | {'external_processing', 'external_history'},
    CHIEF_DESIGNER: _TECHNICAL,
    STOREKEEPER: {'view', 'customer', 'materials', 'stock', 'write_offs', 'shipping', 'receive', 'move_finished', 'ship'},
    INSPECTOR: _TECHNICAL | {'customer', 'inspection', 'manage_checklist', 'accept', 'return_to_production'},
}
_CHAT_LEADERS = {MANAGING_DIRECTOR, TECHNICAL_DIRECTOR, PRODUCTION_HEAD, DEPUTY_PRODUCTION_HEAD}
_GRANTS[MANAGING_DIRECTOR] = set().union(*_GRANTS.values())
for _role in _CHAT_LEADERS:
    _GRANTS[_role].add('chat')
_ADMIN_GRANTS = frozenset().union(*_GRANTS.values(), _WORKER - _PERSONAL)
_CATEGORIES = _WORKER | {
    'customer', 'materials', 'material_report', 'tasks', 'personal_time', 'team', 'stock', 'write_offs',
    'shipping', 'inspection', 'analytics', 'report', 'export', 'planning', 'calendar_orders',
}
_WAREHOUSE = {
    WarehouseOperation.VIEW_METAL: 'stock', WarehouseOperation.VIEW_GOODS: 'stock',
    WarehouseOperation.JOURNAL_METAL: 'write_offs', WarehouseOperation.JOURNAL_GOODS: 'write_offs',
    WarehouseOperation.WRITE_OFF_METAL: 'write_offs', WarehouseOperation.WRITE_OFF_GOODS: 'write_offs',
    WarehouseOperation.RECEIVE_METAL: 'write_offs', WarehouseOperation.RECEIVE_GOODS: 'write_offs',
}

_BEFORE_INSPECTION = {S.PREPARATION, S.RELEASED, S.PRODUCTION}
_STATES = {
    'release': {S.PREPARATION},
    'correct_results': {S.PRODUCTION, S.INSPECTION},
    'submit_inspection': {S.PRODUCTION},
    'accept': {S.INSPECTION},
    'return_to_production': {S.INSPECTION},
    'receive': {S.ACCEPTED},
    'move_finished': {S.STORED},
    'ship': {S.STORED},
    **dict.fromkeys(('manage_team', 'manage_tasks', 'authorize_tasks', 'plan', 'external_processing',
                     'allocate_components', 'rework'), _BEFORE_INSPECTION),
}

# Только проверка принадлежности. Право на действие и на чтение полей проверяется отдельно.
_ORDER_PATH = {
    **dict.fromkeys((m.OrderPosition, m.OrderEvent, m.OrderMember, m.WorkTask, m.PlanStage, m.Inspection), 'order'),
    m.OrderOperation: 'position__order', m.Requirement: 'position__order',
    m.ComponentAllocation: 'requirement__position__order', m.ExternalProcessing: 'operation__position__order',
    m.InspectionResult: 'inspection__order', m.ReworkDetail: 'task__order',
    m.TaskItem: 'task__order', m.TaskAssignment: 'task__order', m.DailyAssignment: 'assignment__task__order',
    m.WorkResult: 'item__task__order', m.ResultCorrection: 'result__item__task__order',
    m.ShiftAssignment: 'assignment__task__order', m.WorkInterval: 'assignment__task__order',
    m.TimeCorrection: 'interval__assignment__task__order',
}


def active_employments():
    return Employment.objects.filter(
        user__is_active=True, hire_date__lte=timezone.localdate(), termination_date__isnull=True,
    ).order_by()


def internal_links():
    return m.AreaPosition.objects.filter(area__is_active=True).exclude(area__code='outsourcing')


def executable_items():
    """Внутренние позиции, включая уже выполненные и ожидающие разрешения."""
    return m.TaskItem.objects.filter(
        Q(task__is_rework=False, operation__position__order_id=F('task__order_id'),
          operation__area_id=F('task__area_id'), operation__external_processing__isnull=True)
        | Q(task__is_rework=True, task__rework__isnull=False, operation=None),
    ).exclude(operation__area__code='outsourcing')


def internal_remaining():
    return executable_items().filter(completed_quantity__lt=F('planned_quantity'))


class OrderAccess:
    def __init__(self, user_id):
        self.user_id = user_id

    @classmethod
    def for_user(cls, user):
        return cls(user.pk if getattr(user, 'is_authenticated', False) else None)

    def _employment(self):
        return active_employments().filter(user_id=self.user_id)

    @property
    def is_superuser(self):
        return self.user_id is not None and get_user_model().objects.filter(
            pk=self.user_id, is_active=True, is_superuser=True,
        ).exists()

    @property
    def roles(self):
        groups = self._employment().values('positions__group_id')
        markers = Group.permissions.through.objects.filter(
            Q(permission__content_type__app_label='equipment', permission__content_type__model='equipment',
              permission__codename__in=_EQUIPMENT_MARKERS)
            | Q(permission__content_type__app_label='orders', permission__content_type__model='productionorder',
                permission__codename__in=_ORDER_MARKERS),
            group_id__in=groups,
        ).values_list('group_id', 'permission__codename')
        by_group = defaultdict(set)
        for group, code in markers:
            by_group[group].add(code)
        # Как в EquipmentAccess, неоднозначная группа не даёт ни одной роли.
        codes = _EQUIPMENT_MARKERS | _ORDER_MARKERS
        return frozenset(codes[next(iter(values))] for values in by_group.values() if len(values) == 1)

    def _areas(self):
        return internal_links().filter(
            position_id__in=self._employment().values('positions'),
        ).values('area_id')

    def _members(self):
        workers = self._employment().filter(positions__in=internal_links().values('position_id')).values('user_id')
        return m.OrderMember.objects.filter(user_id__in=workers, joined_at__lte=timezone.now(), left_at=None)

    def filter_orders(self, queryset=None, *, category='view'):
        orders = m.ProductionOrder.objects.all() if queryset is None else queryset
        if category not in _CATEGORIES:
            return orders.none()
        if category not in _PERSONAL and self.is_superuser:
            return orders
        roles = self.roles
        if category == 'chat':
            return self._chat_orders(orders, roles)
        if any(category in _GRANTS.get(role, ()) for role in roles):
            return orders
        if category == 'calendar_orders' and roles & {CHIEF_DESIGNER, STOREKEEPER, INSPECTOR}:
            return orders
        scope = Q(pk__in=[])
        if DESIGNER in roles and (category in _TECHNICAL or category == 'calendar_orders'):
            scope |= Q(version__equipment__responsible_designer_id=self.user_id)
        if category in _WORKER:
            scope |= Q(pk__in=self._members().values('order_id'))
        return orders.filter(scope)

    def _chat_orders(self, orders, roles):
        if roles & _CHAT_LEADERS:
            return orders
        scope = Q(pk__in=self._members().values('order_id'))
        if DESIGNER in roles:
            scope |= Q(version__equipment__responsible_designer_id=self.user_id)
        if INSPECTOR in roles:
            scope |= Q(pk__in=m.Inspection.objects.values('order_id'))
        if STOREKEEPER in roles:
            # Те же складские полномочия, что в разделе готовой продукции.
            from warehouse.services.finished_equipment import _warehouse_scope

            employment = self._employment().select_related('user').first()
            if employment:
                receiving = _warehouse_scope(self, employment.user, WarehouseOperation.RECEIVE_GOODS)
                if receiving.filter(is_active=True).exists():
                    scope |= Q(status=S.ACCEPTED, stored_at=None)
                visible = _warehouse_scope(self, employment.user, WarehouseOperation.VIEW_GOODS)
                scope |= Q(
                    status__in=(S.STORED, S.SHIPPED),
                    finished_equipment__location__warehouse__in=visible,
                )
        return orders.filter(scope)

    def can_view(self, order_id, category='view'):
        return self.filter_orders(category=category).filter(pk=order_id).exists()

    def can_view_catalog(self):
        if self.is_superuser:
            return True
        roles = self.roles
        return DESIGNER in roles or any('view' in _GRANTS.get(role, ()) for role in roles) or self._areas().exists()

    def can_view_workspace(self):
        return self.is_superuser or self.has_work_area()

    def has_work_area(self):
        return self._areas().exists()

    def can_view_calendar(self):
        return self.can_view_catalog()

    def catalog_capabilities(self):
        return frozenset(self._grants(None) & {'create', 'customer'})

    def summaries(self):
        """Безопасный набор полей каталога, без примечаний и истории заказчика."""
        fields = ['pk', 'warehouse_order__number', 'equipment_name', 'status']
        if 'customer' in self._grants(None):
            fields.extend(['customer', 'planned_shipping', 'shipped_at'])
            return self.filter_orders(category='customer').values(*fields)
        return self.filter_orders().values(*fields)

    def _grants(self, order):
        if self.is_superuser:
            if order is not None and self._members().filter(order_id=order.pk).exists():
                return _ADMIN_GRANTS | _PERSONAL
            return _ADMIN_GRANTS
        roles = self.roles
        grants = set().union(*(_GRANTS.get(role, ()) for role in roles))
        if order is not None:
            if DESIGNER in roles and order.version.equipment.responsible_designer_id == self.user_id:
                grants.update(_TECHNICAL)
            if self._members().filter(order_id=order.pk).exists():
                grants.update(_WORKER)
            if 'chat' not in grants and roles & {DESIGNER, INSPECTOR, STOREKEEPER} and self._chat_orders(
                m.ProductionOrder.objects.filter(pk=order.pk), roles,
            ).exists():
                grants.add('chat')
        return grants

    @staticmethod
    def _valid(action, order):
        if action == 'convert_to_stock':
            return order.purpose == m.ProductionOrder.Purpose.CUSTOMER and not order.shipped_at and order.status != S.SHIPPED
        return action not in _STATES or order.status in _STATES[action]

    def capabilities(self, order_id=None):
        if order_id is None:
            return frozenset(self._grants(None) & {
                'create', 'analytics', 'manage_calendar', 'personal_time', 'manage_checklist', 'inspection',
                'manage_area_positions', 'shipping', 'receive', 'move_finished', 'ship', 'external_history',
            })
        order = m.ProductionOrder.objects.select_related('version__equipment').filter(pk=order_id).first()
        if order is None:
            return frozenset()
        return frozenset(a for a in self._grants(order) if self._valid(a, order))

    def allows(self, action, order_id=None):
        return action in self.capabilities(order_id)

    def require(self, action, order_id=None):
        if not self.allows(action, order_id):
            raise PermissionDenied('Недостаточно прав для действия с заказом.')

    def require_locked(self, action, order):
        """Для команд после lock_order, с сохранением ошибок состояния этапа 3."""
        if action not in self._grants(order):
            raise PermissionDenied('Действие с заказом запрещено.')
        if not self._valid(action, order):
            raise OrderServiceError('Действие недоступно в текущем состоянии заказа.')

    def require_related(self, order_id, model, *ids):
        path = _ORDER_PATH.get(model)
        if not path or not ids or any(type(pk) is not int or pk <= 0 for pk in ids):
            raise PermissionDenied('Не указан объект заказа.')
        if model.objects.filter(pk__in=ids, **{path: order_id}).count() != len(set(ids)):
            raise PermissionDenied('Объект не принадлежит заказу.')

    def own_assignments(self, order_id=None):
        assignments = m.TaskAssignment.objects.filter(
            task__order_id=F('member__order_id'),
            member__in=self._members(), task__area_id__in=self._areas(),
        )
        return assignments if order_id is None else assignments.filter(task__order_id=order_id)

    def own_results(self, order_id=None):
        return m.WorkResult.objects.filter(
            reported_by__in=self.own_assignments(order_id), item__task_id=F('reported_by__task_id'),
        ).exclude(item__operation__external_processing__isnull=False)

    def filter_tasks(self, order_id):
        tasks = m.WorkTask.objects.filter(order_id=order_id)
        if self.can_view(order_id, 'tasks'):
            return tasks
        return tasks.filter(pk__in=self.own_assignments(order_id).values('task_id'))

    def filter_intervals(self, order_id):
        intervals = m.WorkInterval.objects.filter(assignment__task__order_id=order_id)
        if self.can_view(order_id, 'personal_time'):
            return intervals
        return intervals.filter(user_id=self.user_id, assignment__in=self.own_assignments(order_id))

    def unfinished_own_assignments(self, order_id=None):
        return self.own_assignments(order_id).filter(
            finished_at=None, task_id__in=internal_remaining().values('task_id'),
        ).exclude(task__status=m.WorkTask.Status.COMPLETED).filter(Q(enabled=True) | Q(task__shared_queue=True))

    def worker_tasks(self, order_id, state='assigned'):
        """Личная очередь даже при совмещении с должностью руководителя."""
        if state == 'queue':
            return self.filter_available_tasks(order_id).exclude(
                pk__in=self.own_assignments(order_id).values('task_id'),
            )
        own = self.own_assignments(order_id)
        intervals = m.WorkInterval.objects.filter(assignment_id=OuterRef('pk'), user_id=self.user_id)
        active = intervals.filter(end=None).filter(Q(limit=None) | Q(limit__gt=timezone.now()))
        if state == 'completed':
            own = own.filter(finished_at__isnull=False)
        else:
            own = self.unfinished_own_assignments(order_id)
            if state == 'active':
                own = own.filter(Exists(active))
            elif state == 'paused':
                own = own.filter(Exists(intervals), ~Exists(active))
            elif state != 'assigned':
                raise OrderServiceError('Неизвестный раздел заданий.')
        return m.WorkTask.objects.filter(pk__in=own.values('task_id'))

    def _work_candidates(self, order_id):
        assigned = self.own_assignments(order_id).filter(enabled=True)
        return m.WorkTask.objects.filter(
            Q(Q(assignments__isnull=True) | Q(shared_queue=True), is_rework=False)
            | Q(pk__in=assigned.values('task_id')),
            order_id=order_id, order_id__in=self._members().values('order_id'), area_id__in=self._areas(),
            order__status__in=(S.RELEASED, S.PRODUCTION),
            order__released_at__isnull=False, order__released_by__isnull=False,
            status__in=(m.WorkTask.Status.PENDING, m.WorkTask.Status.STARTED),
        ).distinct()

    def filter_available_tasks(self, order_id, *, task_id=None, readiness=None):
        candidates = self._work_candidates(order_id)
        if task_id is not None:
            candidates = candidates.filter(pk=task_id)
        remaining = internal_remaining()
        permission = m.WorkTask.Permission
        pending = list(remaining.filter(
            task__in=candidates.filter(permission=permission.WHEN_READY),
            operation_id__isnull=False,
        ).values_list('task_id', 'operation_id'))
        ready = set()
        if pending:
            operations = (readiness if readiness is not None else _load_readiness(order_id)).operations
            ready = {
                task for task, operation in pending
                if (operations[operation].preauthorized_total or 0) > operations[operation].completed
            }
        return candidates.filter(
            Q(permission=permission.ALLOWED) | Q(permission=permission.WHEN_READY, pk__in=ready),
            pk__in=remaining.values('task_id'),
        )

    def can_work(self, order_id, task_id):
        return type(task_id) is int and self.filter_available_tasks(order_id, task_id=task_id).exists()

    def warehouses(self, order_id, operation):
        category = _WAREHOUSE.get(operation)
        if not category or not self.can_view(order_id, category):
            return Warehouse.objects.none()
        return self.warehouse_scope(operation)

    def warehouse_scope(self, operation):
        if operation not in _WAREHOUSE:
            return Warehouse.objects.none()
        if self.is_superuser:
            return Warehouse.objects.all()
        scopes = WarehouseAccess.objects.filter(
            position_id__in=self._employment().values('positions'), operation=operation,
            position__group__permissions__content_type__app_label='warehouse',
            position__group__permissions__content_type__model='warehouseaccess',
            position__group__permissions__codename=F('operation'),
        )
        if scopes.filter(warehouse=None).exists():
            return Warehouse.objects.all()
        return Warehouse.objects.filter(pk__in=scopes.values('warehouse_id'))

    def require_warehouse(self, order_id, operation, warehouse_id):
        if not self.warehouses(order_id, operation).filter(pk=warehouse_id).exists():
            raise PermissionDenied('Операция на этом складе недоступна.')


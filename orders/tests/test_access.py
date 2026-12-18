import re
from datetime import datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import PermissionDenied
from django.db import models
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.models import Equipment, EquipmentVersion, ProductionArea
from equipment.permissions import CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER, PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position, hire
from orders.models import (
    AreaPosition, ExternalProcessing, ExtraShift, OrderMember, OrderOperation, OrderPosition, ProductionOrder,
    TaskAssignment, WorkInterval, WorkResult, WorkTask,
)
from orders.services import (
    OrderAccess, authorize_tasks, create_order, edit_order, production_started_from_external_processing,
    production_started_from_task, record_result, release_order, start_task, transition_order,
)
from orders.services.exceptions import IntegrationRequired, OrderServiceError
from orders.services.schedule import start_overtime
from warehouse.models import Warehouse, WarehouseAccess, WarehouseOperation

from .test_services import setup_data


def employee(name, *positions):
    user = get_user_model().objects.create(username=name)
    hire(user, *positions)
    return user


def marked_position(name, marker):
    position, _ = Position.objects.get_or_create(name=name)
    position.group.permissions.add(Permission.objects.get(
        content_type__app_label='orders', content_type__model='productionorder', codename=marker,
    ))
    return position


class OrderAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setup_data(cls)
        cls.head = employee('head', create_position(PRODUCTION_HEAD))
        cls.deputy = employee('deputy', create_position(DEPUTY_PRODUCTION_HEAD))
        cls.chief = employee('chief', create_position(CHIEF_DESIGNER))
        cls.designer = employee('designer', create_position(DESIGNER))
        cls.store = marked_position('Кладовщик', 'order_role_storekeeper')
        cls.keeper = employee('keeper', cls.store)
        cls.quality = marked_position('ОТК', 'order_role_inspector')
        cls.inspector = employee('inspector', cls.quality)
        cls.turner = Position.objects.create(name='Токарь')
        AreaPosition.objects.create(area=cls.area, position=cls.turner)
        hire(cls.worker, cls.turner)
        Equipment.objects.filter(pk=cls.equipment.pk).update(responsible_designer=cls.designer)
        cls.order = create_order(actor=cls.director, equipment_id=cls.equipment.pk, number='1', purpose='stock')
        other = Equipment.objects.create(name='Другая', category=cls.equipment.category, created_by=cls.director)
        EquipmentVersion.objects.create(equipment=other, status='approved', created_by=cls.director)
        cls.other = create_order(actor=cls.technical, equipment_id=other.pk, number='2', purpose='stock')
        cls.member = OrderMember.objects.create(order=cls.order, user=cls.worker)
        cls.task = cls.order.tasks.get(assembly__source_id=cls.child.pk)
        cls.assignment = TaskAssignment.objects.create(task=cls.task, member=cls.member)
        cls.foreign = WorkTask.objects.create(order=cls.other, area=cls.area)
        cls.peer = employee('peer', cls.turner)
        member = OrderMember.objects.create(order=cls.order, user=cls.peer)
        cls.peer_task = cls.order.tasks.get(assembly__source_id=cls.root.pk)
        cls.peer_assignment = TaskAssignment.objects.create(task=cls.peer_task, member=member)
        cls.pk1 = cls.order.pk
        cls.pk2 = cls.other.pk

    def status(self, value):
        models.QuerySet.update(ProductionOrder.objects.filter(pk=self.pk1), status=value)

    def test_management(self):
        for user in (self.director, self.technical, self.head, self.deputy):
            with self.subTest(user=user):
                access = OrderAccess.for_user(user)
                self.assertEqual(access.filter_orders().count(), 2)
                rights = access.capabilities(self.pk1)
                self.assertTrue({'plan', 'customer', 'tasks', 'personal_time', 'technical'} <= rights)
                for action in ('manage_team', 'manage_tasks', 'authorize_tasks', 'correct_time', 'rework'):
                    self.assertEqual(action in rights, user != self.technical)
                self.assertTrue({'analytics', 'report', 'export'} <= rights)
                self.assertTrue(access.can_view(self.pk1, 'export'))
                for action in ('release', 'edit', 'create'):
                    self.assertEqual(action in rights, user in (self.director, self.technical))
                self.assertEqual('external_processing' in rights, user != self.head)
                self.assertEqual(access.filter_tasks(self.pk1).count(), 2)
                self.assertFalse(access.allows('unknown', self.pk1))

    def test_sidebar_order_links_follow_production_roles(self):
        admin = get_user_model().objects.create_superuser(username='navigation-admin')
        staff = get_user_model().objects.create_user(username='navigation-staff', is_staff=True)
        hire(staff)
        self.director.employments.get().positions.add(self.turner)
        entries = (
            ('equipment:catalog', 'Шаблоны оборудования', 'settings'),
            ('orders:catalog', 'Производственные заказы', 'clipboard-list'),
            ('orders:workspace', 'Моя работа', 'tools'),
            ('orders:production', 'Аналитика производства', 'chart-bar'),
            ('orders:calendar', 'Календарь производства', 'calendar'),
        )
        for user, visible in (
            (self.director, (0, 1, 2, 3, 4)),
            (self.technical, (0, 1, 3, 4)), (self.head, (0, 1, 3, 4)), (self.deputy, (0, 1, 3, 4)),
            (self.chief, (0, 1, 4)), (self.designer, (0, 1, 4)),
            (self.inspector, (1, 4)), (self.keeper, (1, 4)), (self.worker, (1, 2, 4)),
            (admin, (0, 1, 2, 3, 4)), (staff, ()),
        ):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(reverse('dashboard'))
                self.assertEqual(response.status_code, 200)
                sidebar = response.content.decode().split('<nav class="sidebar-nav">', 1)[1].split('</nav>', 1)[0]
                _, _, order_section = sidebar.partition('>Заказы</div>')
                group = order_section.split('</div>', 1)[0]
                expected = [(reverse(route), label, icon) for route, label, icon in (entries[i] for i in visible)]
                self.assertEqual(re.findall(r'href="([^"]+)" title="([^"]+)">\s*'
                                            r'<i class="ti ti-([^ ]+) nav-icon"', group), expected)
                self.assertEqual(group.count('<a '), len(expected))
        for route, _, _ in entries:
            self.assertEqual(self.client.get(reverse(route)).status_code, 403)

    def test_superuser_pages_and_administrative_data(self):
        admin = get_user_model().objects.create_superuser(username='erp-admin')
        self.client.force_login(admin)
        for route, args in (
            ('equipment:catalog', ()), ('orders:catalog', ()), ('orders:workspace', ()),
            ('orders:production', ()), ('orders:calendar', ()), ('orders:calendar_day', ()),
            ('orders:inspection_queue', ()), ('orders:configuration', ('checklist',)),
            ('orders:configuration', ('areas',)), ('orders:create', ()), ('orders:detail', (self.pk1,)),
            ('warehouse:finished', ()), ('warehouse:grade_matches', ()),
        ):
            with self.subTest(route=route, args=args):
                self.assertEqual(self.client.get(reverse(route, args=args)).status_code, 200)
        access = OrderAccess(admin.pk)
        self.assertFalse(access.roles)
        self.assertSetEqual(set(access.filter_orders()), {self.order, self.other})
        self.assertFalse(access.filter_orders(category='own_tasks').exists())
        self.assertFalse(self.client.get(reverse('orders:workspace')).context['orders'])
        response = self.client.get(reverse('orders:export_excel', args=[self.pk1]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b''.join(response.streaming_content).startswith(b'PK'))

    def test_superuser_administration_preserves_production_guards(self):
        admin = get_user_model().objects.create_superuser(username='production-admin')
        access = OrderAccess.for_user(admin)
        with self.assertRaises(OrderServiceError):
            access.require_locked('accept', self.order)
        with self.assertRaises(PermissionDenied):
            access.require_related(self.pk1, WorkTask, self.foreign.pk)
        order = release_order(actor=admin, order_id=self.pk1, expected_revision=self.order.revision)
        order = authorize_tasks(actor=admin, order_id=self.pk1, expected_revision=order.revision,
                                task_ids=[self.task.pk], permission=WorkTask.Permission.ALLOWED)
        args = {'actor': admin, 'order_id': self.pk1, 'expected_revision': order.revision}
        with self.assertRaises(PermissionDenied):
            start_task(task_id=self.task.pk, **args)
        with self.assertRaises(PermissionDenied):
            record_result(task_id=self.task.pk, item_id=self.task.items.first().pk, quantity=1, **args)
        with self.assertRaises(PermissionDenied):
            start_overtime(actor=admin, end=time(23))
        self.assertFalse(OrderMember.objects.filter(user=admin).exists())
        self.assertFalse(TaskAssignment.objects.filter(member__user=admin).exists())
        self.assertFalse(WorkInterval.objects.filter(user=admin).exists())
        self.assertFalse(WorkResult.objects.filter(reported_by__member__user=admin).exists())
        self.assertFalse(ExtraShift.objects.filter(user=admin).exists())

    def test_catalog_links_to_management_pages_follow_permissions(self):
        for user, visible in ((self.director, (True, True, True)), (self.inspector, (True, False, True)),
                              (self.worker, (False, False, False))):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(reverse('orders:catalog'))
                for url, allowed in zip((
                    reverse('orders:inspection_queue'), reverse('orders:configuration', args=['areas']),
                    reverse('orders:configuration', args=['checklist']),
                ), visible):
                    check_link = self.assertContains if allowed else self.assertNotContains
                    check_link(response, f'href="{url}"')

    def test_designer_scope_and_reassignment(self):
        access = OrderAccess.for_user(self.designer)
        self.assertEqual(list(access.filter_orders()), [self.order])
        self.assertEqual(OrderAccess.for_user(self.chief).filter_orders().count(), 2)
        self.assertEqual(access.capabilities(self.pk1), {'technical', 'assemblies', 'view', 'chat'})
        self.assertEqual(OrderAccess.for_user(self.chief).capabilities(self.pk1), {'technical', 'assemblies', 'view'})
        Equipment.objects.filter(pk=self.equipment.pk).update(responsible_designer=None)
        self.assertFalse(access.can_view(self.pk1))

    def test_customer_and_private_fields(self):
        edit_order(actor=self.director, order_id=self.pk1, expected_revision=1,
                   changes={'customer': 'Скрытый', 'notes': 'Скрытый'})
        for user in (self.worker, self.designer, self.chief):
            access = OrderAccess.for_user(user)
            self.assertFalse(access.filter_orders(category='customer').exists())
            self.assertNotIn('Скрытый', str(list(access.summaries())))
            self.assertFalse(access.can_view(self.pk1, 'export'))
        for user in (self.keeper, self.inspector, self.technical):
            self.assertEqual(OrderAccess.for_user(user).summaries().get(pk=self.pk1)['customer'], 'Скрытый')

    def test_quality_and_store(self):
        for user in (self.keeper, self.inspector):
            access = OrderAccess.for_user(user)
            self.assertFalse(access.filter_tasks(self.pk1).exists())
            rights = access.capabilities(self.pk1)
            self.assertTrue({'view', 'customer'} <= rights)
            self.assertFalse(rights & {'personal_time', 'plan', 'export', 'release', 'accept', 'receive', 'ship'})
            self.assertEqual('assemblies' in rights, user == self.inspector)
            self.assertEqual('stock' in rights, user == self.keeper)
        for state, action, actor in (
            ('production', 'submit_inspection', self.head), ('inspection', 'accept', self.inspector),
            ('inspection', 'return_to_production', self.inspector), ('accepted', 'receive', self.keeper),
            ('stored', 'ship', self.keeper),
        ):
            self.status(state)
            for user in (self.head, self.deputy, self.keeper, self.inspector, self.technical, self.director):
                allowed = user in (actor, self.director) or (actor == self.head and user == self.deputy)
                self.assertEqual(OrderAccess.for_user(user).allows(action, self.pk1), allowed)

    def test_combined_roles_preserve_scopes(self):
        access = OrderAccess.for_user(self.designer)
        self.designer.employments.get().positions.add(self.store, self.turner)
        self.assertTrue(access.can_view(self.pk2, 'customer'))
        self.assertTrue(access.can_view(self.pk1, 'assemblies'))
        self.assertFalse(access.can_view(self.pk2, 'assemblies'))
        self.assertFalse(access.filter_tasks(self.pk1).exists())
        OrderMember.objects.create(order=self.other, user=self.designer)
        self.assertTrue(access.can_view(self.pk2, 'assemblies'))
        self.assertFalse(access.can_view(self.pk1, 'own_time'))
        for order_id in (self.pk1, self.pk2):
            rights = access.capabilities(order_id)
            for category in ('view', 'customer', 'technical', 'assemblies', 'chat', 'own_time', 'tasks', 'export'):
                self.assertEqual(category in rights, access.can_view(order_id, category))

    def test_inheritance_and_unrelated_grants(self):
        parent = self.director.employments.get().positions.get()
        child = Position.objects.create(name='Экономист', parent=parent)
        user = employee('economist', child)
        self.assertTrue(user.groups.filter(pk=parent.group_id).exists())
        user.groups.add(self.store.group)
        user.user_permissions.add(*self.quality.group.permissions.all())
        OrderMember.objects.create(order=self.order, user=user)
        access = OrderAccess.for_user(user)
        self.assertFalse(access.filter_orders().exists())
        self.assertFalse(access.capabilities())
        child.group.permissions.add(*self.quality.group.permissions.all(), *self.store.group.permissions.all())
        self.assertFalse(access.roles)

    def test_no_valid_employment(self):
        admin = get_user_model().objects.create(username='disabled-admin', is_superuser=True, is_active=False)
        for user in (admin, AnonymousUser(), None):
            self.assertFalse(OrderAccess.for_user(user).filter_orders().exists())
        access = OrderAccess.for_user(self.worker)
        employment = self.worker.employments.get()
        employment.hire_date = timezone.localdate() + timedelta(days=1)
        employment.save()
        self.assertFalse(access.can_view(self.pk1))
        employment.hire_date = timezone.localdate()
        employment.save()
        self.assertTrue(access.can_view(self.pk1))
        employment.termination_date = timezone.localdate()
        employment.save()
        self.assertFalse(access.can_view(self.pk1))
        self.assertFalse(access.filter_tasks(self.pk1).exists())

    def test_worker_membership_area_and_reentry(self):
        access = OrderAccess.for_user(self.worker)
        self.assertEqual(list(access.filter_orders()), [self.order])
        self.assertEqual(list(access.filter_tasks(self.pk1)), [self.task])
        self.assertFalse(access.filter_tasks(self.pk2).exists())
        self.assertTrue({'availability', 'readiness', 'technical', 'chat'} <= access.capabilities(self.pk1))
        self.assertFalse(access.capabilities(self.pk1) & {'customer', 'personal_time', 'analytics', 'report'})
        employment = self.worker.employments.get()
        mill = Position.objects.create(name='Фрезеровщик')
        AreaPosition.objects.create(area=ProductionArea.objects.get(code='milling'), position=mill)
        employment.positions.set([mill])
        self.assertFalse(access.filter_tasks(self.pk1).exists())
        employment.positions.add(self.turner)
        self.assertTrue(access.filter_tasks(self.pk1).exists())
        self.member.left_at = timezone.now()
        self.member.save()
        self.assertFalse(access.can_view(self.pk1))
        self.assertFalse(access.allows('chat', self.pk1))
        OrderMember.objects.create(order=self.order, user=self.worker)
        self.assertTrue(access.can_view(self.pk1))
        self.assertFalse(access.filter_tasks(self.pk1).exists())

    def test_personal_time(self):
        for assignment in (self.assignment, self.peer_assignment):
            WorkInterval.objects.create(assignment=assignment, user=assignment.member.user, start=timezone.now())
        for user in (self.keeper, self.inspector, self.designer, self.chief):
            self.assertFalse(OrderAccess.for_user(user).filter_intervals(self.pk1).exists())
        access = OrderAccess.for_user(self.worker)
        self.assertEqual(access.filter_intervals(self.pk1).get().user, self.worker)
        self.assertEqual(OrderAccess.for_user(self.head).filter_intervals(self.pk1).count(), 2)
        self.member.left_at = timezone.now()
        self.member.save()
        self.assertFalse(access.filter_intervals(self.pk1).exists())

    def test_mixed_objects_and_foreign_processing(self):
        access = OrderAccess.for_user(self.director)
        access.require_related(self.pk1, WorkTask, self.task.pk, self.peer_task.pk)
        with self.assertRaises(PermissionDenied):
            access.require_related(self.pk1, WorkTask, self.task.pk, self.foreign.pk)
        operation = OrderOperation.objects.filter(position__order=self.order).first()
        processing = ExternalProcessing.objects.create(operation=operation)
        for model, obj in ((OrderOperation, operation), (OrderPosition, operation.position),
                           (TaskAssignment, self.assignment), (ExternalProcessing, processing)):
            with self.assertRaises(PermissionDenied):
                access.require_related(self.pk2, model, obj.pk)
        for user, pk in ((self.director, self.pk2), (self.head, self.pk1)):
            with self.assertRaises(PermissionDenied):
                production_started_from_external_processing(order_id=pk, processing_id=processing.pk,
                                                            expected_revision=1, actor=user)
        with self.assertRaisesMessage(OrderServiceError, 'не разрешено'):
            production_started_from_external_processing(order_id=self.pk1, processing_id=processing.pk,
                                                        expected_revision=1, actor=self.deputy)

    def test_task_start_limits(self):
        monday = timezone.make_aware(datetime(2035, 1, 1, 9))
        self.enterContext(patch('django.utils.timezone.now', return_value=monday))
        access = OrderAccess.for_user(self.worker)
        self.assertFalse(access.can_work(self.pk1, self.task.pk))
        release_order(order_id=self.pk1, expected_revision=1, actor=self.technical)
        for mode in WorkTask.Permission:
            self.task.permission = mode
            self.task.save()
            self.assertEqual(access.can_work(self.pk1, self.task.pk), mode != WorkTask.Permission.BLOCKED)
        self.task.permission = 'allowed'
        self.task.save()
        started = production_started_from_task(order_id=self.pk1, task_id=self.task.pk,
                                               actor=self.worker, expected_revision=2)
        self.assertEqual(started.status, 'production')
        for pk, task in ((self.pk1, self.peer_task), (self.pk2, self.task), (self.pk1, self.foreign)):
            with self.assertRaises(PermissionDenied):
                production_started_from_task(order_id=pk, task_id=task.pk, actor=self.worker, expected_revision=2)
        operation = self.task.items.get().operation
        ExternalProcessing.objects.create(operation=operation, status='sent', sent_at=timezone.now(), sent_by=self.deputy)
        self.assertFalse(access.can_work(self.pk1, self.task.pk))

    def test_service_denial_and_rollback(self):
        for revision in (1, 2):
            with self.assertRaises(PermissionDenied):
                transition_order(actor=self.worker, order_id=self.pk2, target='inspection', expected_revision=revision)
            with self.assertRaises(PermissionDenied):
                edit_order(actor=self.worker, order_id=self.pk2, expected_revision=revision, changes={'notes': 'Нет'})
        self.status('production')
        kwargs = dict(order_id=self.pk1, expected_revision=1, target='inspection')
        with self.assertRaises(PermissionDenied):
            transition_order(actor=self.technical, **kwargs)
        with self.assertRaises(IntegrationRequired):
            transition_order(actor=self.deputy, **kwargs)
        self.technical.employments.get().positions.set([self.quality])
        with self.assertRaises(PermissionDenied):
            edit_order(actor=self.technical, order_id=self.pk1, expected_revision=1, changes={'notes': 'Нет'})
        self.order.refresh_from_db()
        self.assertEqual((self.order.revision, self.order.notes, self.order.events.count()), (1, '', 1))

    def test_direct_warehouse_scope_even_for_directors(self):
        op = WarehouseOperation.VIEW_METAL
        saw = Warehouse.objects.get(code='saw')
        access = OrderAccess.for_user(self.director)
        self.assertFalse(access.warehouses(self.pk1, op).exists())
        child = Position.objects.create(name='Дочерняя должность', parent=self.store)
        self.director.employments.get().positions.add(child)
        self.assertTrue(self.director.groups.filter(pk=self.store.group_id).exists())
        self.assertFalse(access.warehouses(self.pk1, op).exists())
        self.director.employments.get().positions.add(Position.objects.get(name='Оператор пилы'))
        self.assertEqual(list(access.warehouses(self.pk1, op)), [saw])
        with self.assertRaises(PermissionDenied):
            access.require_warehouse(self.pk1, op, Warehouse.objects.get(code='laser').pk)
        access = OrderAccess.for_user(self.keeper)
        access.require_warehouse(self.pk1, op, saw.pk)
        self.assertFalse(access.warehouses(self.pk1, WarehouseOperation.INVENTORY).exists())
        WarehouseAccess.objects.filter(position=self.store, operation=op).delete()
        self.assertFalse(access.warehouses(self.pk1, op).exists())

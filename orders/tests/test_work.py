from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import PermissionDenied
from django.db import connection, models
from django.test import TestCase
from django.utils import timezone

from custom_user.models import Position
from equipment.models import Part, ProductionArea, ProductionOperation
from equipment.permissions import PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import (
    AreaPosition, OrderMember, OrderOperation, ProductionOrder, TaskAssignment, TaskItem,
    WorkInterval, WorkResult, WorkTask,
)
from orders.services import (
    OrderAccess, add_members, assign_tasks, available_employees, create_order,
    generate_order_work, member_areas, release_order, remove_members, team_members,
)
from orders.services.exceptions import OrderConflict, OrderServiceError
from warehouse.models import Order

from .test_access import employee
from .test_services import setup_data


class WorkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setup_data(cls)
        cls.head = employee('head', create_position(PRODUCTION_HEAD))
        cls.laser = ProductionArea.objects.get(code='laser_cutting')
        cls.bend = ProductionArea.objects.get(code='bending')
        cls.operator = Position.objects.get(name='Оператор лазера')
        cls.extra = Position.objects.create(name='Совмещение')
        cls.turner = Position.objects.create(name='Токарь')
        for area, position in [(cls.bend, cls.extra), (cls.area, cls.turner)]:
            AreaPosition.objects.create(area=area, position=position)
        cls.auto = employee('auto', cls.operator, cls.extra)
        cls.one = employee('one', cls.turner)
        cls.two = employee('two', cls.turner)
        cls.part.drawing_number = 'А-1'
        cls.part.save()
        other = Part.objects.create(version=cls.version, assembly_unit=cls.root, name='Другая',
                                    drawing_number='А-1', quantity=5)
        for part, area in [(cls.part, cls.laser), (cls.part, cls.laser), (other, cls.laser),
                           (cls.unknown, cls.bend), (other, ProductionArea.objects.get(code='outsourcing'))]:
            ProductionOperation.objects.create(part=part, area=area, work_description='Резка')

    def create(self, number='П'):
        return create_order(actor=self.technical, number=number, equipment_id=self.equipment.pk, purpose='stock')

    def command(self, fn, **kwargs):
        self.order = fn(actor=self.head, order_id=self.order.pk, expected_revision=self.order.revision, **kwargs)

    def test_seed_exact_existing_only(self):
        seed = import_module('orders.migrations.0004_area_positions').seed_area_positions
        saw = Position.objects.get(name='Оператор пилы')
        self.assertEqual(saw.area_links.get().area.code, 'preparation')
        saw.area_links.all().delete()
        Position.objects.filter(pk=saw.pk).update(name='Оператор пилы 2')
        seed(apps, connection.schema_editor())
        self.assertFalse(saw.area_links.exists())
        self.assertFalse(Position.objects.filter(name='Оператор пилы').exists())
        Position.objects.filter(pk=saw.pk).update(name=saw.name)
        for _ in range(2):
            seed(apps, connection.schema_editor())
        self.assertEqual(saw.area_links.get().area.code, 'preparation')
        self.assertEqual(self.operator.area_links.get().area, self.laser)

    def test_groups_and_snapshot(self):
        order = self.create()
        self.assertEqual(order.tasks.count(), 5)
        self.assertEqual(OrderOperation.objects.count(), 7)
        self.assertEqual(TaskItem.objects.count(), 6)
        self.assertEqual(order.tasks.get(assembly=None).area, self.bend)
        self.assertFalse(order.tasks.exclude(status='pending', permission='blocked').exists())
        self.assertFalse(TaskItem.objects.exclude(completed_quantity=0).exists())
        self.assertFalse(TaskAssignment.objects.exists())
        self.assertFalse(TaskItem.objects.filter(operation__area__code='outsourcing').exists())
        self.assertFalse(TaskItem.objects.filter(operation__position__kind='component').exists())
        self.assertEqual(order.tasks.get(area=self.area, assembly__source_id=self.root.pk).items.get().planned_quantity, 2)
        tasks = order.tasks.filter(area=self.laser)
        self.assertEqual(tasks.count(), 2)
        items = tasks.get(assembly__source_id=self.child.pk).items.all()
        self.assertEqual(list(items.values_list('planned_quantity', flat=True)), [24, 24])
        self.assertEqual(tasks.get(assembly__source_id=self.root.pk).items.get().planned_quantity, 10)
        position = items.first().operation.position
        self.assertEqual(position.drawing_number, 'А-1')
        self.assertEqual(position.requirement.blank_length_mm, 350)
        self.assertEqual(position.technical_data['material_snapshot']['name'], 'Материал при утверждении')

    def test_auto_team_direct_active_required_only(self):
        future = employee('future', self.operator)
        future.employments.update(hire_date=timezone.localdate() + timedelta(days=1))
        former = employee('former', self.operator)
        former.employments.update(termination_date=timezone.localdate())
        inactive = employee('inactive', self.operator)
        inactive.is_active = False
        inactive.save()
        employee('child', Position.objects.create(name='Дочерняя', parent=self.operator))
        tube = Position.objects.create(name='Труборез')
        AreaPosition.objects.create(area=ProductionArea.objects.get(code='tube_cutting'), position=tube)
        employee('unneeded', tube, self.turner)
        order = self.create()
        member = team_members(actor=self.technical, order_id=order.pk).get()
        self.assertTrue(member.automatic)
        self.assertEqual(member.user, self.auto)
        self.assertCountEqual(available_employees(actor=self.head, order_id=order.pk).values_list('username', flat=True),
                              ['one', 'two', 'unneeded'])
        params = dict(actor=self.head, order_id=order.pk, member_id=member.pk)
        self.assertCountEqual(member_areas(**params), [self.laser, self.bend])
        self.extra.area_links.all().delete()
        self.assertEqual(list(member_areas(**params)), [self.laser])
        ProductionArea.objects.filter(pk=self.laser.pk).update(is_active=False)
        self.assertFalse(member_areas(**params).exists())
        self.assertFalse(OrderAccess.for_user(self.auto).can_view(order.pk))

    def test_preparation_and_tube_only_when_required(self):
        tube = Position.objects.create(name='Труборез')
        area = ProductionArea.objects.get(code='tube_cutting')
        AreaPosition.objects.create(position=tube, area=area)
        saw = Position.objects.get(name='Оператор пилы')
        first = employee('saw', saw)
        second = employee('tube', tube)
        self.assertFalse(self.create().members.filter(user__in=[first, second]).exists())
        for target in [area, saw.area_links.get().area]:
            ProductionOperation.objects.create(part=self.part, area=target)
        self.assertCountEqual(self.create('2').members.values_list('user_id', flat=True),
                              [first.pk, second.pk, self.auto.pk])

    def test_bulk_and_queue(self):
        self.order = self.create()
        self.command(add_members, user_ids=[self.one.pk, self.two.pk, self.one.pk])
        tasks = self.order.tasks.filter(area=self.area)
        ids = list(tasks.values_list('pk', flat=True))
        members = list(self.order.members.filter(automatic=False).values_list('pk', flat=True))
        self.assertEqual(len(members), 2)
        self.command(assign_tasks, task_ids=ids, member_ids=members)
        self.assertEqual(TaskAssignment.objects.count(), 4)
        with self.assertRaises(OrderServiceError):
            self.command(assign_tasks, task_ids=ids, member_ids=members)
        self.order = release_order(actor=self.director, order_id=self.order.pk, expected_revision=self.order.revision)
        self.assertFalse(self.order.tasks.exclude(permission='blocked', status='pending').exists())
        queue = OrderAccess.for_user(self.auto)
        self.assertFalse(queue.filter_available_tasks(self.order.pk).exists())
        self.order.tasks.update(permission='allowed')
        self.assertEqual(queue.filter_available_tasks(self.order.pk).count(), 3)
        for user in (self.one, self.two):
            self.assertCountEqual(OrderAccess.for_user(user).filter_available_tasks(self.order.pk), tasks)
        third = employee('third', self.operator)
        access = OrderAccess.for_user(third)
        self.assertFalse(access.filter_available_tasks(self.order.pk).exists())
        models.QuerySet.update(ProductionOrder.objects.filter(pk=self.order.pk), status='production')
        self.command(add_members, user_ids=third.pk)
        task = self.order.tasks.filter(area=self.laser).first()
        self.assertTrue(access.can_work(self.order.pk, task.pk))
        self.command(assign_tasks, task_ids=task.pk, member_ids=self.order.members.get(user=self.auto).pk)
        self.assertFalse(access.can_work(self.order.pk, task.pk))

    def test_rejected_batches_and_permissions(self):
        self.order = self.create()
        other = self.create('2')
        member = self.order.members.get()
        task = self.order.tasks.filter(area=self.laser).first()
        for fn, args in [(add_members, dict(user_ids=self.one.pk)), (remove_members, dict(member_ids=member.pk)),
                         (assign_tasks, dict(task_ids=task.pk, member_ids=member.pk)), (generate_order_work, {})]:
            with self.assertRaises(PermissionDenied):
                fn(actor=self.technical, order_id=self.order.pk, expected_revision=1, **args)
        with self.assertRaises(PermissionDenied):
            team_members(actor=self.auto, order_id=self.order.pk)
        with self.assertRaises(PermissionDenied):
            available_employees(actor=self.technical, order_id=self.order.pk)
        with self.assertRaises(OrderServiceError):
            self.command(add_members, user_ids=[self.one.pk, self.auto.pk])
        with self.assertRaises(PermissionDenied):
            self.command(assign_tasks, task_ids=task.pk, member_ids=other.members.get().pk)
        with self.assertRaises(PermissionDenied):
            self.command(assign_tasks, task_ids=[task.pk, other.tasks.first().pk], member_ids=member.pk)
        with self.assertRaises(OrderServiceError):
            self.command(assign_tasks, task_ids=[task.pk, self.order.tasks.filter(area=self.area).first().pk],
                         member_ids=member.pk)
        self.auto.employments.update(termination_date=timezone.localdate())
        with self.assertRaises(OrderServiceError):
            self.command(assign_tasks, task_ids=task.pk, member_ids=member.pk)
        self.assertFalse(TaskAssignment.objects.exists())
        self.assertEqual(self.order.members.count(), 1)
        self.order.refresh_from_db()
        self.assertEqual(self.order.revision, 1)

    def test_history_and_regeneration(self):
        self.order = self.create()
        task = self.order.tasks.get(area=self.bend)
        member = self.order.members.get()
        self.command(assign_tasks, task_ids=task.pk, member_ids=member.pk)
        with self.assertRaises(OrderConflict):
            remove_members(actor=self.head, order_id=self.order.pk, expected_revision=1, member_ids=member.pk)
        with self.assertRaises(OrderServiceError):
            self.command(remove_members, member_ids=member.pk)
        assignment = task.assignments.get()
        interval = WorkInterval.objects.create(assignment=assignment, user=self.auto,
                                               start=timezone.now() - timedelta(hours=1))
        task.status = 'completed'
        task.save()
        item = task.items.get()
        item.completed_quantity = 1
        item.save()
        WorkResult.objects.create(item=item, reported_by=assignment, quantity=1)
        with self.assertRaises(OrderServiceError):
            self.command(remove_members, member_ids=member.pk)
        interval.end = timezone.now()
        interval.save()
        self.command(remove_members, member_ids=member.pk)
        revision = self.order.revision
        self.command(generate_order_work)
        self.assertEqual(self.order.revision, revision)
        self.assertFalse(self.order.members.filter(left_at=None).exists())
        self.command(add_members, user_ids=self.auto.pk)
        self.assertEqual(self.order.members.count(), 2)
        self.assertFalse(OrderAccess.for_user(self.auto).filter_tasks(self.order.pk).exists())
        self.assertEqual(assignment.intervals.get().end, interval.end)
        self.assertEqual(assignment.results.get().item.completed_quantity, 1)
        self.assertEqual(task.items.count(), 1)

    def test_old_order_and_partial_backfill(self):
        with patch('orders.services.creation._generate'):
            self.order = self.create()
        ProductionOperation.objects.filter(area=self.laser).update(work_description='Изменено')
        self.command(generate_order_work)
        self.assertEqual(self.order.members.count(), 1)
        self.assertEqual(self.order.tasks.count(), 5)
        task = self.order.tasks.get(area=self.laser, assembly__source_id=self.child.pk)
        task.items.first().delete()
        self.command(generate_order_work)
        self.command(generate_order_work)
        self.assertEqual(task.items.count(), 2)
        self.assertEqual(task.items.first().operation.description, 'Резка')
        self.assertEqual(TaskItem.objects.count(), 6)
        self.assertEqual(self.order.events.filter(action='work_generated').count(), 2)

    def test_rollback(self):
        counts = {model: model.objects.count() for model in (
            Order, ProductionOrder, OrderMember, OrderOperation, WorkTask, TaskItem,
        )}
        with patch('orders.services.generation.TaskItem.objects.create', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.create()
        for model, count in counts.items():
            self.assertEqual(model.objects.count(), count, model.__name__)

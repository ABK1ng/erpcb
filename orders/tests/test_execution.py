from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from itertools import count
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, models
from django.test import TestCase, TransactionTestCase

from custom_user.models import Position
from equipment.models import Part, ProductionOperation
from equipment.permissions import PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import (
    AreaPosition, ExternalProcessing, Inspection, ProductionOrder, ResultCorrection,
    WorkInterval, WorkResult,
)
from orders.services import (
    OrderAccess, add_members, assign_tasks, authorize_tasks, correct_result, create_order,
    finish_work, pause_task, plan_external, record_result, release_order, resume_task, start_task,
)
from orders.services.exceptions import OrderConflict, OrderServiceError

from .test_access import employee
from .test_services import setup_data


class ExecutionFixture:
    def setUp(self):
        self.now = datetime(2035, 1, 1, 7, tzinfo=ZoneInfo('Europe/Moscow'))
        ticks = count()
        self.clock = self.enterContext(patch('django.utils.timezone.now',
                                             side_effect=lambda: self.now + timedelta(milliseconds=next(ticks))))
        setup_data(self)
        self.head = employee('head', create_position(PRODUCTION_HEAD))
        position = Position.objects.create(name='Исполнитель')
        AreaPosition.objects.create(position=position, area=self.area)
        self.one = employee('one', position)
        self.two = employee('two', position)
        part = Part.objects.create(version=self.version, assembly_unit=self.child, name='Вторая', quantity=1)
        ProductionOperation.objects.create(part=part, area=self.area)
        self.prepare('A')

    def prepare(self, number):
        self.order = create_order(actor=self.director, number=number, equipment_id=self.equipment.pk, purpose='stock')
        self.task = self.order.tasks.get(assembly__source_id=self.root.pk)
        self.group = self.order.tasks.get(assembly__source_id=self.child.pk)
        self.item = self.task.items.get()
        self.call(add_members, self.head, user_ids=[self.one.pk, self.two.pk])

    def call(self, command, actor=None, **kwargs):
        self.order = command(actor=actor or self.one, order_id=self.order.pk,
                             expected_revision=self.order.revision, **kwargs)

    def allow(self):
        self.call(release_order, self.director)
        self.call(authorize_tasks, self.head, task_ids=[self.task.pk, self.group.pk], permission='allowed')

    def together(self):
        self.allow()
        self.call(assign_tasks, self.head, task_ids=self.task.pk,
                  member_ids=list(self.order.members.values_list('pk', flat=True)))
        for user in (self.one, self.two):
            self.call(start_task, user, task_id=self.task.pk)

    def report(self, quantity, actor=None, **kwargs):
        self.call(record_result, actor, task_id=self.task.pk, item_id=self.item.pk, quantity=quantity, **kwargs)

    def queue(self, state, user=None):
        return OrderAccess.for_user(user or self.one).worker_tasks(self.order.pk, state)


class ExecutionTests(ExecutionFixture, TestCase):
    def test_permission_modes_batch_and_revocation(self):
        args = dict(task_ids=self.task.pk, permission='allowed')
        with self.assertRaises(OrderServiceError):
            self.call(authorize_tasks, self.head, **args)
        self.call(release_order, self.director)
        for user in (self.one, self.technical):
            with self.assertRaises(PermissionDenied):
                self.call(authorize_tasks, user, **args)
        self.call(authorize_tasks, self.head, task_ids=self.task.pk, permission='when_ready')
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=self.task.pk)
        self.assertFalse(self.queue('queue').exists())
        self.call(authorize_tasks, self.head, **args)
        self.assertEqual(list(self.queue('queue')), [self.task])
        self.call(start_task, task_id=self.task.pk)
        self.call(authorize_tasks, self.head, task_ids=self.task.pk, permission='blocked')
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        with self.assertRaises(PermissionDenied):
            self.report(1)
        with self.assertRaises(PermissionDenied):
            self.call(resume_task, task_id=self.task.pk)

    def test_claim_pause_resume_and_roles(self):
        self.allow()
        self.assertCountEqual(self.queue('queue'), [self.task, self.group])
        self.call(start_task, task_id=self.task.pk)
        self.assertEqual(self.order.status, 'production')
        self.assertEqual(self.order.started_at, WorkInterval.objects.get().start)
        self.assertEqual(self.task.assignments.get().member.user, self.one)
        self.assertEqual(list(self.queue('assigned')), [self.task])
        self.assertEqual(list(self.queue('active')), [self.task])
        self.assertEqual(list(self.queue('queue', self.two)), [self.group])
        with self.assertRaises(PermissionDenied):
            self.call(start_task, self.two, task_id=self.task.pk)
        self.call(pause_task, task_id=self.task.pk)
        self.assertEqual(list(self.queue('paused')), [self.task])
        with self.assertRaises(PermissionDenied):
            self.report(1)
        self.call(resume_task, task_id=self.task.pk)
        self.assertEqual(WorkInterval.objects.count(), 2)
        self.assertEqual(self.order.events.filter(action='transition', after__status='production').count(), 1)
        self.one.employments.get().positions.clear()
        self.assertFalse(self.queue('active').exists())
        with self.assertRaises(PermissionDenied):
            self.report(1)

    def test_switch_across_orders_and_rollback(self):
        self.allow()
        self.call(start_task, task_id=self.task.pk)
        first, task, item = self.order, self.task, self.item
        self.prepare('B')
        self.allow()
        with self.assertRaises(PermissionDenied):
            self.call(authorize_tasks, self.head, task_ids=[self.task.pk, task.pk], permission='blocked')
        with patch('orders.services.execution._start_production', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.call(start_task, task_id=self.task.pk)
        self.assertFalse(self.task.assignments.exists())
        self.assertEqual(WorkInterval.objects.get(end=None).assignment.task, task)
        self.call(start_task, task_id=self.task.pk)
        with self.assertRaises(PermissionDenied):
            self.call(record_result, task_id=self.task.pk, item_id=item.pk, quantity=1)
        self.assertEqual(WorkInterval.objects.get(end=None).assignment.task, self.task)
        self.assertEqual(WorkInterval.objects.get(assignment__task=task).end, WorkInterval.objects.get(end=None).start)
        with self.assertRaises(OrderConflict):
            resume_task(actor=self.one, order_id=first.pk, expected_revision=first.revision, task_id=task.pk)
        first.refresh_from_db()
        self.order = first
        self.call(resume_task, task_id=task.pk)
        self.assertEqual(WorkInterval.objects.get(end=None).assignment.task, task)

    def test_group_partial_and_plan(self):
        self.allow()
        self.call(start_task, task_id=self.group.pk)
        a, b = self.group.items.order_by('planned_quantity')
        for value in (0, -1, True, 1.5, a.planned_quantity + 1):
            with self.assertRaises(OrderServiceError):
                self.call(record_result, task_id=self.group.pk, item_id=a.pk, quantity=value)
        self.call(record_result, task_id=self.group.pk, item_id=a.pk, quantity=a.planned_quantity)
        self.call(record_result, task_id=self.group.pk, item_id=b.pk, quantity=1)
        with self.assertRaises(OrderServiceError):
            self.call(record_result, task_id=self.group.pk, item_id=b.pk, quantity=b.planned_quantity)
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, 'started')
        self.call(record_result, task_id=self.group.pk, item_id=b.pk, quantity=b.planned_quantity - 1)
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, 'completed')
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

    def test_individual_finish_and_shared_output(self):
        self.together()
        joint = uuid4()
        revision = self.order.revision
        self.report(1, joint_id=joint)
        with self.assertRaises(OrderConflict):
            self.report(1, self.two, joint_id=str(joint))
        with self.assertRaises(OrderConflict):
            record_result(actor=self.one, order_id=self.order.pk, expected_revision=revision,
                          task_id=self.task.pk, item_id=self.item.pk, quantity=1)
        self.call(finish_work, task_id=self.task.pk)
        self.assertEqual(list(self.queue('completed')), [self.task])
        self.assertEqual(WorkInterval.objects.get(end=None).user, self.two)
        self.report(1, self.two)
        self.assertEqual(self.item.results.count(), 2)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

    def test_corrections_and_reopen(self):
        self.together()
        self.report(2, joint_id=uuid4())
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        result = self.item.results.get()
        args = dict(result_id=result.pk, reason='Опечатка')
        with self.assertRaises(PermissionDenied):
            self.call(correct_result, self.two, quantity=0, **args)
        self.call(correct_result, quantity=0, **args)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'started')
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        self.call(correct_result, self.head, quantity=1, **args)
        result.refresh_from_db()
        self.assertEqual(result.quantity, 2)
        self.assertEqual(list(result.corrections.order_by('pk').values_list('previous_quantity', 'quantity', 'author')),
                         [(2, 0, self.one.pk), (0, 1, self.head.pk)])
        with self.assertRaises(ValidationError):
            result.corrections.update(quantity=0)
        self.call(start_task, task_id=self.task.pk)
        self.report(1)
        with self.assertRaises(OrderServiceError):
            self.call(correct_result, quantity=2, **args)
        self.assertEqual(ResultCorrection.objects.count(), 2)

    def test_lifecycle_and_inspection_history(self):
        self.allow()
        self.call(start_task, task_id=self.task.pk)
        self.report(2)
        args = dict(result_id=self.item.results.get().pk, reason='Опечатка', quantity=1)
        models.QuerySet.update(ProductionOrder.objects.filter(pk=self.order.pk), status='inspection')
        with self.assertRaises(PermissionDenied):
            self.call(correct_result, **args)
        self.call(correct_result, self.head, **args)
        Inspection.objects.create(order=self.order, number=1, submitted_by=self.head)
        models.QuerySet.update(ProductionOrder.objects.filter(pk=self.order.pk), status='production')
        with self.assertRaises(PermissionDenied):
            self.call(correct_result, **dict(args, quantity=0))

    def test_conflict_with_assembly(self):
        self.allow()
        self.call(start_task, task_id=self.group.pk)
        item = self.group.items.first()
        self.call(record_result, task_id=self.group.pk, item_id=item.pk, quantity=1)
        self.call(start_task, task_id=self.task.pk)
        self.report(1)
        args = dict(result_id=item.results.get().pk, quantity=0, reason='Ошибка')
        with self.assertRaises(OrderServiceError):
            self.call(correct_result, **args)
        self.call(correct_result, self.head, **args)

    def test_external_processing(self):
        self.allow()
        ExternalProcessing.objects.create(operation=self.item.operation, status='planned')
        self.assertEqual(list(self.queue('queue')), [self.group])
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=self.task.pk)


class ConcurrentExecutionTests(ExecutionFixture, TransactionTestCase):
    def race(self, inputs, operation):
        barrier = Barrier(2)

        def submit(value):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                operation(value)
                return 'ok'
            except OrderConflict:
                return 'conflict'
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, inputs))

    def test_concurrent_starts(self):
        self.allow()
        first = self.order, self.task
        self.prepare('B')
        self.allow()

        def start(pair):
            order, task = pair
            start_task(actor=self.one, order_id=order.pk, expected_revision=order.revision, task_id=task.pk)

        outcomes = self.race([first, (self.order, self.task)], start)
        self.assertIn('ok', outcomes)
        self.assertEqual(WorkInterval.objects.filter(end=None).count(), 1)
        self.assertEqual(WorkInterval.objects.count(), outcomes.count('ok'))

    def test_start_against_external_selection(self):
        self.allow()
        args = dict(order_id=self.order.pk, expected_revision=self.order.revision)

        def execute(internal):
            if internal:
                start_task(actor=self.one, task_id=self.task.pk, **args)
            else:
                plan_external(actor=self.technical, operation_ids=self.item.operation_id, **args)

        self.assertCountEqual(self.race([True, False], execute), ['ok', 'conflict'])
        self.assertEqual(WorkInterval.objects.count() + ExternalProcessing.objects.count(), 1)

    def test_same_item(self):
        self.together()

        def report(user):
            record_result(actor=user, order_id=self.order.pk, expected_revision=self.order.revision,
                          task_id=self.task.pk, item_id=self.item.pk, quantity=2)

        self.assertCountEqual(self.race([self.one, self.two], report), ['ok', 'conflict'])
        self.item.refresh_from_db()
        self.assertEqual(self.item.completed_quantity, 2)
        self.assertEqual(self.item.results.count(), 1)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

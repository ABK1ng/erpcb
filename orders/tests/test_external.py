from django.core.exceptions import PermissionDenied
from django.test import TestCase

from equipment.models import Part, ProductionArea, ProductionOperation
from equipment.permissions import DEPUTY_PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import ExternalProcessing, OrderOperation, WorkInterval, WorkResult
from orders.services import (
    create_order, plan_external, production_started_from_external_processing,
    record_result, release_order, return_external, send_external, start_task,
)
from orders.services.exceptions import OrderConflict, OrderServiceError

from .test_access import employee
from .test_execution import ExecutionFixture


class ExternalTests(ExecutionFixture, TestCase):
    def test_single_and_repeats(self):
        args = dict(operation_ids=self.item.operation_id)
        deputy = employee('deputy', create_position(DEPUTY_PRODUCTION_HEAD))
        for actor in (self.one, self.head):
            with self.assertRaises(PermissionDenied):
                self.call(plan_external, actor, **args)
        with self.assertRaises(TypeError):
            self.call(plan_external, deputy, quantity=1, **args)
        self.call(plan_external, deputy, **args)
        self.assertEqual(self.order.status, 'preparation')
        with self.assertRaises(OrderServiceError):
            self.call(send_external, deputy, **args)
        self.call(release_order, self.director)
        processing = ExternalProcessing.objects.get()
        self.call(production_started_from_external_processing, self.technical, processing_id=processing.pk)
        processing.refresh_from_db()
        self.assertEqual(processing.sent_by, self.technical)
        self.assertEqual(self.order.status, 'production')
        self.assertEqual(self.order.started_at, processing.sent_at)
        for command in (plan_external, send_external):
            with self.assertRaises(OrderServiceError):
                self.call(command, deputy, **args)
        revision = self.order.revision
        self.call(return_external, deputy, **args)
        with self.assertRaises(OrderConflict):
            return_external(actor=deputy, order_id=self.order.pk, expected_revision=revision, **args)
        with self.assertRaises(OrderServiceError):
            self.call(return_external, deputy, **args)
        self.item.refresh_from_db()
        self.task.refresh_from_db()
        processing.refresh_from_db()
        self.assertEqual(processing.returned_by, deputy)
        self.assertEqual(self.item.completed_quantity, 2)
        self.assertEqual(self.task.status, 'completed')
        self.assertEqual(self.order.events.filter(action='external_processing').count(), 3)
        self.assertFalse(WorkResult.objects.exists())
        self.assertFalse(WorkInterval.objects.exists())

    def test_mixed_group(self):
        self.allow()
        external, internal = self.group.items.order_by('pk')
        args = dict(operation_ids=external.operation_id)
        self.call(plan_external, self.technical, **args)
        self.assertIn(self.group, self.queue('queue'))
        self.call(start_task, task_id=self.group.pk)
        with self.assertRaises(PermissionDenied):
            self.call(record_result, task_id=self.group.pk, item_id=external.pk, quantity=1)
        self.call(send_external, self.technical, **args)
        self.call(record_result, task_id=self.group.pk, item_id=internal.pk, quantity=internal.planned_quantity)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        self.assertNotIn(self.group, self.queue('assigned'))
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, 'started')
        self.call(return_external, self.technical, **args)
        self.group.refresh_from_db()
        self.assertEqual(self.group.status, 'completed')

    def test_started_and_foreign_batch(self):
        foreign = self.item.operation_id
        self.prepare('Б')
        self.allow()
        other = self.group.items.first().operation_id
        with self.assertRaises(PermissionDenied):
            self.call(plan_external, self.director, operation_ids=[other, foreign])
        self.call(start_task, task_id=self.task.pk)
        for count in range(2):
            if count:
                self.report(1)
            with self.assertRaises(OrderServiceError):
                self.call(plan_external, self.technical, operation_ids=[other, self.item.operation_id])
            self.assertFalse(ExternalProcessing.objects.exists())
        self.call(plan_external, self.director, all_eligible=True)
        self.assertEqual(ExternalProcessing.objects.count(), 2)
        self.assertNotIn(self.group, self.queue('queue'))
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=self.group.pk)

    def test_drawings_and_bulk(self):
        for node in (self.root, self.child):
            part = Part.objects.create(version=self.version, assembly_unit=node, name='Вал',
                                       drawing_number='В-1', quantity=3)
            for code in ('milling', 'bending'):
                ProductionOperation.objects.create(part=part, area=ProductionArea.objects.get(code=code))
        self.order = create_order(actor=self.director, number='В', equipment_id=self.equipment.pk, purpose='stock')
        operations = OrderOperation.objects.filter(position__order=self.order)
        first, second = operations.filter(area__code='milling').order_by('pk')
        with self.assertRaises(OrderServiceError):
            self.call(plan_external, self.technical, operation_ids=[first.pk, operations.get(
                position=first.position, area__code='bending').pk])
        self.call(plan_external, self.technical, operation_ids=first.pk)
        self.assertFalse(ExternalProcessing.objects.filter(operation=second).exists())
        self.call(plan_external, self.technical, all_eligible=True)
        self.assertEqual(ExternalProcessing.objects.count(), 5)
        self.call(release_order, self.director)
        self.call(send_external, self.technical, operation_ids=[first.pk, second.pk])
        self.call(send_external, self.technical, all_eligible=True)
        self.call(return_external, self.director, all_eligible=True)
        self.assertCountEqual([first.taskitem.completed_quantity, second.taskitem.completed_quantity], [6, 18])
        self.assertFalse(operations.filter(area__code='bending', taskitem__completed_quantity__gt=0).exists())

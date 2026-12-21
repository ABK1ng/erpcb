from datetime import date

from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import ProtectedError
from django.test import TestCase

from equipment.models import ProductionOperation
from orders.models import ChecklistItem, Inspection, InspectionResult
from orders.services import (
    add_inspection_remark, add_members, allocate_component, authorize_tasks, confirm_inspection_remark,
    create_order, create_rework, finish_inspection, inspection_checklist, order_inspections,
    plan_external, record_inspection_result, record_result, release_order, return_external,
    save_checklist_item, send_external, start_inspection, start_task, submit_inspection,
)
from orders.services.exceptions import OrderConflict, OrderServiceError
from warehouse.models import GoodsMovement, Warehouse

from .test_access import employee, marked_position
from .test_execution import ExecutionFixture


class InspectionFixture(ExecutionFixture):
    def setUp(self):
        super().setUp()
        ProductionOperation.objects.create(part=self.unknown, area=self.area)
        self.inspector = employee('inspector-62', marked_position('Инспектор ОТК 6.2', 'order_role_inspector'))
        self.warehouse = Warehouse.objects.create(name='Склад 6.2', code='stage62', kind='mixed')
        self.make_order('6.2')

    def make_order(self, number, *, customer=None):
        shipping = {}
        if customer:
            shipping = {'customer': customer, 'planned_shipping': date(2034, 12, 31)}
        self.order = create_order(
            actor=self.director, number=number, equipment_id=self.equipment.pk,
            purpose='customer' if customer else 'stock', **shipping,
        )
        self.call(add_members, self.head, user_ids=[self.one.pk, self.two.pk])
        self.requirement = self.order.positions.get(kind='component', source_id=self.component.pk).requirement
        self.unlinked = self.order.positions.get(kind='component', requirement__goods=None)
        self.confirmation = {'confirmed_component_ids': [self.unlinked.pk], 'confirmation_comment': 'Сверено по месту'}

    def release(self):
        self.call(release_order, self.director)
        self.call(authorize_tasks, self.head, task_ids=list(self.order.tasks.values_list('pk', flat=True)),
                  permission='allowed')

    def produce(self, task):
        self.call(start_task, task_id=task.pk)
        for item in task.items.all():
            self.call(record_result, task_id=task.pk, item_id=item.pk, quantity=item.planned_quantity)

    def supply(self):
        movement = GoodsMovement.objects.create(
            type='write_off', nomenclature=self.goods, length_mm=17000, warehouse=self.warehouse,
            order=self.order.warehouse_order, user_ref=self.one,
        )
        self.call(allocate_component, self.head, requirement_id=self.requirement.pk, movement_id=movement.pk,
                  quantity=self.requirement.quantity)
        return movement

    def ready(self):
        self.release()
        self.supply()
        for task in self.order.tasks.all():
            self.produce(task)

    def submit(self):
        self.call(submit_inspection, self.head, **self.confirmation)
        return self.order.inspections.latest('number')

    def begin(self, attempt):
        self.call(start_inspection, self.inspector, inspection_id=attempt.pk)
        attempt.refresh_from_db()

    def fill(self, attempt, *, failed_id=None):
        for item in attempt.checklist_snapshot:
            failed = item['id'] == failed_id
            self.call(record_inspection_result, self.inspector, inspection_id=attempt.pk, item_id=item['id'],
                      verdict='failed' if failed else 'na', comment='Зазор' if failed else '')

    def decide(self, attempt, decision):
        self.call(finish_inspection, self.inspector, inspection_id=attempt.pk, decision=decision)
        attempt.refresh_from_db()

    def accept(self):
        self.ready()
        attempt = self.submit()
        self.begin(attempt)
        self.fill(attempt)
        self.decide(attempt, 'accepted')
        return attempt


class InspectionTests(InspectionFixture, TestCase):
    def test_transfer_requires_completed_work_return_and_confirmed_components(self):
        self.make_order('6.2-клиент', customer='Заказчик')
        self.release()
        external = self.order.tasks.get(assembly__source_id=self.root.pk)
        operation = external.items.get().operation_id
        self.call(plan_external, self.director, operation_ids=operation)
        self.call(send_external, self.director, operation_ids=operation)
        for task in self.order.tasks.exclude(pk=external.pk):
            self.produce(task)
        with self.assertRaises(OrderServiceError):
            self.submit()
        self.call(return_external, self.director, operation_ids=operation)
        with self.assertRaises(OrderServiceError):
            self.submit()  # Подтверждение непривязанной позиции не заменяет списание связанной.
        self.supply()
        for confirmation in ({}, {'confirmed_component_ids': [self.requirement.position_id],
                                  'confirmation_comment': 'Сверено'}):
            with self.assertRaises(OrderServiceError):
                self.call(submit_inspection, self.head, **confirmation)
        with self.assertRaises(PermissionDenied):
            self.call(submit_inspection, self.inspector, **self.confirmation)
        attempt = self.submit()
        self.assertEqual(self.order.status, 'inspection')  # Просрочка и перерасход не блокируют.
        self.assertEqual(attempt.component_confirmation, {
            'positions': [self.unlinked.pk], 'comment': 'Сверено по месту',
        })
        self.assertEqual(attempt.submitted_by, self.head)
        with self.assertRaises(OrderServiceError):
            self.submit()

    def test_active_task_and_lost_readiness_block_progress(self):
        self.release()
        self.supply()
        task = self.order.tasks.first()
        self.call(start_task, task_id=task.pk)
        revision = self.order.revision
        with self.assertRaises(OrderServiceError):
            self.submit()
        self.order.refresh_from_db()
        self.assertEqual(self.order.revision, revision)
        self.assertFalse(self.order.inspections.exists())
        for item in task.items.all():
            self.call(record_result, task_id=task.pk, item_id=item.pk, quantity=item.planned_quantity)
        for remaining in self.order.tasks.exclude(pk=task.pk):
            self.produce(remaining)
        attempt = self.submit()
        self.begin(attempt)
        self.fill(attempt)
        GoodsMovement.objects.filter(order=self.order.warehouse_order).update(length_mm=1000)
        with self.assertRaises(OrderServiceError):
            self.decide(attempt, 'accepted')
        self.assertFalse(attempt.results.exists())

    def test_snapshot_permissions_and_completed_history(self):
        self.ready()
        self.assertEqual(inspection_checklist(actor=self.inspector).filter(active=True).count(), 7)
        extra = save_checklist_item(actor=self.inspector, text='  Особая проверка  ', required=False, display_order=5)
        with self.assertRaises(PermissionDenied):
            save_checklist_item(actor=self.head, text='Без полномочий')
        attempt = self.submit()
        with self.assertRaises(PermissionDenied):
            self.call(start_inspection, self.head, inspection_id=attempt.pk)
        self.begin(attempt)
        with self.assertRaises(OrderServiceError):
            self.begin(attempt)
        save_checklist_item(actor=self.technical, item_id=extra.pk, text='Новая редакция', active=False, required=True)
        added = save_checklist_item(actor=self.director, text='После начала')
        with self.assertRaises(OrderServiceError):
            self.decide(attempt, 'accepted')
        with self.assertRaises(OrderServiceError):
            self.call(record_inspection_result, self.inspector, inspection_id=attempt.pk, item_id=added.pk,
                      verdict='passed')
        self.fill(attempt)
        self.call(record_inspection_result, self.inspector, inspection_id=attempt.pk, item_id=extra.pk,
                  verdict='passed')
        self.decide(attempt, 'accepted')
        self.assertEqual(attempt.checklist_snapshot[0], {
            'id': extra.pk, 'text': 'Особая проверка', 'display_order': 5, 'required': False,
        })
        self.assertEqual(attempt.results.get(item=extra).verdict, 'passed')
        self.assertEqual(attempt.results.get(item=extra).text, 'Особая проверка')
        self.assertEqual(list(order_inspections(actor=self.head, order_id=self.order.pk)), [attempt])
        with self.assertRaises(PermissionDenied):
            list(order_inspections(actor=self.one, order_id=self.order.pk))
        with self.assertRaises(OrderServiceError):
            self.call(add_inspection_remark, self.inspector, inspection_id=attempt.pk, comment='Поздно')
        with self.assertRaises(ValidationError):
            InspectionResult.objects.create(inspection=attempt, text='Поздно', verdict='failed', remark='Поздно')
        with self.assertRaises(ValidationError):
            Inspection.objects.filter(pk=attempt.pk).update(checklist_snapshot=[])
        with self.assertRaises(ProtectedError):
            attempt.results.get(item=extra).delete()

    def test_return_multiple_reworks_and_explicit_confirmation_on_repeat(self):
        self.ready()
        first = self.submit()
        self.begin(first)
        failed_id = first.checklist_snapshot[0]['id']
        args = {'inspection_id': first.pk, 'item_id': failed_id, 'verdict': 'failed'}
        with self.assertRaises(OrderServiceError):
            self.call(record_inspection_result, self.inspector, comment='   ', **args)
        self.fill(first, failed_id=failed_id)
        with self.assertRaises(OrderServiceError):
            self.decide(first, 'accepted')
        self.assertFalse(first.results.exists())
        for comment in ('Скол покрытия', 'Требуется крепёж'):
            self.call(add_inspection_remark, self.inspector, inspection_id=first.pk, comment=comment)
        self.decide(first, 'returned')
        self.assertEqual(self.order.status, 'production')
        remarks = list(first.results.filter(verdict='failed').order_by('pk'))
        self.assertEqual(len(remarks), 3)
        for description in ('Подогнать', 'Проверить сборку'):
            self.call(create_rework, self.head, remark_id=remarks[0].pk, area_id=self.area.pk,
                      member_ids=self.order.members.get(user=self.one).pk, description=description,
                      reason='inspection')
        with self.assertRaises(OrderServiceError):
            self.submit()
        for task in self.order.tasks.filter(is_rework=True):
            self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
            self.produce(task)
        second = self.submit()
        self.begin(second)
        self.fill(second)
        with self.assertRaises(OrderServiceError):
            self.decide(second, 'accepted')
        for remark in remarks:
            self.call(confirm_inspection_remark, self.inspector, inspection_id=second.pk, remark_id=remark.pk)
        with self.assertRaises(OrderServiceError):
            self.call(confirm_inspection_remark, self.inspector, inspection_id=second.pk, remark_id=remarks[0].pk)
        old_revision = self.order.revision
        self.decide(second, 'accepted')
        with self.assertRaises(OrderConflict):
            finish_inspection(actor=self.inspector, order_id=self.order.pk, expected_revision=old_revision,
                              inspection_id=second.pk, decision='returned')
        self.assertEqual((first.number, second.number), (1, 2))
        self.assertEqual(first.results.get(item_id=failed_id).remark, 'Зазор')
        self.assertEqual(second.resolutions.count(), 3)
        self.assertEqual(remarks[0].reworks.count(), 2)
        self.assertEqual(self.order.status, 'accepted')

from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from equipment.models import AssemblyUnit, Equipment, EquipmentVersion, Part, ProductionArea, ProductionOperation
from equipment.models import PurchasedComponent
from orders.models import OrderPosition, WorkInterval, WorkResult, WorkTask
from orders.services import (
    OrderAccess, add_members, assign_tasks, authorize_tasks, correct_result, create_order, create_rework,
    order_readiness, pause_task, plan_external, record_result, release_order, remove_members,
    resume_task, return_external, send_external, start_task,
)
from orders.services.exceptions import OrderConflict, OrderServiceError

from .test_execution import ExecutionFixture


class ReadinessTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.equipment = Equipment.objects.create(
            name='Сборка', created_by=self.director, category=self.equipment.category,
        )
        self.version = EquipmentVersion.objects.create(
            equipment=self.equipment, status='approved', created_by=self.director,
        )

    def build_order(self, *, add_workers=True):
        self.order = create_order(actor=self.director, number='Г-1', equipment_id=self.equipment.pk, purpose='stock')
        if add_workers:
            self.call(add_members, self.head, user_ids=[self.one.pk, self.two.pk])
        self.call(release_order, self.director)

    def node(self, parent=None, quantity=1):
        return AssemblyUnit.objects.create(version=self.version, name='Узел', parent=parent, quantity=quantity)

    def make_part(self, node=None, quantity=1, **kwargs):
        fields = dict(goods_nomenclature=self.goods, material_consumption=Decimal('1'), consumption_unit='m')
        return Part.objects.create(version=self.version, assembly_unit=node, name='Деталь',
                                   drawing_number='Д-1', quantity=quantity, **(fields | kwargs))

    def operation(self, *, part=None, assembly=None, display=1, area=None):
        return ProductionOperation.objects.create(
            part=part, assembly_unit=assembly, area=area or self.area, display_order=display,
        )

    def position(self, source, kind=OrderPosition.Kind.PART):
        return self.order.positions.get(source_id=source.pk, kind=kind)

    def operation_item(self, operation):
        return self.order.tasks.get(items__operation__source=operation).items.get(operation__source=operation)

    def readiness(self, actor=None):
        return order_readiness(actor=actor or self.one, order_id=self.order.pk)

    def allow_items(self, *items, permission=WorkTask.Permission.ALLOWED):
        self.call(authorize_tasks, self.head, task_ids=sorted({i.task_id for i in items}), permission=permission)

    def submit(self, item, quantity, actor=None, **kwargs):
        self.call(record_result, actor, task_id=item.task_id, item_id=item.pk, quantity=quantity, **kwargs)

    def test_empty_unknown_and_access(self):
        self.build_order(add_workers=False)
        ready = self.readiness(self.head).equipment
        self.assertEqual(ready.reasons, {'structure_unknown'})
        self.assertIsNone(ready.operation_percent)
        self.assertFalse(ready.ready)
        with self.assertRaises(PermissionDenied):
            self.readiness(self.worker)
        with self.assertRaises(PermissionDenied):
            order_readiness(actor=self.one, order_id=self.order.pk + 100)

    def test_weighted_quantities_and_ambiguous_manufactured_parts(self):
        part = self.make_part(quantity=10)
        sources = [self.operation(part=part, display=i) for i in (3, 1, 2)]
        self.build_order()
        items = [self.operation_item(source) for source in sources]
        pos = self.position(part).pk
        self.allow_items(*items, permission=WorkTask.Permission.WHEN_READY)
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=items[0].task_id)
        self.allow_items(*items)
        self.call(start_task, task_id=items[0].task_id)
        for item, qty in zip(items, (10, 8, 5)):
            self.submit(item, qty)
        ready = self.readiness()
        self.assertEqual((ready.equipment.completed_operations, ready.equipment.planned_operations), (23, 30))
        self.assertEqual(ready.equipment.operation_percent, Decimal('76.67'))
        branch = ready.positions[pos]
        self.assertEqual((branch.planned_parts, branch.confirmed_parts, branch.possible_parts), (10, 3, 5))
        self.assertIsNone(branch.manufactured_parts)
        self.assertFalse(ready.ready_for_inspection)
        for item, qty in zip(items[1:], (2, 5)):
            self.submit(item, qty)
        ready = self.readiness()
        self.assertEqual(ready.equipment.manufactured_parts, 10)
        self.assertTrue(ready.ready_for_inspection)
        member = self.order.members.get(user=self.two)
        self.call(remove_members, self.head, member_ids=[member.pk])
        with self.assertRaises(PermissionDenied):
            self.readiness(self.two)

    def test_partial_nested_assembly_and_revalidation_after_correction(self):
        root = self.node(quantity=2)
        child = self.node(root, quantity=2)
        inner = self.node(child, quantity=3)
        part = self.make_part(inner, quantity=2)
        part_source = self.operation(part=part)
        assembly_source = self.operation(assembly=root)
        self.build_order()
        part_item, assembly = self.operation_item(part_source), self.operation_item(assembly_source)
        self.allow_items(part_item, assembly, permission=WorkTask.Permission.WHEN_READY)
        self.call(assign_tasks, self.head, task_ids=assembly.task_id,
                  member_ids=self.order.members.get(user=self.two).pk)
        self.assertFalse(OrderAccess.for_user(self.two).can_work(self.order.pk, assembly.task_id))
        self.call(start_task, task_id=part_item.task_id)
        self.submit(part_item, 12)
        ready = self.readiness()
        self.assertEqual((ready.equipment.planned_operations, ready.equipment.completed_operations), (26, 12))
        self.assertEqual(ready.positions[self.position(child, 'assembly').pk].confirmed_assemblies, 2)
        self.assertEqual(ready.operations[assembly.operation_id].preauthorized_total, 1)
        self.call(start_task, self.two, task_id=assembly.task_id)
        with self.assertRaisesMessage(OrderServiceError, 'Превышено разрешённое количество'):
            self.submit(assembly, 2, self.two)
        result = part_item.results.get()
        self.call(correct_result, result_id=result.pk, quantity=11, reason='Проверка количества')
        with self.assertRaises(PermissionDenied):
            self.submit(assembly, 1, self.two)
        self.call(pause_task, self.two, task_id=assembly.task_id)
        with self.assertRaises(PermissionDenied):
            self.call(resume_task, self.two, task_id=assembly.task_id)
        self.submit(part_item, 13)
        self.call(resume_task, self.two, task_id=assembly.task_id)
        self.submit(assembly, 2, self.two)
        self.assertTrue(self.readiness().ready_for_inspection)
        with self.assertRaises(OrderServiceError):
            self.call(correct_result, result_id=result.pk, quantity=10, reason='Конфликт со сборкой')
        self.call(correct_result, self.head, result_id=result.pk, quantity=10, reason='Правка руководителя')
        ready = self.readiness()
        self.assertEqual(ready.equipment.completed_operations, 25)
        self.assertFalse(ready.ready_for_inspection)

    def test_missing_components_and_explicit_assembly_permission(self):
        assembly = self.node()
        part_source = self.operation(part=self.make_part(self.node(assembly)))
        assembly_source = self.operation(assembly=assembly)
        component = PurchasedComponent.objects.create(
            version=self.version, assembly_unit=assembly, goods_nomenclature=self.goods, unit='m', quantity=2,
        )
        self.build_order()
        part, item = self.operation_item(part_source), self.operation_item(assembly_source)
        self.allow_items(part)
        self.allow_items(item, permission=WorkTask.Permission.WHEN_READY)
        self.call(start_task, task_id=part.task_id)
        self.submit(part, 1)
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=item.task_id)
        component_id = self.position(component, 'component').pk
        ready = self.readiness()
        self.assertEqual(ready.equipment.component_state, 'short')
        self.assertEqual(ready.positions[component_id].component_required, 2)
        self.assertEqual(ready.positions[component_id].component_received, 0)
        with patch('orders.services.readiness._component_receipts', return_value={component_id: Decimal('1')}):
            self.assertEqual(self.readiness().equipment.component_state, 'short')
            self.assertFalse(OrderAccess.for_user(self.one).can_work(self.order.pk, item.task_id))
        with patch('orders.services.readiness._component_receipts', return_value={component_id: Decimal('2')}):
            self.assertTrue(OrderAccess.for_user(self.one).can_work(self.order.pk, item.task_id))
        self.allow_items(item)
        self.call(start_task, task_id=item.task_id)
        self.submit(item, 1)
        ready = self.readiness()
        self.assertEqual(ready.equipment.operation_percent, Decimal('100.00'))
        self.assertIn('components_short', ready.equipment.reasons)
        self.assertFalse(ready.ready_for_inspection)
        with patch('orders.services.readiness._component_receipts', return_value={component_id: Decimal('2')}):
            self.assertTrue(self.readiness().ready_for_inspection)

    def test_rework_and_joint_production(self):
        assembly = self.node()
        part = self.make_part(assembly, quantity=2)
        source = self.operation(part=part)
        self.build_order()
        item = self.operation_item(source)
        members = list(self.order.members.values_list('pk', flat=True))
        self.call(assign_tasks, self.head, task_ids=item.task_id, member_ids=members)
        self.allow_items(item)
        for actor in (self.one, self.two):
            self.call(start_task, actor, task_id=item.task_id)
        joint_id = uuid4()
        self.submit(item, 1, joint_id=joint_id)
        with self.assertRaises(OrderConflict):
            self.submit(item, 1, self.two, joint_id=joint_id)
        self.assertEqual(self.readiness().equipment.completed_operations, 1)
        self.submit(item, 1, self.two)
        self.assertTrue(self.readiness().ready_for_inspection)
        pos = self.position(part).pk
        self.call(create_rework, self.head, area_id=self.area.pk, member_ids=members, part_id=pos,
                  description='Исправить дефект', reason='production', planned_minutes=123)
        task = self.order.tasks.get(is_rework=True)
        ready = self.readiness()
        self.assertEqual(ready.positions[pos].open_reworks, 1)
        self.assertEqual(ready.equipment.open_reworks, 1)
        self.assertEqual(ready.equipment.manufactured_parts, 2)
        self.assertFalse(ready.ready_for_inspection)
        self.assertFalse(hasattr(ready.operations[item.operation_id], 'task_id'))
        self.allow_items(task.items.get())
        self.call(start_task, task_id=task.pk)
        self.submit(task.items.get(), 1)
        self.assertTrue(self.readiness().ready_for_inspection)
        self.assertEqual(self.readiness().equipment.planned_operations, 2)

    def test_external_return_marks_only_selected_drawing(self):
        sources = [self.operation(part=self.make_part(quantity=2)) for _ in range(2)]
        self.build_order()
        external, internal = [self.operation_item(source) for source in sources]
        args = dict(operation_ids=external.operation_id)
        self.call(plan_external, self.technical, **args)
        ready = self.readiness()
        self.assertEqual(ready.external_counts, {'planned': 1})
        self.assertEqual(ready.equipment.completed_operations, 0)
        self.call(send_external, self.technical, **args)
        ready = self.readiness()
        self.assertEqual(ready.external_counts, {'sent': 1})
        self.assertEqual(ready.equipment.completed_operations, 0)
        self.call(return_external, self.technical, **args)
        ready = self.readiness()
        self.assertEqual(ready.external_counts, {'returned': 1})
        self.assertEqual(ready.equipment.completed_operations, 2)
        self.assertEqual(ready.operations[internal.operation_id].completed, 0)
        self.assertFalse(WorkInterval.objects.filter(assignment__task__order=self.order).exists())
        self.assertFalse(WorkResult.objects.filter(item__task__order=self.order).exists())

    def test_unknown_data_and_query_count_for_deep_tree(self):
        node = self.node()
        for _ in range(20):
            node = self.node(node)
        part = self.make_part(node, material_consumption=None, consumption_unit='', goods_nomenclature=None)
        unknown_operation = self.operation(part=self.make_part(node), area=ProductionArea.objects.get(code='outsourcing'))
        empty = self.node()
        component = PurchasedComponent.objects.create(
            version=self.version, assembly_unit=node, quantity=1, unit='pcs', excel_source={'name': 'Без привязки'},
        )
        self.build_order(add_workers=False)
        with CaptureQueriesContext(connection) as queries:
            ready = self.readiness(self.head)
        self.assertLessEqual(len(queries), 7)
        nested_part = ready.positions[self.position(part).pk]
        self.assertEqual(nested_part.reasons, {'part_operations_unknown', 'material_norm_unknown', 'material_unlinked'})
        self.assertIsNone(nested_part.manufactured_parts)
        self.assertEqual(ready.positions[self.position(empty, 'assembly').pk].assembly_state, 'unknown')
        self.assertIn('component_unlinked', ready.positions[self.position(component, 'component').pk].reasons)
        self.assertEqual(ready.external_counts, {'untracked': 1})
        operation = next(iter(ready.operations.values()))
        self.assertFalse(operation.execution_known)
        self.assertEqual(ready.positions[operation.position_id].planned_operations, unknown_operation.part.quantity)
        self.assertFalse(ready.ready_for_inspection)

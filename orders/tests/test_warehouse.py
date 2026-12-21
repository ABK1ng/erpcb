from decimal import Decimal

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.models import AssemblyUnit, Part, ProductionOperation, PurchasedComponent
from orders.models import ComponentAllocation, WorkTask
from orders.services import (
    OrderAccess, allocate_component, assign_tasks, authorize_tasks, component_allocation_status,
    create_order, order_materials, order_readiness, record_result, release_order, start_task,
)
from orders.services.exceptions import OrderServiceError
from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MaterialMark, MetalKind, MetalMovement,
    MetalNomenclature, MetalPiece, Order, Warehouse, WarehouseAccess, WarehouseOperation as Operation,
)
from warehouse.services.write_off import write_off_piece
from warehouse.services.metal_calc import calc_weight_per_m

from .test_access import employee, marked_position
from .test_execution import ExecutionFixture


class OrderWarehouseTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.warehouse = Warehouse.objects.create(name='Склад этапа 6.1', code='stage61', kind='mixed')
        self.other_warehouse = Warehouse.objects.create(name='Другой склад', code='stage61-other', kind='mixed')
        self.store_position = marked_position('Кладовщик этапа 6.1', 'order_role_storekeeper')
        self.grant_operations(self.store_position, Operation.VIEW_METAL, Operation.VIEW_GOODS,
                              Operation.JOURNAL_METAL, Operation.JOURNAL_GOODS,
                              Operation.WRITE_OFF_METAL, Operation.WRITE_OFF_GOODS)
        self.keeper = employee('keeper-61', self.store_position)
        self.bearing = GoodsNomenclature.objects.create(
            name='Подшипник', kind=GoodsKind.objects.create(name='Подшипники 6.1', unit='pcs'),
        )

    def grant_operations(self, position, *operations):
        position.group.permissions.add(*Permission.objects.filter(
            content_type__app_label='warehouse', codename__in=operations,
        ))
        for operation in operations:
            WarehouseAccess.objects.create(position=position, operation=operation, warehouse=self.warehouse)

    def rows(self, actor=None):
        return order_materials(actor=actor or self.head, order_id=self.order.pk)

    def row(self, nomenclature, actor=None):
        return next(row for row in self.rows(actor) if row.nomenclature_id == nomenclature.pk and row.required is not None
                    and 'incompatible_unit' not in row.issues)

    def movement(self, *, goods=None, order=None, warehouse=None, **fields):
        values = {'type': 'write_off', 'nomenclature': goods or self.bearing, 'quantity': 12,
                  'warehouse': warehouse or self.warehouse, 'order': order or self.order.warehouse_order,
                  'user_ref': self.keeper}
        return GoodsMovement.objects.create(**(values | fields))

    def metal(self, *, kg=False):
        mark = MaterialMark.objects.get(name='AISI 304')
        kind = MetalKind.objects.get(name='Труба')
        return MetalNomenclature.objects.create(
            kind=kind, type=mark.material_type, mark=mark, diameter_mm=24, thickness_mm=2,
            arrival_unit='kg' if kg else 'm',
        )

    def metal_part(self, metal, name, *, rate, unit='m', quantity=1):
        return Part.objects.create(
            version=self.version, name=name, drawing_number='Д-61', metal_nomenclature=metal,
            quantity=quantity, material_consumption=rate, consumption_unit=unit,
        )

    def test_nested_norms_current_stock_and_unknown_rows(self):
        Part.objects.create(
            version=self.version, name='Несопоставимая', quantity=1, goods_nomenclature=self.goods,
            material_consumption=Decimal('2'), consumption_unit='kg',
        )
        Part.objects.create(version=self.version, name='Норма неизвестна', quantity=1,
                            goods_nomenclature=self.goods)
        self.prepare('6.1-сводка')
        initial = self.row(self.goods)
        self.assertEqual(initial.required, Decimal('15.900'))  # 2 × 3 × (4 × 0,35 + 1,25)
        self.assertEqual(initial.stock, 0)
        self.assertEqual(initial.component_required, Decimal('7.500'))
        self.assertIn(('Деталь', ''), initial.names)
        self.assertTrue(any('unlinked' in row.issues for row in self.rows()))
        self.assertTrue(any('unknown_norm' in row.issues for row in self.rows()))
        mismatch = next(row for row in self.rows() if row.unit == 'kg' and 'incompatible_unit' in row.issues)
        self.assertEqual(mismatch.required, 2)
        self.assertIsNone(mismatch.overrun)
        GoodsPiece.objects.create(nomenclature=self.goods, warehouse=self.warehouse, length_mm=3000)
        historical = Order.objects.create(number='АРХ-61', name='Архив')
        old = self.movement(goods=self.goods, order=historical, quantity=None, length_mm=55000)
        self.movement(goods=self.goods, quantity=None, length_mm=1500)
        current = self.row(self.goods)
        self.assertEqual((current.actual, current.stock, current.remaining, current.deficit),
                         (Decimal('1.5'), 3, Decimal('14.4'), Decimal('11.4')))
        self.assertIsNone(current.overrun)
        old.refresh_from_db()
        self.assertEqual(old.order, historical)

    def test_metal_blank_lengths_waste_and_overrun(self):
        metal = self.metal()
        self.metal_part(metal, 'Длинная деталь', rate=Decimal('2.500'))
        self.prepare('6.1-раскрой')
        for _ in range(2):
            MetalPiece.objects.create(nomenclature=metal, warehouse=self.warehouse,
                                      length_mm=1600, created_by=self.keeper)
        short = self.row(metal)
        self.assertEqual((short.stock, short.deficit), (Decimal('3.2'), Decimal('2.5')))
        self.assertIn(('Длинная деталь', 'Д-61'), short.names)
        self.assertIn('insufficient_blank_length', short.issues)
        piece = MetalPiece.objects.create(nomenclature=metal, warehouse=self.warehouse,
                                         length_mm=3100, created_by=self.keeper)
        self.assertEqual(self.row(metal).deficit, 0)
        stored = write_off_piece(piece=piece, remaining={'length_mm': 500}, user=self.keeper,
                                 order=self.order.warehouse_order)
        self.assertEqual([row.type for row in stored], ['write_off', 'waste'])
        self.assertTrue(all(row.order_id == self.order.warehouse_order_id for row in stored))
        row = self.row(metal)
        self.assertEqual((row.written_off, row.waste, row.actual, row.overrun, row.deficit),
                         (Decimal('2.6'), Decimal('0.5'), Decimal('3.1'), Decimal('0.6'), 0))
        correction = MetalMovement.objects.create(
            type='receipt', nomenclature=metal, warehouse=self.warehouse, user_ref=self.keeper, length_mm=2600,
            order=self.order.warehouse_order,
        )
        MetalMovement.objects.filter(pk=stored[0].pk).update(
            is_reverted=True, reverted_by=correction, reverted_at=timezone.now(),
        )
        self.assertEqual(self.row(metal).actual, Decimal('0.5'))
        self.assertTrue(MetalMovement.objects.filter(pk=stored[0].pk).exists())

    def test_compatible_metal_units_use_one_row_and_count_each_piece_once(self):
        metal = self.metal(kg=True)
        self.metal_part(metal, 'Длина', rate=Decimal('2.000'))
        self.metal_part(metal, 'Масса', rate=Decimal('3.000'), unit='kg')
        self.prepare('6.1-единицы')
        MetalPiece.objects.create(nomenclature=metal, warehouse=self.warehouse,
                                  length_mm=5000, weight_kg=Decimal('5.400'), created_by=self.keeper)
        row = self.row(metal)
        self.assertEqual(row.unit, 'kg')
        self.assertEqual(row.required, 2 * calc_weight_per_m(metal) + 3)
        self.assertEqual(row.stock, Decimal('5.400'))
        self.assertEqual(len([row for row in self.rows() if row.catalog == 'metal']), 1)

    def make_component(self, name):
        node = AssemblyUnit.objects.create(version=self.version, name=name, quantity=1)
        component = PurchasedComponent.objects.create(
            version=self.version, assembly_unit=node, goods_nomenclature=self.bearing,
            unit='pcs', quantity=10,
        )
        op = ProductionOperation.objects.create(assembly_unit=node, area=self.area)
        return component, op

    def test_component_allocation_return_correction_and_assembly_permission(self):
        sources = [self.make_component(name) for name in ('Левый', 'Правый')]
        self.prepare('6.1-комплектация')
        self.call(release_order, self.director)
        requirements = [self.order.positions.get(kind='component', source_id=component.pk).requirement
                        for component, _ in sources]
        tasks = [self.order.tasks.get(items__operation__source=op) for _, op in sources]
        self.call(authorize_tasks, self.head, task_ids=[task.pk for task in tasks], permission='when_ready')
        self.call(assign_tasks, self.head, task_ids=[task.pk for task in tasks],
                  member_ids=self.order.members.get(user=self.one).pk)

        movement = self.movement()
        total = self.row(self.bearing)
        self.assertEqual((total.component_received, total.component_required), (12, 20))
        access = OrderAccess.for_user(self.one)
        self.assertFalse(any(access.can_work(self.order.pk, task.pk) for task in tasks))
        self.call(allocate_component, self.head, requirement_id=requirements[0].pk, movement_id=movement.pk, quantity=10)
        self.assertTrue(access.can_work(self.order.pk, tasks[0].pk))
        self.assertFalse(access.can_work(self.order.pk, tasks[1].pk))
        with self.assertRaises(OrderServiceError):
            self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=movement.pk, quantity=3)
        self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=movement.pk, quantity=2)
        self.assertEqual(ComponentAllocation.objects.filter(movement=movement).count(), 2)
        bad = self.movement(goods=self.goods, quantity=None, length_mm=10000)
        with self.assertRaises(PermissionDenied):
            self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=bad.pk, quantity=1)
        other = create_order(actor=self.director, number='6.1-чужой', equipment_id=self.equipment.pk, purpose='stock')
        foreign = self.movement(order=other.warehouse_order)
        with self.assertRaises(PermissionDenied):
            self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=foreign.pk, quantity=1)
        for user in (self.one, self.keeper, self.technical):
            with self.assertRaises(PermissionDenied):
                self.call(allocate_component, user, requirement_id=requirements[1].pk, movement_id=movement.pk, quantity=1)

        returned = self.movement(type='return', quantity=3, issued_to='Кладовщик')
        self.assertEqual(self.row(self.bearing).component_received, 9)
        status = component_allocation_status(actor=self.head, order_id=self.order.pk)
        self.assertEqual(status.received[self.bearing.pk], 9)
        self.assertEqual(status.conflicts, set(status.allocations))
        self.assertFalse(access.can_work(self.order.pk, tasks[0].pk))
        ready = order_readiness(actor=self.one, order_id=self.order.pk)
        self.assertEqual(ready.equipment.operation_percent, 0)

        # Отмена с компенсирующим возвратом не уменьшает расход второй раз.
        replacement = self.movement(quantity=14)
        correction = self.movement(type='return', quantity=12, issued_to='Исправление')
        GoodsMovement.objects.filter(pk=movement.pk).update(
            is_reverted=True, reverted_by=correction, reverted_at=timezone.now(),
        )
        self.assertEqual(self.row(self.bearing).actual, 11)
        self.call(allocate_component, self.head, requirement_id=requirements[0].pk, movement_id=replacement.pk, quantity=10)
        self.assertTrue(access.can_work(self.order.pk, tasks[0].pk))
        self.assertFalse(access.can_work(self.order.pk, tasks[1].pk))
        self.assertTrue(GoodsMovement.objects.filter(pk=returned.pk).exists())
        self.assertEqual(ComponentAllocation.objects.filter(movement=movement).count(), 2)

        self.call(authorize_tasks, self.head, task_ids=tasks[1].pk, permission=WorkTask.Permission.ALLOWED)
        count = GoodsMovement.objects.count(), MetalMovement.objects.count()
        item = tasks[1].items.get()
        self.call(start_task, task_id=tasks[1].pk)
        self.call(record_result, task_id=tasks[1].pk, item_id=item.pk, quantity=1)
        tasks[1].refresh_from_db()
        self.assertEqual(tasks[1].status, WorkTask.Status.COMPLETED)
        self.assertEqual(count, (GoodsMovement.objects.count(), MetalMovement.objects.count()))

    def test_metre_allocations_and_tool_returns_use_distinct_flows(self):
        tool = GoodsNomenclature.objects.create(
            name='Возвратный инструмент',
            kind=GoodsKind.objects.create(name='Инструмент 6.1', unit='pcs', is_returnable=True),
        )
        tool_source = PurchasedComponent.objects.create(
            version=self.version, quantity=2, unit='pcs', goods_nomenclature=tool,
        )
        self.prepare('6.1-возврат')
        requirement = self.order.positions.get(kind='component', source_id=self.component.pk).requirement
        metres = self.movement(goods=self.goods, quantity=None, length_mm=1750)
        self.call(allocate_component, self.head, requirement_id=requirement.pk, movement_id=metres.pk,
                  quantity=Decimal('1.750'))
        readiness = order_readiness(actor=self.one, order_id=self.order.pk)
        self.assertEqual(readiness.positions[requirement.position_id].component_received, Decimal('1.750'))
        self.movement(goods=tool, quantity=2)
        self.movement(goods=tool, type='issue', quantity=3, issued_to='Токарь')
        self.movement(goods=tool, type='return', quantity=3, issued_to='Токарь')
        row = self.row(tool)
        self.assertEqual((row.actual, row.component_received), (2, 2))
        tool_requirement = self.order.positions.get(kind='component', source_id=tool_source.pk).requirement
        self.assertIn(tool_requirement.pk, component_allocation_status(actor=self.head, order_id=self.order.pk).requirements)

    def test_warehouse_selection_and_server_scopes(self):
        self.make_component('Комплектация')
        self.prepare('6.1-права')
        historical = Order.objects.create(number='ИСТ-61', name='Старый складской')
        scope_only = Position.objects.create(name='Только складские права')
        self.grant_operations(scope_only, Operation.WRITE_OFF_GOODS, Operation.JOURNAL_GOODS)
        operator = employee('warehouse-only', scope_only)
        piece = GoodsPiece.objects.create(nomenclature=self.bearing, warehouse=self.warehouse, quantity=25,
                                          created_by=self.keeper)
        other_piece = GoodsPiece.objects.create(nomenclature=self.bearing, warehouse=self.other_warehouse,
                                                quantity=50, created_by=self.keeper)
        self.movement(warehouse=self.other_warehouse, quantity=3)

        orders_url = reverse('warehouse:api:orders')
        write_off_url = reverse('warehouse:api:goods_write_off')
        payload = {'piece_id': piece.pk, 'quantity': '4', 'order': self.order.warehouse_order_id}
        self.client.force_login(operator)
        ids = {row['id'] for row in self.client.get(orders_url, {'operation': 'write_off_goods'}).json()['items']}
        self.assertIn(historical.pk, ids)
        self.assertNotIn(self.order.warehouse_order_id, ids)
        self.assertEqual(self.client.post(write_off_url, payload, content_type='application/json').status_code, 403)
        self.client.force_login(self.keeper)
        ids = {row['id'] for row in self.client.get(orders_url, {'operation': 'write_off_goods'}).json()['items']}
        self.assertIn(self.order.warehouse_order_id, ids)
        self.assertEqual(self.client.post(write_off_url, payload | {'piece_id': other_piece.pk},
                                          content_type='application/json').status_code, 403)
        response = self.client.post(write_off_url, payload, content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        movement = GoodsMovement.objects.get(pk=response.json()['movement_id'])
        self.assertEqual(movement.order_id, self.order.warehouse_order_id)
        keeper = self.row(self.bearing, self.keeper)
        self.assertEqual((keeper.stock, keeper.actual), (21, 4))
        self.assertIsNone(keeper.overrun)
        manager = self.row(self.bearing)
        self.assertEqual((manager.stock, manager.actual), (71, 7))
        worker = self.row(self.bearing, self.one)
        self.assertEqual((worker.stock, worker.deficit), (71, 0))
        self.assertIsNone(worker.actual)
        with self.assertRaises(PermissionDenied):
            self.rows(self.worker)
        with self.assertRaises(PermissionDenied):
            order_readiness(actor=self.keeper, order_id=self.order.pk)
        with self.assertRaises(PermissionDenied):
            component_allocation_status(actor=self.keeper, order_id=self.order.pk)

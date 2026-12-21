from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from equipment.models import (
    AssemblyUnit, Equipment, EquipmentCategory, EquipmentVersion, Part,
    ProductionArea, ProductionOperation, PurchasedComponent,
)
from warehouse.models import GoodsKind, GoodsMovement, GoodsNomenclature, Order, Warehouse

from orders.models import (
    ChecklistItem, ComponentAllocation, DailyAssignment, ExternalProcessing, ExtraShift,
    Inspection, InspectionResult, OrderEvent, OrderMember, OrderOperation, OrderPosition,
    PlanStage, ProductionOrder, Requirement, ResultCorrection, ReworkDetail, ShiftAssignment,
    TaskAssignment, TaskItem, TimeCorrection, TimeKind, WorkInterval, WorkResult, WorkTask,
)


class OrderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create(username='operator')
        cls.other = get_user_model().objects.create(username='other')
        cls.area = ProductionArea.objects.get(code='turning')
        equipment = Equipment.objects.create(
            name='Станок', category=EquipmentCategory.objects.create(name='Станки'), created_by=cls.user,
        )
        cls.version = EquipmentVersion.objects.create(
            equipment=equipment, status='approved', created_by=cls.user,
        )
        cls.orders = []
        cls.assignments = []
        for number in ('П-1', 'П-2'):
            order = ProductionOrder.objects.create(
                warehouse_order=Order.objects.create(number=number, name='Станок'),
                version=cls.version, equipment_name='Станок', version_number='1.0',
                created_by=cls.user, purpose='stock',
            )
            cls.orders.append(order)
            member = OrderMember.objects.create(order=order, user=cls.user)
            task = WorkTask.objects.create(order=order, area=cls.area)
            cls.assignments.append(TaskAssignment.objects.create(task=task, member=member))
        cls.order, cls.second = cls.orders
        cls.assignment, cls.another = cls.assignments
        cls.task = cls.assignment.task
        cls.part = Part.objects.create(version=cls.version, name='Вал', quantity=3)
        cls.position = OrderPosition.objects.create(
            order=cls.order, source_id=cls.part.pk, kind='part', name='Вал', quantity=3, effective_quantity=3,
        )
        cls.operation = OrderOperation.objects.create(
            position=cls.position, source=ProductionOperation.objects.create(part=cls.part, area=cls.area),
            area=cls.area, area_name=cls.area.name, planned_quantity=3,
        )
        cls.item = TaskItem.objects.create(task=cls.task, operation=cls.operation, planned_quantity=3)
        cls.now = timezone.now()

    def assert_db_rejects(self, obj):
        with self.assertRaises(IntegrityError), transaction.atomic():
            type(obj).objects.bulk_create([obj])

    def test_order_identity_and_shipping(self):
        self.order.full_clean()
        self.assertEqual(str(self.order), 'П-1')
        self.assertEqual(self.order.warehouse_order.production_order, self.order)
        self.assert_db_rejects(ProductionOrder(
            warehouse_order=self.order.warehouse_order, version=self.version, purpose='stock',
            equipment_name='Станок', version_number='1.0', created_by=self.user,
        ))
        self.order.purpose = 'customer'
        with self.assertRaises(ValidationError):
            self.order.full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.order.save()
        self.order.planned_shipping = date(2027, 1, 1)
        self.order.save()
        self.assertEqual(self.order.customer, '')

    def test_system_and_draft_rejected(self):
        values = dict(warehouse_order=Order.objects.create(number='С', name='Склад', is_system=True),
                      version=self.version, purpose='stock', equipment_name='Станок',
                      version_number='1.0', created_by=self.user)
        with self.assertRaises(ValidationError):
            ProductionOrder.objects.create(**values)
        values['warehouse_order'] = Order.objects.create(number='Н', name='Склад')
        values['version'] = EquipmentVersion.objects.create(
            equipment=self.version.equipment, created_by=self.user, number='2.0',
        )
        with self.assertRaises(ValidationError):
            ProductionOrder.objects.create(**values)

    def test_snapshot_and_history(self):
        self.version.status = 'archived'
        self.version.save()
        EquipmentVersion.objects.create(
            equipment=self.version.equipment, created_by=self.user, number='2.0', status='approved',
        )
        self.part.name = 'Новое название'
        self.part.save()
        self.position.refresh_from_db()
        self.assertEqual(self.position.name, 'Вал')
        self.order.refresh_from_db()
        self.order.full_clean()
        self.assertEqual(self.order.version_id, self.version.pk)
        event = OrderEvent.objects.create(order=self.order, action='создание', author=self.user)
        for record in (event, self.position, self.operation):
            with self.assertRaises(ValidationError):
                record.save()
        for record in (self.order, self.order.warehouse_order, self.version, self.position, self.task, self.user):
            with self.assertRaises(ProtectedError):
                record.delete()

    def test_nested_positions(self):
        assembly = AssemblyUnit.objects.create(version=self.version, name='Узел', quantity=2)
        root = OrderPosition.objects.create(
            order=self.order, kind='assembly', source_id=assembly.pk, name='Узел', quantity=2, effective_quantity=2,
        )
        child = AssemblyUnit.objects.create(version=self.version, parent=assembly, name='Вложенный', quantity=4)
        nested = OrderPosition(
            order=self.second, kind='assembly', source_id=child.pk, parent=root,
            name='Вложенный', quantity=4, effective_quantity=4,
        )
        with self.assertRaises(ValidationError):
            nested.save()
        nested.order = self.order
        with self.assertRaises(ValidationError):
            nested.save()
        nested.effective_quantity = 8
        nested.save()
        with self.assertRaises(ValidationError):
            WorkTask.objects.create(order=self.second, assembly=nested, area=self.area)
        with self.assertRaises(ValidationError):
            OrderOperation.objects.create(
                position=nested, source=self.operation.source, planned_quantity=8, area=self.area, area_name='Участок',
            )

    def test_cross_order_links(self):
        for record in (
            TaskAssignment(task=self.task, member=self.another.member),
            TaskItem(task=self.another.task, operation=self.operation, planned_quantity=3),
            WorkResult(item=self.item, reported_by=self.another, quantity=1),
            PlanStage(order=self.second, operation=self.operation),
            WorkInterval(user=self.other, assignment=self.assignment, start=self.now),
        ):
            with self.subTest(model=record), self.assertRaises(ValidationError):
                record.save()
        self.task.order = self.second
        with self.assertRaises(ValidationError):
            self.task.save()

    def test_duplicate_work(self):
        self.assert_db_rejects(OrderMember(order=self.order, user=self.user))
        self.assert_db_rejects(TaskAssignment(task=self.task, member=self.assignment.member))
        self.assert_db_rejects(WorkTask(order=self.order, area=self.area))
        self.assert_db_rejects(TaskItem(task=self.task, operation=self.operation, planned_quantity=3))
        daily = DailyAssignment.objects.create(assignment=self.assignment, date=self.now.date())
        self.assert_db_rejects(DailyAssignment(assignment=self.assignment, date=daily.date))

    def test_quantities(self):
        for plan, done in [(0, 0), (-2, 0), (3, -1), (3, 4)]:
            self.assert_db_rejects(TaskItem(task=self.task, planned_quantity=plan, completed_quantity=done))
        self.assert_db_rejects(Requirement(position=self.position, quantity=Decimal('-0.001')))
        self.assertIsNone(Requirement.objects.create(position=self.position).quantity)
        self.assert_db_rejects(WorkResult(item=self.item, reported_by=self.assignment, quantity=0))
        with self.assertRaises(ValidationError):
            WorkResult.objects.create(item=self.item, reported_by=self.assignment, quantity=4)
        with self.assertRaises(ValidationError):
            WorkResult.objects.create(item=self.item, reported_by=self.assignment, quantity=Decimal('1.5'))
        result = WorkResult.objects.create(item=self.item, reported_by=self.assignment, quantity=3)
        ResultCorrection.objects.create(
            result=result, author=self.user, reason='Ошибка', previous_quantity=3, quantity=0,
        )
        with self.assertRaises(ProtectedError):
            result.delete()

    def test_planning_and_shipping_dates(self):
        self.assert_db_rejects(PlanStage(order=self.order, operation=self.operation, area=self.area))
        self.assert_db_rejects(PlanStage(
            order=self.order, area=self.area, planned_start=date(2027, 2, 1), planned_end=date(2027, 1, 1),
        ))
        with self.assertRaises(IntegrityError), transaction.atomic():
            # Проверяем именно ограничение БД, минуя защиту прикладного QuerySet.
            models.QuerySet.update(ProductionOrder.objects.filter(pk=self.order.pk), shipped_at=self.now)

    def test_one_open_interval_across_orders(self):
        interval = WorkInterval.objects.create(user=self.user, assignment=self.assignment, start=self.now)
        second = WorkInterval(user=self.user, assignment=self.another, start=self.now + timedelta(hours=1))
        self.assert_db_rejects(second)
        partner = TaskAssignment.objects.create(
            task=self.task, member=OrderMember.objects.create(order=self.order, user=self.other),
        )
        WorkInterval.objects.create(user=self.other, assignment=partner, start=self.now)
        interval.end = second.start
        interval.save()
        with self.assertRaises(ValidationError):
            WorkInterval.objects.create(user=self.user, assignment=self.another, start=self.now, end=interval.end)
        second.save()
        self.assertEqual(WorkInterval.objects.filter(end=None).count(), 2)

    def test_bad_times(self):
        with self.assertRaises(ValidationError):
            WorkInterval.objects.create(user=self.user, assignment=self.assignment, start=datetime(2026, 1, 1))
        for end in (self.now, self.now - timedelta(seconds=1)):
            self.assert_db_rejects(WorkInterval(user=self.user, assignment=self.assignment, start=self.now, end=end))
            self.assert_db_rejects(ExtraShift(
                user=self.user, created_by=self.user, kind=TimeKind.OVERTIME, start=self.now, end=end,
            ))
        shift = ExtraShift.objects.create(
            user=self.other, created_by=self.user, kind=TimeKind.WEEKEND, start=self.now, end=self.now + timedelta(hours=3),
        )
        with self.assertRaises(ValidationError):
            ShiftAssignment.objects.create(shift=shift, assignment=self.assignment)
        interval = WorkInterval.objects.create(user=self.user, assignment=self.assignment, start=self.now)
        self.assert_db_rejects(TimeCorrection(
            interval=interval, author=self.user, reason='', previous_start=self.now, start=self.now,
            previous_kind=TimeKind.REGULAR, kind=TimeKind.OVERTIME,
        ))

    def test_inspections_and_rework(self):
        item = ChecklistItem.objects.create(text='Размеры')
        attempt = Inspection.objects.create(order=self.order, number=1, submitted_by=self.user)
        self.assert_db_rejects(Inspection(order=self.order, number=2, submitted_by=self.user))
        self.assert_db_rejects(InspectionResult(inspection=attempt, item=item, text=item.text, verdict='failed'))
        remark = InspectionResult.objects.create(
            inspection=attempt, item=item, text=item.text, verdict='failed', remark='Зазор',
        )
        attempt.status = 'returned'
        attempt.decided_at = timezone.now()
        attempt.inspector = self.other
        attempt.save()
        item.text = 'Габариты'
        item.save()
        Inspection.objects.create(order=self.order, number=2, submitted_by=self.user)
        self.assertEqual(self.order.inspections.count(), 2)
        self.assertEqual(attempt.results.get().text, 'Размеры')
        task = WorkTask.objects.create(order=self.order, area=self.area, is_rework=True)
        detail = ReworkDetail(task=task, original=self.another.task, reason='inspection', remark=remark, description='Правка')
        with self.assertRaises(ValidationError):
            detail.save()
        detail.original = self.task
        detail.save()
        with self.assertRaises(ProtectedError):
            attempt.delete()

    def test_external_processing(self):
        self.assert_db_rejects(ExternalProcessing(
            operation=self.operation, status='returned', sent_by=self.user, returned_by=self.other,
            sent_at=self.now, returned_at=self.now - timedelta(days=1),
        ))
        ExternalProcessing.objects.create(operation=self.operation)
        self.assert_db_rejects(ExternalProcessing(operation=self.operation))

    def test_existing_warehouse_order_and_allocation(self):
        kind = GoodsKind.objects.create(name='Тестовый крепёж orders', unit='pcs')
        goods = GoodsNomenclature.objects.create(kind=kind, name='Болт')
        warehouse = Warehouse.objects.create(name='Склад', code='test', kind='goods')
        historical = Order.objects.create(number='Архив', name='Архив')
        values = dict(warehouse=warehouse, type='write_off', user_ref=self.user, nomenclature=goods, quantity=2)
        old = GoodsMovement.objects.create(order=historical, **values)
        component = PurchasedComponent.objects.create(version=self.version, quantity=2, unit='pcs', goods_nomenclature=goods)
        position = OrderPosition.objects.create(
            order=self.order, source_id=component.pk, kind='component', name='Болт', quantity=2, effective_quantity=2,
        )
        requirement = Requirement.objects.create(position=position, goods=goods, quantity=2, unit='pcs')
        with self.assertRaises(ValidationError):
            ComponentAllocation.objects.create(requirement=requirement, movement=old, quantity=1, author=self.user)
        movement = GoodsMovement.objects.create(order=self.order.warehouse_order, **values)
        allocation = ComponentAllocation.objects.create(
            requirement=requirement, movement=movement, quantity=Decimal('1.000'), author=self.user,
        )
        self.assert_db_rejects(ComponentAllocation(requirement=requirement, movement=movement, quantity=1, author=self.user))
        other_component = PurchasedComponent.objects.create(
            version=self.version, quantity=2, unit='pcs', goods_nomenclature=goods,
        )
        other_position = OrderPosition.objects.create(
            order=self.order, source_id=other_component.pk, kind='component', name='Болт', quantity=2, effective_quantity=2,
        )
        other_need = Requirement.objects.create(position=other_position, goods=goods, quantity=2, unit='pcs')
        for quantity in (2, Decimal('0.5')):
            with self.assertRaises(ValidationError):
                ComponentAllocation.objects.create(
                    requirement=other_need, movement=movement, quantity=quantity, author=self.user,
                )
        ComponentAllocation.objects.create(requirement=other_need, movement=movement, quantity=1, author=self.user)
        self.assertEqual(allocation.movement.order, self.order.warehouse_order)
        old.refresh_from_db()
        self.assertEqual(old.order, historical)
        self.assertFalse(hasattr(historical, 'production_order'))
        with self.assertRaises(ProtectedError):
            historical.delete()

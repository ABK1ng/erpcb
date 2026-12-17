from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, models, transaction
from django.db.models import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from equipment.models import AssemblyUnit, Equipment, EquipmentCategory, EquipmentVersion, Part, ProductionArea, ProductionOperation, PurchasedComponent
from equipment.permissions import MANAGING_DIRECTOR, TECHNICAL_DIRECTOR, PRODUCTION_HEAD
from equipment.services.calculations import component_requirements, material_requirements, production_area_summary
from equipment.services.lifecycle import approve_version
from equipment.tests.access_fixtures import create_position, hire
from notifications.models import Notification
from orders.models import OrderEvent, OrderOperation, OrderPosition, ProductionOrder, Requirement, WorkTask
from orders.services import (
    convert_to_stock, create_order, edit_order, production_started_from_external_processing,
    production_started_from_task, release_order, transition_order,
)
from orders.services.exceptions import IntegrationRequired, OrderConflict, OrderServiceError
from orders.services.lifecycle import TRANSITIONS
from project_chats.models import Chat
from warehouse.models import GoodsKind, GoodsNomenclature, MaterialMark, MaterialType, MetalKind, MetalNomenclature, Order


def setup_data(cls):
    cls.director = get_user_model().objects.create(username='director')
    cls.technical = get_user_model().objects.create(username='technical')
    cls.worker = get_user_model().objects.create(username='worker')
    hire(cls.director, create_position(MANAGING_DIRECTOR))
    hire(cls.technical, create_position(TECHNICAL_DIRECTOR))
    cls.equipment = Equipment.objects.create(name='Модель', created_by=cls.director,
                                            category=EquipmentCategory.objects.create(name='Категория'))
    cls.version = EquipmentVersion.objects.create(equipment=cls.equipment, status='approved',
                                                 equipment_name_snapshot='Модель при утверждении',
                                                 notes='Примечание версии', created_by=cls.director)
    cls.root = AssemblyUnit.objects.create(version=cls.version, name='Узел', quantity=2)
    cls.child = AssemblyUnit.objects.create(version=cls.version, parent=cls.root, name='Подузел', quantity=3)
    cls.goods = GoodsNomenclature.objects.create(name='Материал',
                                                kind=GoodsKind.objects.create(name='Тестовый материал orders', unit='m'))
    cls.part = Part.objects.create(version=cls.version, assembly_unit=cls.child, name='Деталь',
                                  quantity=4, goods_nomenclature=cls.goods, material_consumption=Decimal('0.350'),
                                  consumption_unit='m', material_snapshot={'name': 'Материал при утверждении'},
                                  excel_source={'length': '350', 'material': 'Полимер'}, notes='Не терять')
    cls.unknown = Part.objects.create(version=cls.version, name='Без нормы', quantity=1)
    cls.component = PurchasedComponent.objects.create(version=cls.version, assembly_unit=cls.child,
                                                      goods_nomenclature=cls.goods, unit='m', quantity=Decimal('1.250'),
                                                      nomenclature_snapshot={'name': 'Покупка при утверждении'})
    PurchasedComponent.objects.create(version=cls.version, quantity=2, unit='pcs', excel_source={'name': 'Без привязки'})
    cls.area, _ = ProductionArea.objects.get_or_create(code='turning', defaults={'name': 'Токарный'})
    for field, target in [('part', cls.part), ('assembly_unit', cls.root)]:
        ProductionOperation.objects.create(**{field: target}, area=cls.area,
                                           area_name_snapshot='Участок при утверждении', work_description='Работа')


class ServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setup_data(cls)

    def create(self, **kwargs):
        return create_order(**dict(actor=self.director, number='П-1', equipment_id=self.equipment.pk,
                                   purpose='stock', **kwargs))

    def test_creation_and_snapshot_matches_equipment(self):
        order = self.create()
        self.assertEqual(order.version, self.version)
        self.assertEqual(order.warehouse_order.name, 'Модель при утверждении')
        self.assertEqual(order.created_by, self.director)
        self.assertIsNotNone(order.created_at)
        self.assertEqual(order.positions.count(), 6)
        part = order.positions.get(kind='part', source_id=self.part.pk)
        self.assertEqual(part.effective_quantity, 24)
        self.assertEqual(part.parent.effective_quantity, 6)
        self.assertEqual(part.requirement.quantity, Decimal('8.400'))
        self.assertEqual(part.requirement.blank_length_mm, 350)
        self.assertEqual(part.technical_data['excel_source']['length'], '350')
        self.assertEqual(order.technical_data['notes'], 'Примечание версии')
        self.assertIsNone(order.positions.get(source_id=self.unknown.pk, kind='part').requirement.quantity)
        materials = material_requirements(version_id=self.version.pk, actor=self.director)
        self.assertEqual(materials.requirements[0].quantity, part.requirement.quantity)
        purchases = component_requirements(version_id=self.version.pk, actor=self.director)
        self.assertEqual(purchases[0].quantity, order.positions.get(kind='component', source_id=self.component.pk).requirement.quantity)
        summary = production_area_summary(version_id=self.version.pk, actor=self.director)
        self.assertEqual(sum(row.total_operation_executions for row in summary),
                         sum(OrderOperation.objects.filter(position__order=order).values_list('planned_quantity', flat=True)))
        self.assertEqual(WorkTask.objects.filter(order=order).count(), 2)
        self.assertEqual(order.events.get().action, 'created')

    def test_explicit_version_customer_and_date(self):
        order = self.create(version_id=self.version.pk, customer='')
        self.assertEqual(order.customer, '')
        other = create_order(actor=self.technical, number='К-1', equipment_id=self.equipment.pk,
                             version_id=self.version.pk, purpose='customer', planned_shipping='2027-01-01')
        self.assertEqual(other.planned_shipping, date(2027, 1, 1))
        with self.assertRaises(ValidationError):
            create_order(actor=self.director, number='К-2', equipment_id=self.equipment.pk, purpose='customer')
        self.assertFalse(Order.objects.filter(number='К-2').exists())

    def test_draft_pending_archived_wrong_equipment_and_missing_version(self):
        for status in ('draft', 'pending', 'archived'):
            with self.subTest(status=status):
                version = EquipmentVersion.objects.create(equipment=self.equipment, number=f'{len(status)}.0',
                                                          status=status, created_by=self.director)
                with self.assertRaises(OrderServiceError):
                    self.create(version_id=version.pk)
        other = Equipment.objects.create(name='Другое', category=self.equipment.category, created_by=self.director)
        with self.assertRaises(OrderServiceError):
            create_order(actor=self.director, number='Д-1', equipment_id=other.pk, purpose='stock', version_id=self.version.pk)
        with self.assertRaises(OrderServiceError):
            create_order(actor=self.director, number='Д-1', equipment_id=other.pk, purpose='stock')
        self.assertFalse(ProductionOrder.objects.exists())

    def test_numbers_and_historical_orders(self):
        historical = Order.objects.create(number='П-1', name='Исторический')
        with self.assertRaises(OrderConflict):
            self.create()
        historical.refresh_from_db()
        self.assertEqual(historical.name, 'Исторический')
        self.assertFalse(ProductionOrder.objects.exists())
        for number in ('', '  ', 'N' * 51):
            with self.assertRaises(ValidationError):
                create_order(actor=self.director, number=number, equipment_id=self.equipment.pk, purpose='stock')
        created = create_order(actor=self.director, number='  NEW  ', equipment_id=self.equipment.pk, purpose='stock')
        self.assertEqual(created.warehouse_order.number, 'NEW')
        with self.assertRaises(OrderConflict):
            create_order(actor=self.director, number='NEW', equipment_id=self.equipment.pk, purpose='stock')
        self.assertEqual(ProductionOrder.objects.count(), 1)

    def test_creation_rolls_back_late_failure(self):
        for target in ('orders.services.snapshot.Requirement.objects.create', 'orders.services.creation.event'):
            with self.subTest(target=target), patch(target, side_effect=RuntimeError('Ошибка')):
                with self.assertRaises(RuntimeError):
                    self.create()
            self.assertFalse(Order.objects.filter(number='П-1').exists())
            for model in (ProductionOrder, OrderPosition, OrderOperation, Requirement, OrderEvent):
                self.assertFalse(model.objects.exists())

    def test_new_version_does_not_change_order(self):
        order = self.create()
        before = list(order.positions.values())
        self.equipment.responsible_designer = self.worker
        self.equipment.save()
        newer = EquipmentVersion.objects.create(equipment=self.equipment, number='2.0', status='pending', created_by=self.director)
        Part.objects.create(version=newer, name='Новая деталь', quantity=7)
        approve_version(version_id=newer.pk, expected_revision=1, actor=self.director, expected_active_id=self.version.pk)
        self.part.name = 'Изменено в источнике'
        self.part.save()
        self.equipment.name = 'Новое название'
        self.equipment.save()
        self.assertEqual(list(order.positions.values()), before)
        order.refresh_from_db()
        self.assertEqual(order.version_id, self.version.pk)
        new_order = create_order(actor=self.director, number='П-2', equipment_id=self.equipment.pk, purpose='stock')
        self.assertEqual(new_order.version_id, newer.pk)

    def test_metal_kilograms_and_unlinked_norms(self):
        material_type = MaterialType.objects.create(name='Материал теста')
        mark = MaterialMark.objects.create(name='Марка теста', material_type=material_type, density_g_cm3='7.850')
        metal = MetalNomenclature.objects.create(
            kind=MetalKind.objects.create(name='Металл теста', geometry_fields=['width_mm']),
            type=material_type, mark=mark, width_mm=10, arrival_unit='kg',
        )
        metal_part = Part.objects.create(version=self.version, assembly_unit=self.child, name='Металл', quantity=2,
                                        metal_nomenclature=metal, material_consumption=Decimal('0.125'), consumption_unit='kg')
        unlinked = Part.objects.create(version=self.version, name='Непривязанная деталь', quantity=3,
                                       material_consumption=Decimal('0.2'), consumption_unit='m',
                                       excel_source={'material': 'Неизвестный материал'})
        unknown_unit = PurchasedComponent.objects.create(version=self.version, quantity=3, unit='',
                                                          excel_source={'name': 'Единица неизвестна'})
        order = self.create()
        metal_requirement = order.positions.get(kind='part', source_id=metal_part.pk).requirement
        self.assertEqual((metal_requirement.metal_id, metal_requirement.quantity, metal_requirement.unit),
                         (metal.pk, Decimal('1.500'), 'kg'))
        self.assertIsNone(metal_requirement.blank_length_mm)
        requirement = order.positions.get(kind='part', source_id=unlinked.pk).requirement
        self.assertEqual(requirement.quantity, Decimal('0.600'))
        self.assertIsNone(requirement.goods_id)
        self.assertIsNone(requirement.metal_id)
        self.assertIsNone(order.positions.get(kind='component', source_id=unknown_unit.pk).requirement.quantity)

    def test_release_repeated_and_history(self):
        order = self.create()
        released = release_order(order_id=order.pk, expected_revision=1, actor=self.technical)
        self.assertEqual(released.status, 'released')
        self.assertEqual(released.released_by, self.technical)
        self.assertEqual(released.revision, 2)
        self.assertGreaterEqual(released.released_at, released.created_at)
        for revision in (1, 2):
            with self.assertRaises(ValidationError):
                release_order(order_id=order.pk, expected_revision=revision, actor=self.director)
        self.assertEqual(order.events.count(), 2)
        event = order.events.get(action='transition')
        self.assertEqual(event.before['status'], 'preparation')
        self.assertEqual(event.after['status'], 'released')

    def test_graph_and_integration_gates(self):
        self.assertIn('production', TRANSITIONS['inspection'])
        order = self.create()
        for source in ProductionOrder.Status.values:
            # Подготовка состояния будущих этапов только для отрицательных тестов.
            models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk), status=source)
            for target in ProductionOrder.Status.values + ['cancelled', 'paused']:
                if (source, target) == ('preparation', 'released'):
                    continue
                expected = IntegrationRequired if target in TRANSITIONS[source] else OrderServiceError
                with self.subTest(source=source, target=target), self.assertRaises(expected):
                    transition_order(order_id=order.pk, expected_revision=1, actor=self.director, target=target)
                order.refresh_from_db()
                self.assertEqual(order.status, source)
                self.assertEqual(order.revision, 1)
        self.assertEqual(order.events.count(), 1)
        # Отгруженный заказ и отсутствующие связанные объекты отсекаются политикой доступа.
        with self.assertRaises(PermissionDenied):
            production_started_from_task(order_id=order.pk, task_id=1, expected_revision=1, actor=self.director)
        with self.assertRaises(PermissionDenied):
            production_started_from_external_processing(order_id=order.pk, processing_id=1, expected_revision=1, actor=self.director)

    def test_access_is_checked_against_current_employment(self):
        order = self.create()
        head = get_user_model().objects.create(username='head', is_staff=True)
        hire(head, create_position(PRODUCTION_HEAD))
        for actor in (self.worker, AnonymousUser(), head):
            with self.subTest(actor=actor), self.assertRaises(PermissionDenied):
                create_order(actor=actor, number='DENIED', equipment_id=self.equipment.pk, purpose='stock')
            for command, kwargs in ((release_order, {}), (edit_order, {'changes': {'notes': 'X'}}),
                                    (convert_to_stock, {'reason': 'X'})):
                with self.assertRaises(PermissionDenied):
                    command(order_id=order.pk, expected_revision=1, actor=actor, **kwargs)
        get_user_model().objects.filter(pk=self.director.pk).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            release_order(order_id=order.pk, expected_revision=1, actor=self.director)
        employment = self.technical.employments.get()
        employment.termination_date = date(2026, 1, 1)
        employment.save()
        with self.assertRaises(PermissionDenied):
            release_order(order_id=order.pk, expected_revision=1, actor=self.technical)

    def test_edit_and_stock_conversion(self):
        order = create_order(actor=self.director, number='К-1', equipment_id=self.equipment.pk,
                             purpose='customer', customer='Первый заказчик', planned_shipping=date(2027, 1, 1))
        edited = edit_order(order_id=order.pk, expected_revision=1, actor=self.technical,
                            changes={'customer': 'Новый заказчик', 'planned_shipping': '2027-02-01', 'notes': 'Примечание'})
        self.assertEqual(edited.planned_shipping, date(2027, 2, 1))
        with self.assertRaises(OrderConflict):
            edit_order(order_id=order.pk, expected_revision=1, actor=self.director, changes={'notes': 'Повтор'})
        with self.assertRaises(ValidationError):
            edit_order(order_id=order.pk, expected_revision=2, actor=self.director, changes={'planned_shipping': None})
        for changes in ({'version_id': 1}, {'status': 'shipped'}, {'purpose': 'stock'}, {'number': 'X'}, {}):
            with self.assertRaises(OrderServiceError):
                edit_order(order_id=order.pk, expected_revision=2, actor=self.director, changes=changes)
        with self.assertRaises(OrderServiceError):
            convert_to_stock(order_id=order.pk, expected_revision=2, actor=self.director, reason=' ')
        converted = convert_to_stock(order_id=order.pk, expected_revision=2, actor=self.director, reason='Отказ')
        self.assertEqual(converted.purpose, 'stock')
        self.assertEqual(converted.customer, '')
        self.assertEqual(order.events.get(action='created').after['customer'], 'Первый заказчик')
        history = order.events.get(action='converted_to_stock')
        self.assertEqual(history.before['customer'], 'Новый заказчик')
        self.assertEqual(history.after['reason'], 'Отказ')
        self.assertEqual(history.author, self.director)
        self.assertIsNotNone(history.occurred_at)
        with self.assertRaises(OrderServiceError):
            convert_to_stock(order_id=order.pk, expected_revision=3, actor=self.director, reason='Повтор')

    def test_conversion_after_shipping_forbidden(self):
        order = create_order(actor=self.director, number='К-1', equipment_id=self.equipment.pk,
                             purpose='customer', planned_shipping=date(2027, 1, 1))
        models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk), status='shipped')
        with self.assertRaises(OrderServiceError):
            convert_to_stock(order_id=order.pk, expected_revision=1, actor=self.director, reason='Поздно')
        now = timezone.now()
        models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk), status='stored',
                               released_at=now, released_by_id=self.director.pk, started_at=now,
                               stored_at=now, shipped_at=now)
        with self.assertRaises(OrderServiceError):
            convert_to_stock(order_id=order.pk, expected_revision=1, actor=self.director, reason='Поздно')

    def test_conversion_before_shipping_keeps_production_history(self):
        for index, status in enumerate(ProductionOrder.Status.values[:-1]):
            order = create_order(actor=self.director, number=f'К-{index}', equipment_id=self.equipment.pk,
                                 purpose='customer', planned_shipping=date(2027, 1, 1))
            models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk), status=status)
            original_positions = list(order.positions.values())
            converted = convert_to_stock(order_id=order.pk, expected_revision=1, actor=self.director, reason='Отказ')
            self.assertEqual(converted.status, status)
            self.assertEqual(list(order.positions.values()), original_positions)
            self.assertEqual(order.events.count(), 2)

    def test_transition_and_edit_rollback_if_history_fails(self):
        order = self.create()
        for command, kwargs, target in (
            (release_order, {}, 'orders.services.lifecycle.event'),
            (edit_order, {'changes': {'notes': 'X'}}, 'orders.services.editing.event'),
        ):
            with patch(target, side_effect=RuntimeError('История недоступна')), self.assertRaises(RuntimeError):
                command(order_id=order.pk, expected_revision=1, actor=self.director, **kwargs)
            order.refresh_from_db()
            self.assertEqual((order.revision, order.status, order.notes), (1, 'preparation', ''))
            self.assertEqual(order.events.count(), 1)

    def test_direct_mutations_are_rejected(self):
        order = self.create()
        order.status = 'released'
        with self.assertRaises(ValidationError):
            order.save()
        with self.assertRaises(ValidationError):
            ProductionOrder.objects.filter(pk=order.pk).update(status='released')
        for record in (order.positions.first(), OrderOperation.objects.first(), Requirement.objects.first(), order.events.first()):
            with self.assertRaises(ValidationError):
                record.save()
            field = 'action' if isinstance(record, OrderEvent) else 'pk'
            with self.assertRaises(ValidationError):
                type(record).objects.filter(pk=record.pk).update(**{field: getattr(record, field)})
            with self.assertRaises(ProtectedError), transaction.atomic():
                type(record).objects.filter(pk=record.pk).delete()
        with self.assertRaises(ProtectedError), transaction.atomic():
            order.delete()


class ConcurrentServiceTests(TransactionTestCase):
    def setUp(self):
        setup_data(self)

    def race(self, operation):
        barrier = Barrier(2)

        def run():
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=self.director.pk)
                barrier.wait(timeout=10)
                try:
                    operation(actor)
                    return 'ok'
                except OrderConflict:
                    return 'conflict'
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: run(), range(2)))
        self.assertEqual(sorted(results), ['conflict', 'ok'])

    def test_concurrent_creation_same_number(self):
        self.race(lambda actor: create_order(actor=actor, number='RACE', equipment_id=self.equipment.pk, purpose='stock'))
        self.assertEqual(Order.objects.filter(number='RACE').count(), 1)
        self.assertEqual(ProductionOrder.objects.count(), 1)
        self.assertEqual(Chat.objects.get(), ProductionOrder.objects.get().chat)
        self.assertEqual(OrderEvent.objects.count(), 1)
        self.assertEqual(OrderPosition.objects.count(), 6)

    def test_concurrent_release(self):
        order = create_order(actor=self.director, number='RACE', equipment_id=self.equipment.pk, purpose='stock')
        self.race(lambda actor: release_order(order_id=order.pk, expected_revision=1, actor=actor))
        order.refresh_from_db()
        self.assertEqual((order.status, order.revision), ('released', 2))
        self.assertEqual(order.events.count(), 2)
        rows = Notification.objects.filter(event_type='released', object_id=order.pk)
        self.assertCountEqual(rows.values_list('recipient_id', flat=True), [self.director.pk, self.technical.pk])

    def test_concurrent_edit(self):
        order = create_order(actor=self.director, number='RACE', equipment_id=self.equipment.pk, purpose='stock')
        self.race(lambda actor: edit_order(order_id=order.pk, expected_revision=1, actor=actor, changes={'notes': 'Правка'}))
        order.refresh_from_db()
        self.assertEqual((order.notes, order.revision), ('Правка', 2))
        self.assertEqual(order.events.count(), 2)

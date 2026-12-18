from datetime import date
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, models, transaction
from django.test import TestCase
from django.urls import reverse

from notifications.models import Notification
from orders.models import ProductionOrder
from orders.services.exceptions import OrderConflict, OrderServiceError
from orders.tests.test_access import employee, marked_position
from orders.tests.test_inspection import InspectionFixture
from warehouse.models import FinishedEquipment, GoodsMovement, StorageLocation, Warehouse, WarehouseAccess
from warehouse.models import WarehouseOperation as Operation
from warehouse.services.finished_equipment import (
    list_finished_equipment, move_finished_equipment, receive_finished_equipment, ship_finished_equipment,
)


class FinishedEquipmentTests(InspectionFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.store = marked_position('Кладовщик 6.2', 'order_role_storekeeper')
        self.keeper = employee('keeper-62', self.store)
        self.warehouse.has_locations = True
        self.warehouse.save(update_fields=['has_locations'])
        self.other_warehouse = Warehouse.objects.create(
            name='Второй склад 6.2', code='stage62-other', kind='mixed', has_locations=True,
        )
        self.first = self.location(self.warehouse, 'A')
        self.second = self.location(self.warehouse, 'B')
        self.other = self.location(self.other_warehouse, 'C')
        self.grant(self.warehouse, Operation.RECEIVE_GOODS, Operation.VIEW_GOODS, Operation.WRITE_OFF_GOODS)

    def location(self, warehouse, code):
        return StorageLocation.objects.create(warehouse=warehouse, location_type='rack', code=code)

    def grant(self, warehouse, *operations):
        self.store.group.permissions.add(*Permission.objects.filter(
            content_type__app_label='warehouse', codename__in=operations,
        ))
        for operation in operations:
            WarehouseAccess.objects.create(position=self.store, warehouse=warehouse, operation=operation)

    def receive(self):
        self.call(receive_finished_equipment, self.keeper, location_id=self.first.pk)

    def test_order_chat_after_shipment(self):
        chat = self.order.chat
        detail = reverse('project_chats:detail', args=[chat.pk])
        feed = reverse('project_chats:feed', args=[chat.pk])
        self.client.force_login(self.inspector)
        self.assertEqual(self.client.get(feed).status_code, 404)
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.get(feed).status_code, 404)
        self.accept()
        self.client.force_login(self.inspector)
        self.assertEqual(self.client.get(feed).status_code, 200)
        self.client.force_login(self.keeper)
        self.assertContains(self.client.get(detail), 'chat-composer')
        self.assertEqual(self.client.post(detail, {
            'body': 'Комплект на складе', 'files': SimpleUploadedFile('stock.txt', b'stock'),
        }, HTTP_ACCEPT='application/json').status_code, 201)
        message = chat.messages.get()
        download = reverse('project_chats:download', args=[message.attachments.get().pk])
        self.receive()
        self.call(ship_finished_equipment, self.keeper)
        page = self.client.get(detail)
        self.assertContains(page, 'Переписка доступна для чтения')
        self.assertContains(page, 'Комплект на складе')
        self.assertNotContains(page, 'chat-composer')
        self.assertContains(self.client.get(feed), 'data-read-only')
        self.assertEqual(self.client.post(detail, {
            'files': SimpleUploadedFile('shipped.txt', b'shipped'),
        }).status_code, 403)
        self.assertEqual(chat.messages.count(), 1)
        self.assertEqual(b''.join(self.client.get(download).streaming_content), b'stock')
        self.client.force_login(self.inspector)
        unread = reverse('project_chats:unread')
        self.assertEqual(self.client.get(unread).json()['total'], 1)
        read = reverse('project_chats:read', args=[chat.pk])
        page = self.client.get(detail)
        self.assertContains(page, 'data-csrf-token="')
        self.assertEqual(self.client.post(read, {'message_id': message.pk}).status_code, 204)
        self.assertEqual(self.client.get(unread).json()['total'], 0)
        self.client.force_login(self.keeper)
        WarehouseAccess.objects.filter(position=self.store, operation=Operation.VIEW_GOODS).delete()
        self.assertEqual(self.client.get(download).status_code, 404)

    def test_finished_warehouse_pages_and_commands_respect_warehouse_scope(self):
        self.accept()
        catalog = reverse('warehouse:finished')
        history = reverse('warehouse:finished_history', args=[self.order.pk])
        fragment = {'X-Orders-Fragment': 'command'}
        self.client.force_login(self.inspector)
        self.assertEqual(self.client.get(catalog).status_code, 403)
        self.client.force_login(self.keeper)
        self.assertContains(self.client.get(catalog), 'Изготовлено на склад')
        receive = reverse('warehouse:finished_command', args=[self.order.pk, 'receive'])
        self.assertNotContains(self.client.get(receive, headers=fragment), str(self.other_warehouse.name))
        self.assertEqual(self.client.post(receive, {'location_id': self.other.pk, 'revision': self.order.revision},
                                          headers=fragment).status_code, 422)
        for action, payload in (('receive', {'location_id': self.first.pk}), ('move', {'location_id': self.second.pk}),
                                ('ship', {})):
            command = reverse('warehouse:finished_command', args=[self.order.pk, action])
            self.assertEqual(self.client.post(command, {'revision': self.order.revision, **payload},
                                              headers=fragment).status_code, 200)
            self.order.refresh_from_db()
        self.assertContains(self.client.get(catalog, {'status': 'shipped', 'q': '6.2'}), self.second.full_path)
        self.assertNotContains(self.client.get(catalog, {'status': 'stored'}), self.second.full_path)
        self.assertContains(self.client.get(history), 'Смена места хранения')
        self.assertContains(self.client.get(history), 'Отгрузка')

    def test_production_for_stock_receipt_movement_shipment_and_history(self):
        with self.assertRaises(OrderServiceError):
            self.receive()
        self.accept()
        with self.assertRaises(OrderServiceError):
            self.call(ship_finished_equipment, self.keeper)
        with self.assertRaises(PermissionDenied):
            self.call(receive_finished_equipment, self.inspector, location_id=self.first.pk)
        revision = self.order.revision
        goods_count = GoodsMovement.objects.count()
        self.receive()
        equipment = FinishedEquipment.objects.get(order=self.order)
        self.assertEqual((equipment.received_by, equipment.location, equipment.status),
                         (self.keeper, self.first, 'stored'))
        self.assertEqual(equipment.received_at, self.order.stored_at)
        with self.assertRaises(OrderConflict):
            receive_finished_equipment(actor=self.keeper, order_id=self.order.pk, expected_revision=revision,
                                       location_id=self.first.pk)
        with self.assertRaises(OrderServiceError):
            self.receive()
        with self.assertRaises(IntegrityError), transaction.atomic():
            FinishedEquipment.objects.create(order=self.order, location=self.first, received_by=self.keeper)
        self.call(move_finished_equipment, self.keeper, location_id=self.second.pk)
        self.call(ship_finished_equipment, self.keeper)
        with self.assertRaises(OrderServiceError):
            self.call(ship_finished_equipment, self.keeper)
        with self.assertRaises(OrderServiceError):
            self.call(move_finished_equipment, self.keeper, location_id=self.first.pk)
        equipment.refresh_from_db()
        self.assertEqual((equipment.location, equipment.status, equipment.shipped_by, equipment.shipped_at),
                         (self.second, 'shipped', self.keeper, self.order.shipped_at))
        row = list_finished_equipment(actor=self.keeper).get()
        self.assertEqual((row['number'], row['equipment'], row['customer'], row['planned_shipping'], row['status']),
                         ('6.2', self.order.equipment_name, '', None, 'shipped'))
        moved = self.order.events.get(action='finished_equipment_moved')
        self.assertEqual((moved.author, moved.before['location'], moved.after['location']),
                         (self.keeper, self.first.pk, self.second.pk))
        self.assertEqual(list(self.order.events.filter(action='transition').order_by('pk').values_list(
            'after__status', flat=True,
        )), ['released', 'production', 'inspection', 'accepted', 'stored', 'shipped'])
        self.assertEqual(GoodsMovement.objects.count(), goods_count)
        rows = Notification.objects.filter(object_id=self.order.pk)
        self.assertTrue(rows.filter(event_type='inspection-accepted', recipient=self.keeper).exists())
        for kind in ('stock-received', 'shipped'):
            self.assertTrue(rows.filter(event_type=kind, recipient=self.head).exists())
            self.assertFalse(rows.filter(event_type=kind, recipient=self.one).exists())

    def test_customer_order_and_warehouse_scope(self):
        self.make_order('6.2-отгрузка', customer='Заказчик')
        self.accept()
        with self.assertRaises(PermissionDenied):
            self.call(receive_finished_equipment, self.keeper, location_id=self.other.pk)
        self.second.is_active = False
        self.second.save(update_fields=['is_active'])
        with self.assertRaises(OrderServiceError):
            self.call(receive_finished_equipment, self.keeper, location_id=self.second.pk)
        self.receive()
        row = list_finished_equipment(actor=self.keeper).get()
        self.assertEqual((row['customer'], row['planned_shipping'], row['purpose']),
                         ('Заказчик', date(2034, 12, 31), 'customer'))
        self.assertFalse(list_finished_equipment(actor=self.inspector).exists())
        with self.assertRaises(PermissionDenied):
            self.call(move_finished_equipment, self.keeper, location_id=self.other.pk)
        self.grant(self.other_warehouse, Operation.RECEIVE_GOODS)
        self.call(move_finished_equipment, self.keeper, location_id=self.other.pk)
        self.assertFalse(list_finished_equipment(actor=self.keeper).exists())
        with self.assertRaises(PermissionDenied):
            self.call(ship_finished_equipment, self.keeper)
        self.grant(self.other_warehouse, Operation.VIEW_GOODS, Operation.WRITE_OFF_GOODS)
        self.call(ship_finished_equipment, self.keeper)
        self.assertEqual(list_finished_equipment(actor=self.keeper).get()['location_id'], self.other.pk)

    def test_invalid_lifecycle_and_receipt_rollback(self):
        original_revision = self.order.revision
        # Имитируем несогласованную старую запись без решения ОТК.
        orders = ProductionOrder.objects.filter(pk=self.order.pk)
        models.QuerySet.update(orders, status='accepted')
        with self.assertRaises(OrderServiceError):
            self.receive()
        self.order.refresh_from_db()
        self.assertEqual(self.order.revision, original_revision)
        self.assertFalse(FinishedEquipment.objects.filter(order=self.order).exists())
        models.QuerySet.update(orders, status='preparation')
        self.order.refresh_from_db()
        self.accept()
        original_revision = self.order.revision
        with patch('warehouse.services.finished_equipment.event', side_effect=RuntimeError('Ошибка журнала')):
            with self.assertRaises(RuntimeError):
                self.receive()
        self.order.refresh_from_db()
        self.assertEqual((self.order.revision, self.order.status), (original_revision, 'accepted'))
        self.assertFalse(FinishedEquipment.objects.filter(order=self.order).exists())
        self.receive()

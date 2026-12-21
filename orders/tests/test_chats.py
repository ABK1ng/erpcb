from datetime import date
from io import StringIO
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, models, transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.models import Equipment, ProductionArea
from equipment.permissions import DEPUTY_PRODUCTION_HEAD, DESIGNER, PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position, hire
from orders.models import AreaPosition, ProductionOrder
from orders.services import add_members, create_order, remove_members
from orders.services.chats import ensure_order_chat
from orders.services.exceptions import OrderConflict
from project_chats.models import Chat
from warehouse.models import Order

from .test_access import employee
from .test_services import setup_data


class OrderChatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setup_data(cls)
        cls.head_position = create_position(PRODUCTION_HEAD)
        deputy = create_position(DEPUTY_PRODUCTION_HEAD)
        cls.head = employee('head', cls.head_position, deputy)
        cls.deputy = employee('deputy', deputy)
        cls.designer = employee('designer', create_position(DESIGNER))
        Equipment.objects.filter(pk=cls.equipment.pk).update(responsible_designer=cls.designer)
        cls.operator = Position.objects.create(name='Оператор')
        AreaPosition.objects.create(area=cls.area, position=cls.operator)
        AreaPosition.objects.create(area=ProductionArea.objects.get(code='laser_cutting'), position=cls.operator)
        cls.part.operations.update(area=ProductionArea.objects.get(code='laser_cutting'))
        cls.automatic = employee('automatic', cls.operator)
        cls.retired = employee('retired', deputy)
        employment = cls.retired.employments.get()
        employment.termination_date = timezone.localdate()
        employment.save()
        cls.inactive = employee('inactive', deputy)
        type(cls.inactive).objects.filter(pk=cls.inactive.pk).update(is_active=False)
        cls.order = cls.create('125/2026')

    @classmethod
    def create(cls, number):
        return create_order(actor=cls.director, equipment_id=cls.equipment.pk, number=number,
                            purpose='customer', customer='Закрытый заказчик', planned_shipping=date(2034, 1, 1),
                            notes='Закрытые примечания')

    def url(self, name, *args):
        return reverse(f'project_chats:{name}', args=args or [self.order.chat_id])

    def send(self, body, **kwargs):
        return self.client.post(self.url('detail'), {'body': body, **kwargs}, HTTP_ACCEPT='application/json')

    def test_creation_and_unique_link(self):
        chat = self.order.chat
        self.assertEqual(chat.title, 'Заказ №125/2026 — Модель при утверждении')
        self.assertCountEqual(chat.members.all(), [
            self.director, self.technical, self.head, self.deputy, self.designer, self.automatic,
        ])
        self.assertEqual(ensure_order_chat(self.order.pk), chat)
        with self.assertRaises(OrderConflict):
            self.create('125/2026')
        second = self.create('126/2026')
        with self.assertRaises(IntegrityError), transaction.atomic():
            models.QuerySet.update(ProductionOrder.objects.filter(pk=second.pk), chat_id=chat.pk)
        self.assertEqual(Chat.objects.count(), 2)

    def test_creation_rolls_back_after_chat_insert(self):
        with patch('orders.services.chats.sync_order_chat_members', side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                self.create('Сбой')
        self.assertFalse(Order.objects.filter(number='Сбой').exists())
        self.assertEqual(ProductionOrder.objects.count(), 1)
        self.assertEqual(Chat.objects.count(), 1)

    def test_backfill_is_idempotent(self):
        chat_id = self.order.chat_id
        models.QuerySet.update(ProductionOrder.objects.filter(pk=self.order.pk), chat=None)
        Chat.objects.filter(pk=chat_id).delete()
        for count in (1, 0):
            output = StringIO()
            call_command('backfill_order_chats', stdout=output)
            self.assertIn(f'Обработано заказов: {count}', output.getvalue())
            self.order.refresh_from_db()
            self.assertEqual(self.order.chat, Chat.objects.get())
            self.assertTrue(self.order.chat.members.filter(pk=self.automatic.pk).exists())

    def test_team_history_attachments_counters_and_manual_add(self):
        hire(self.worker, self.operator)
        self.client.force_login(self.director)
        chat = self.order.chat
        chat.creator = self.director
        chat.save(update_fields=['creator'])
        self.assertEqual(self.client.post(self.url('members'), {'members': [self.worker.pk]}).status_code, 403)
        response = self.send('История', files=SimpleUploadedFile('history.txt', b'history'))
        self.assertEqual(response.status_code, 201)
        attachment = chat.messages.get().attachments.get()
        self.client.force_login(self.worker)
        self.assertEqual(self.client.get(self.url('download', attachment.pk)).status_code, 404)
        order = add_members(actor=self.head, order_id=self.order.pk, expected_revision=1, user_ids=self.worker.pk)
        self.assertTrue(chat.members.filter(pk=self.worker.pk).exists())
        order_url = reverse('orders:detail', args=[order.pk])
        page = self.client.get(self.url('detail'))
        self.assertContains(page, order_url)
        self.assertContains(page, 'История')
        self.assertNotContains(page, 'Закрытый')
        self.assertContains(self.client.get(order_url), self.url('detail'))
        self.assertEqual(self.client.get(reverse('project_chats:unread')).json()['chats'], {str(chat.pk): 1})
        self.assertEqual(b''.join(self.client.get(self.url('download', attachment.pk)).streaming_content), b'history')
        self.assertEqual(self.send('Сообщение рабочего').status_code, 201)
        member = order.members.get(user=self.worker)
        remove_members(actor=self.head, order_id=order.pk, expected_revision=order.revision, member_ids=member.pk)
        self.assertFalse(chat.members.filter(pk=self.worker.pk).exists())
        for url in [self.url('detail'), self.url('feed'), self.url('members'),
                    self.url('download', attachment.pk), order_url]:
            self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(self.url('read'), {'message_id': attachment.message_id}).status_code, 404)
        self.assertEqual(self.send('После исключения', files=SimpleUploadedFile('denied.txt', b'denied')).status_code, 404)
        self.assertEqual(self.client.get(reverse('project_chats:unread')).json(), {'total': 0, 'chats': {}})
        self.assertTrue(chat.messages.filter(author=self.worker, body='Сообщение рабочего').exists())

    def test_current_roles_and_other_grounds(self):
        self.client.force_login(self.head)
        employment = self.head.employments.get()
        employment.positions.add(self.operator)
        order = add_members(actor=self.head, order_id=self.order.pk, expected_revision=1, user_ids=self.head.pk)
        member = order.members.get(user=self.head)
        remove_members(actor=self.director, order_id=order.pk, expected_revision=order.revision, member_ids=member.pk)
        self.assertContains(self.client.get(self.url('members')), self.head.username)
        employment.positions.set([self.operator])
        self.assertEqual(self.client.get(self.url('feed')).status_code, 404)
        employment.positions.add(self.head_position)
        self.assertEqual(self.client.get(self.url('feed')).status_code, 200)
        employment.termination_date = timezone.localdate()
        employment.save()
        self.assertIn(self.client.get(self.url('feed')).status_code, (302, 404))
        self.client.force_login(self.designer)
        self.assertEqual(self.client.get(self.url('feed')).status_code, 200)
        Equipment.objects.filter(pk=self.equipment.pk).update(responsible_designer=None)
        self.assertEqual(self.client.get(self.url('feed')).status_code, 404)


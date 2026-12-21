from datetime import timedelta
from decimal import Decimal
from io import StringIO

from django.core.management import call_command
from django.db import transaction
from django.test import Client, TestCase
from django.urls import reverse

from orders.models import PlanStage, ProductionOrder
from orders.services import add_inspection_remark, assign_tasks, authorize_tasks, release_order
from orders.tests.test_execution import ExecutionFixture
from orders.tests.test_inspection import InspectionFixture

from .models import Notification
from .services import notify


class InboxTests(ExecutionFixture, TestCase):
    def rows(self, kind):
        return Notification.objects.filter(event_type=kind, object_id=self.order.pk)

    def sample(self, index):
        return notify(
            recipients=[self.one.pk, self.one.pk, self.director.pk], target=self.order,
            event_key=f'test:{index}', event_type='test', category='work', access_scope='team',
            title=f'Проверка {index}', url=reverse('orders:detail', args=[self.order.pk]),
        )

    def test_recipient_selection_and_batch_authorization(self):
        self.assertSetEqual(set(self.rows('created').values_list('recipient_id', flat=True)),
                            {self.director.pk, self.technical.pk, self.head.pk})
        self.assertSetEqual(set(self.rows('team-added').values_list('recipient_id', flat=True)),
                            {self.one.pk, self.two.pk})
        self.allow()
        self.assertSetEqual(set(self.rows('released').values_list('recipient_id', flat=True)),
                            {self.director.pk, self.technical.pk, self.head.pk, self.one.pk, self.two.pk})
        self.assertEqual(self.rows('tasks-available').count(), 2)
        self.assertTrue(all('2' in row.text for row in self.rows('tasks-available')))
        self.call(authorize_tasks, self.head, task_ids=[self.task.pk, self.group.pk], permission='allowed')
        self.assertEqual(self.rows('tasks-available').count(), 2)
        self.call(assign_tasks, self.head, task_ids=self.task.pk,
                  member_ids=[self.order.members.get(user=self.one).pk])
        self.assertEqual(list(self.rows('tasks-assigned').values_list('recipient_id', flat=True)), [self.one.pk])

    def test_service_idempotency_and_business_rollback(self):
        self.assertEqual(self.sample(1), 1)
        self.assertEqual(self.sample(1), 0)
        with transaction.atomic():
            release_order(order_id=self.order.pk, expected_revision=self.order.revision, actor=self.director)
            self.assertTrue(self.rows('released').exists())
            transaction.set_rollback(True)
        self.assertFalse(self.rows('released').exists())
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, ProductionOrder.Status.PREPARATION)

    def test_count_filters_pagination_read_and_access_revocation(self):
        for index in range(27):
            self.sample(index)
        inbox = reverse('notifications:inbox')
        count_url = reverse('notifications:unread')
        headers = {'X-Notification-Fragment': '1'}
        self.client.force_login(self.one)
        response = self.client.get(inbox, {'category': 'work', 'mode': 'unread'}, headers=headers)
        self.assertEqual(len(response.context['page'].object_list), 25)
        self.assertContains(response, 'page=2')
        response = self.client.get(inbox, {'page': 2}, headers=headers)
        self.assertEqual(len(response.context['page'].object_list), 3)
        self.assertContains(self.client.get(inbox), 'data-notification-count')
        self.assertEqual(self.client.get(count_url).json(), {'count': 28})
        row = self.rows('test').first()
        open_url = reverse('notifications:open', args=[row.pk])
        read_url = reverse('notifications:read', args=[row.pk])
        self.assertRedirects(self.client.get(open_url), row.url, fetch_redirect_response=False)
        self.assertEqual(self.client.get(read_url).status_code, 405)
        self.assertEqual(self.client.post(read_url, headers=headers).json(), {'count': 27})
        row.refresh_from_db()
        read_at = row.read_at
        self.client.post(read_url, headers=headers)
        row.refresh_from_db()
        self.assertEqual(row.read_at, read_at)
        self.client.force_login(self.two)
        self.assertEqual(self.client.get(open_url).status_code, 404)
        self.assertEqual(self.client.post(read_url).status_code, 404)
        self.client.force_login(self.one)
        self.assertEqual(self.client.post(reverse('notifications:read_all'), headers=headers).json(), {'count': 0})
        self.assertFalse(Notification.objects.filter(recipient=self.one, read_at=None).exists())
        self.assertTrue(Notification.objects.filter(recipient=self.two, read_at=None).exists())
        self.sample(28)
        self.one.employments.get().positions.clear()
        self.assertNotContains(self.client.get(inbox), 'Проверка 28')
        self.assertEqual(self.client.get(count_url).json(), {'count': 0})
        self.assertEqual(self.client.get(open_url).status_code, 404)
        self.assertEqual(self.client.post(read_url).status_code, 404)

    def test_profile_menu_order_and_unread_notification(self):
        self.client.force_login(self.one)
        inbox = reverse('notifications:inbox')
        dashboard = reverse('dashboard')
        response = self.client.get(dashboard)
        self.assertEqual(response.status_code, 200)
        sidebar, topbar = response.content.decode().split('</aside>', 1)
        topbar = topbar.split('</header>', 1)[0]
        chats = reverse('project_chats:index')
        for url in (chats, inbox):
            self.assertNotIn(f'href="{url}"', sidebar)
            self.assertEqual(topbar.count(f'href="{url}"'), 1)
        before_menu, menu = topbar.split('<ul class="dropdown-menu dropdown-menu-end">', 1)
        self.assertNotIn('ti-bell', before_menu)
        entries = (f'href="{reverse("profile")}"', f'href="{chats}"', f'href="{inbox}"',
                   'class="dropdown-divider"', f'action="{reverse("logout")}"')
        self.assertEqual([menu.index(entry) for entry in entries], sorted(menu.index(entry) for entry in entries))
        self.assertIn('class="ti ti-bell"', menu)
        badge = f'data-notification-count="{reverse("notifications:unread")}"'
        indicator = 'id="profile-unread-indicator" aria-hidden="true"'
        self.assertIn(f'{indicator}></span>', before_menu)
        self.assertIn(f'{badge}>1</span>', menu)
        self.assertIn('Непрочитанных уведомлений: 1', topbar)
        self.client.post(reverse('notifications:read_all'))
        response = self.client.get(dashboard)
        self.assertContains(response, f'{badge} hidden>0</span>')
        self.assertContains(response, f'{indicator} hidden></span>')

    def test_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.one)
        url = reverse('notifications:read_all')
        self.assertEqual(client.post(url).status_code, 403)
        client.get(reverse('notifications:inbox'))
        token = client.cookies['csrftoken'].value
        self.assertEqual(client.post(url, {'csrfmiddlewaretoken': token}).status_code, 302)

    def test_deadlines_shipping_thresholds_and_changed_plan(self):
        first = self.now
        due = first.date() + timedelta(days=7)
        self.order.planned_shipping = due
        self.order.save(update_fields=['planned_shipping'])
        for elapsed, total in ((0, 1), (3, 1), (4, 2), (6, 3), (7, 4), (8, 5), (9, 5)):
            self.now = first + timedelta(days=elapsed)
            for _ in range(2):
                call_command('check_notification_deadlines', stdout=StringIO())
            self.assertEqual(self.rows('shipping-deadline').filter(recipient=self.head).count(), total)
        new_due = self.now.date() + timedelta(days=1)
        self.order.planned_shipping = new_due
        self.order.save(update_fields=['planned_shipping'])
        call_command('check_notification_deadlines', stdout=StringIO())
        rows = self.rows('shipping-deadline').filter(recipient=self.head)
        self.assertEqual(rows.count(), 6)
        self.assertIn(new_due.strftime('%d.%m.%Y'), rows.first().text)
        self.assertFalse(self.rows('shipping-deadline').filter(recipient=self.one).exists())

    def test_planned_task_and_assembly_dates(self):
        due = self.now.date() + timedelta(days=1)
        PlanStage.objects.create(order=self.order, task=self.task, planned_end=due)
        PlanStage.objects.create(order=self.order, assembly=self.group.assembly, planned_end=due)
        call_command('check_notification_deadlines', stdout=StringIO())
        self.assertTrue(self.rows('task-deadline').filter(recipient=self.head).exists())
        self.assertTrue(self.rows('assembly-deadline').filter(recipient=self.head).exists())
        self.task.status = 'completed'
        self.task.save(update_fields=['status'])
        self.now += timedelta(days=2)
        call_command('check_notification_deadlines', stdout=StringIO())
        self.assertEqual(self.rows('task-deadline').filter(recipient=self.head).count(), 1)
        self.assertEqual(self.rows('assembly-deadline').filter(recipient=self.head).count(), 2)


class InspectionNotificationsTests(InspectionFixture, TestCase):
    def test_readiness_and_inspection_events(self):
        part = self.version.parts.get(name='Вторая')
        part.goods_nomenclature = self.goods
        part.material_consumption = Decimal('0.350')
        part.consumption_unit = 'm'
        part.save()
        self.make_order('К-125/2026', customer='Закрытый заказчик')
        self.ready()
        assembly = Notification.objects.filter(object_id=self.order.pk, event_type='assembly-ready')
        self.assertTrue(assembly.filter(recipient=self.one).exists())
        self.assertTrue(assembly.filter(recipient=self.head).exists())
        attempt = self.submit()
        self.assertTrue(Notification.objects.filter(object_id=self.order.pk, event_type='inspection-submitted',
                                                    recipient=self.inspector).exists())
        self.begin(attempt)
        self.fill(attempt)
        self.call(add_inspection_remark, self.inspector, inspection_id=attempt.pk, comment='Закрытое замечание')
        self.decide(attempt, 'returned')
        returned = Notification.objects.filter(object_id=self.order.pk, event_type='inspection-returned')
        self.assertTrue(returned.filter(recipient=self.head).exists())
        self.assertFalse(returned.filter(recipient=self.one).exists())
        for secret in ('Закрытый заказчик', 'Закрытое замечание'):
            self.assertFalse(Notification.objects.filter(text__contains=secret).exists())

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from equipment.models import Equipment, EquipmentVersion
from equipment.permissions import CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER, TECHNICAL_DIRECTOR
from equipment.tests.access_fixtures import create_position, hire
from orders.models import PlanStage, WorkTask
from orders.services import add_inspection_remark, create_order, finish_work
from orders.services.daily import plan_daily
from orders.tests.test_access import employee, marked_position
from orders.tests.test_execution import ExecutionFixture
from orders.tests.test_inspection import InspectionFixture
from project_chats.models import Chat, Message
from warehouse.models import GoodsMovement, StorageLocation, Warehouse, WarehouseAccess, WarehouseOperation
from warehouse.services.finished_equipment import receive_finished_equipment


class DashboardAssertions:
    def home(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'dashboard/home.html')
        cards = response.context['cards']
        self.assertEqual(len(cards), len({card.key for card in cards}))
        for card in cards:
            self.assertContains(response, f'data-dashboard-card="{card.key}"', count=1)
        return response, {card.key: card.value for card in cards}


class DashboardAuthTests(DashboardAssertions, TestCase):
    def test_login_logout_next_and_expired_session(self):
        home, login = reverse('dashboard'), reverse('login')
        self.assertRedirects(self.client.get(home), f'{login}?next=/')
        user = get_user_model().objects.create_user('employee', password='test-password')
        hire(user)
        credentials = {'username': user.username, 'password': 'test-password'}
        self.assertRedirects(self.client.post(login, credentials), home)
        self.assertRedirects(self.client.post(reverse('logout')), login)
        target = reverse('profile')
        self.assertRedirects(self.client.get(target), f'{login}?next={target}')
        self.assertRedirects(self.client.post(login, {**credentials, 'next': target}), target)
        session = self.client.session
        session.set_expiry(timezone.now() - timedelta(seconds=1))
        session.save()
        self.assertRedirects(self.client.get(home), f'{login}?next=/')

    def test_no_business_permissions_even_for_staff(self):
        user = get_user_model().objects.create(username='administrator', first_name='Анна', is_staff=True)
        hire(user)
        response, cards = self.home(user)
        self.assertEqual(cards, {'messages': 0, 'notifications': 0})
        self.assertEqual(response.context['quick_links'], [])
        self.assertContains(response, 'Здравствуйте, Анна!')
        self.assertContains(response, 'Действующих должностей нет')
        self.assertIn('no-store', response.headers['Cache-Control'])

    def test_empty_superuser_dashboard(self):
        user = get_user_model().objects.create_superuser('root')
        response, cards = self.home(user)
        self.assertGreater(len(cards), 10)
        self.assertEqual(set(cards.values()), {0})
        self.assertNotIn('own_tasks', cards)
        for _, url in response.context['quick_links']:
            self.assertEqual(self.client.get(url).status_code, 200, url)


class DashboardProductionTests(DashboardAssertions, ExecutionFixture, TestCase):
    def test_order_metrics_and_combined_roles(self):
        day = timezone.localdate()
        for number, offset in [('past', -1), ('today', 0), ('week', 7), ('later', 8)]:
            create_order(actor=self.director, number=number, equipment_id=self.equipment.pk, purpose='customer',
                         customer='Заказчик', planned_shipping=day + timedelta(days=offset))
        self.together()
        _, cards = self.home(self.director)
        self.assertEqual((cards['active_orders'], cards['production_orders'], cards['overdue_orders']), (5, 1, 1))
        self.assertNotIn('upcoming_shipping', cards)
        _, cards = self.home(self.technical)
        self.assertEqual((cards['active_orders'], cards['upcoming_shipping']), (5, 2))
        self.assertNotIn('overdue_orders', cards)

        deputy = create_position(DEPUTY_PRODUCTION_HEAD)
        _, cards = self.home(employee('deputy', deputy))
        self.assertEqual(cards['production_orders'], 1)
        self.assertIn('active_tasks', cards)
        employment = self.director.employments.get()
        technical = self.technical.employments.get().positions.get()
        employment.positions.add(deputy, technical)
        response, cards = self.home(self.director)
        self.assertEqual(cards['upcoming_shipping'], 2)
        self.assertIn('active_tasks', cards)
        self.assertEqual(len(response.context['positions']), 3)
        employment.termination_date = day
        employment.save()
        self.assertRedirects(self.client.get(reverse('dashboard')), f"{reverse('login')}?next=/")
        self.director.refresh_from_db()
        hire(self.director)
        response, cards = self.home(self.director)
        self.assertEqual(set(cards), {'messages', 'notifications'})
        self.assertFalse(response.context['positions'])
        self.assertFalse(response.context['quick_links'])

    def test_active_and_overdue_tasks_use_actual_plans(self):
        self.together()
        day = timezone.localdate()
        PlanStage.objects.create(order=self.order, task=self.task, planned_end=day - timedelta(days=1))
        assignments = list(self.task.assignments.values_list('pk', flat=True))
        self.call(plan_daily, self.head, day=day - timedelta(days=1), assignment_ids=assignments, planned=True)
        self.call(plan_daily, self.head, day=day + timedelta(days=1), assignment_ids=assignments[:1], planned=True)
        _, cards = self.home(self.head)
        self.assertEqual(cards['active_tasks'], self.order.tasks.exclude(status=WorkTask.Status.COMPLETED).count())
        self.assertEqual(cards['overdue_tasks'], 1)

    def test_worker_scope_current_work_and_personal_completion(self):
        self.together()
        response, cards = self.home(self.one)
        self.assertEqual(cards['own_tasks'], 1)
        self.assertEqual(cards['current_task'], f'Задание №{self.task.pk}')
        self.assertContains(response, 'В работе')
        self.assertNotIn('active_tasks', cards)
        self.call(finish_work, self.one, task_id=self.task.pk)
        self.task.refresh_from_db()
        self.assertNotEqual(self.task.status, WorkTask.Status.COMPLETED)
        _, cards = self.home(self.one)
        self.assertEqual((cards['own_tasks'], cards['finished_today']), (0, 1))
        _, cards = self.home(self.two)
        self.assertEqual((cards['own_tasks'], cards['finished_today']), (1, 0))

    def test_equipment_permissions_and_distinct_template_counts(self):
        chief_pos = create_position(CHIEF_DESIGNER)
        chief = employee('chief', chief_pos)
        designer = employee('designer', create_position(DESIGNER))
        Equipment.objects.filter(pk=self.equipment.pk).update(responsible_designer=designer)
        EquipmentVersion.objects.create(equipment=self.equipment, status='draft', created_by=designer, number='2')
        EquipmentVersion.objects.create(equipment=self.equipment, status='pending', created_by=chief, number='3')
        _, cards = self.home(chief)
        self.assertEqual((cards['equipment'], cards['drafts'], cards['pending_versions']), (1, 1, 1))
        _, cards = self.home(designer)
        self.assertEqual((cards['assigned_equipment'], cards['own_drafts']), (1, 1))
        self.assertNotIn('pending_versions', cards)
        _, cards = self.home(self.technical)
        self.assertEqual(cards['pending_versions'], 1)
        designer.employments.get().positions.add(chief_pos)
        _, cards = self.home(designer)
        self.assertEqual(cards['pending_versions'], 1)
        self.assertEqual(cards['own_drafts'], 1)

    def test_unread_counters_respect_visible_targets(self):
        chat = Chat.objects.create(title='Доступный чат', creator=self.two)
        chat.members.add(self.one, self.two)
        Message.objects.create(chat=chat, author=self.two, body='Сообщение')
        Message.objects.create(chat=chat, author=self.one, body='Мой ответ')
        other = Chat.objects.create(title='Чужой чат', creator=self.two)
        Message.objects.create(chat=other, author=self.two, body='Закрытое сообщение')
        _, cards = self.home(self.one)
        self.assertEqual(cards['messages'], 1)
        self.assertGreater(cards['notifications'], 0)
        member = self.order.members.get(user=self.one)
        member.left_at = timezone.now()
        member.save(update_fields=['left_at'])
        _, cards = self.home(self.one)
        self.assertEqual(cards['notifications'], 0)


class DashboardStockAndQualityTests(DashboardAssertions, InspectionFixture, TestCase):
    def test_inspection_progress_and_return(self):
        self.ready()
        attempt = self.submit()
        _, cards = self.home(self.inspector)
        self.assertEqual((cards['inspection_waiting'], cards['inspection_running'], cards['inspection_rework']), (1, 0, 0))
        self.begin(attempt)
        _, cards = self.home(self.inspector)
        self.assertEqual((cards['inspection_waiting'], cards['inspection_running']), (0, 1))
        self.call(add_inspection_remark, self.inspector, inspection_id=attempt.pk, comment='Проверить сопряжение')
        self.fill(attempt)
        self.decide(attempt, 'returned')
        _, cards = self.home(self.inspector)
        self.assertEqual((cards['inspection_running'], cards['inspection_rework']), (0, 1))

    def test_warehouse_receipt_stock_and_journal_scopes(self):
        position = marked_position('Склад', 'order_role_storekeeper')
        keeper = employee('keeper', position)
        operations = [WarehouseOperation.JOURNAL_GOODS, WarehouseOperation.RECEIVE_GOODS, WarehouseOperation.VIEW_GOODS]
        position.group.permissions.add(*Permission.objects.filter(content_type__app_label='warehouse', codename__in=operations))
        for operation in operations:
            WarehouseAccess.objects.create(position=position, warehouse=self.warehouse, operation=operation)
        self.warehouse.has_locations = True
        self.warehouse.save(update_fields=['has_locations'])
        location = StorageLocation.objects.create(warehouse=self.warehouse, location_type='rack', code='A')
        other = Warehouse.objects.create(name='Недоступный', code='hidden', kind='mixed')
        GoodsMovement.objects.create(type='write_off', nomenclature=self.goods, length_mm=100, warehouse=other,
                                     user_ref=self.one)
        self.accept()
        _, cards = self.home(keeper)
        self.assertEqual((cards['movements_today'], cards['pending_receipt'], cards['finished_stock']), (1, 1, 0))
        self.call(receive_finished_equipment, keeper, location_id=location.pk)
        _, cards = self.home(keeper)
        self.assertEqual((cards['pending_receipt'], cards['finished_stock']), (0, 1))
        WarehouseAccess.objects.filter(position=position, operation=WarehouseOperation.VIEW_GOODS).update(warehouse=other)
        _, cards = self.home(keeper)
        self.assertEqual(cards['finished_stock'], 0)

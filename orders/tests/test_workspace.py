from datetime import time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.test import Client, TestCase
from django.urls import reverse

from orders.models import DailyAssignment, ExtraShift, Inspection, WorkInterval, WorkResult
from orders.services import add_members, assign_tasks, assign_weekend, authorize_tasks, create_order, release_order

from .test_execution import ExecutionFixture


class WorkspaceTests(ExecutionFixture, TestCase):
    fragment = {'X-Orders-Fragment': 'workspace'}

    def setUp(self):
        super().setUp()
        self.url = reverse('orders:workspace')
        self.timer = reverse('orders:workspace_time')
        self.client.force_login(self.one)

    def command_url(self, action):
        return reverse('orders:workspace_action', args=[action])

    def post(self, action, *, status=200, task=None, **data):
        self.order.refresh_from_db()
        if not action.startswith('overtime-'):
            data = {'order_id': self.order.pk, 'expected_revision': self.order.revision, **data}
            if action != 'correct':
                data.setdefault('task_id', (task or self.task).pk)
        response = self.client.post(self.command_url(action), data, headers=self.fragment)
        self.assertEqual(response.status_code, status, response.content[:350])
        self.assertIn('message', response.json())
        return response.json()['message']

    def move_clock(self, hour, minute=0, *, days=0):
        self.now = self.now.replace(hour=hour, minute=minute) + timedelta(days=days)

    def test_navigation_scope_and_csrf(self):
        self.allow()
        other = create_order(actor=self.director, number='Секретный заказ', equipment_id=self.equipment.pk,
                             purpose='stock')
        private = create_order(actor=self.director, number='Мой клиентский заказ', equipment_id=self.equipment.pk,
                               purpose='customer', planned_shipping=self.now.date(), customer='Секретный клиент',
                               notes='Секретные реквизиты')
        add_members(actor=self.head, order_id=private.pk, expected_revision=private.revision, user_ids=self.one.pk)
        anonymous = Client()
        self.assertEqual(anonymous.get(self.url).status_code, 302)
        anonymous.force_login(self.head)
        self.assertEqual(anonymous.get(self.url).status_code, 403)
        self.assertEqual(anonymous.get(self.timer).status_code, 403)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.one)
        response = client.get(self.url)
        self.assertContains(response, 'title="Моя работа" aria-current="page"')
        self.assertContains(response, 'Текущее задание')
        self.assertContains(response, 'Общая очередь', count=2)
        self.assertContains(response, 'Мой клиентский заказ')
        self.assertNotContains(response, 'Секретный заказ')
        self.assertNotContains(response, 'Секретный клиент')
        self.assertNotContains(response, 'Секретные реквизиты')
        self.assertNotContains(response, 'Управленческий отчёт')
        self.assertNotContains(response, 'order-command-modal')
        self.assertIn('no-store', response['Cache-Control'])
        start = self.command_url('start')
        data = {'order_id': self.order.pk, 'task_id': self.task.pk, 'expected_revision': self.order.revision}
        self.assertEqual(client.get(start).status_code, 405)
        self.assertEqual(client.post(start, data).status_code, 403)
        self.assertEqual(client.post(start, data, headers={'X-CSRFToken': client.cookies['csrftoken'].value}).status_code, 302)
        self.post('start', status=403, order_id=other.pk, task_id=other.tasks.first().pk)

    def test_assigned_today_and_previous_day_and_unavailable_reason(self):
        self.call(release_order, self.director)
        self.call(assign_tasks, self.head, task_ids=self.task.pk, member_ids=self.order.members.get(user=self.one).pk)
        self.call(assign_tasks, self.head, task_ids=self.group.pk, member_ids=self.order.members.get(user=self.two).pk)
        assignment = self.task.assignments.get()
        DailyAssignment.objects.create(assignment=assignment, date=self.now.date() - timedelta(days=1))
        response = self.client.get(self.url, headers=self.fragment)
        self.assertTemplateUsed(response, 'orders/_workspace.html')
        self.assertEqual([r['task'].pk for r in response.context['today']], [self.task.pk])
        self.assertNotContains(response, f'id="work-task-{self.group.pk}"')
        self.assertContains(response, 'Ожидается разрешение руководителя')
        self.post('start', status=403)
        self.call(authorize_tasks, self.head, task_ids=self.task.pk, permission='allowed')
        self.post('start', task=self.group, status=403)
        self.post('start')
        self.assertEqual(self.client.get(self.url).context['current']['task'].pk, self.task.pk)

    def test_switch_pause_resume_finish_and_restore(self):
        self.allow()
        self.post('start')
        self.move_clock(8)
        self.post('start', task=self.group)
        response = self.client.get(self.url)
        self.assertEqual(response.context['current']['task'].pk, self.group.pk)
        self.assertEqual([r['task'].pk for r in response.context['paused']], [self.task.pk])
        self.assertContains(response, f'?section=structure&amp;position={self.group.assembly_id}')
        self.assertContains(response, 'Материал при утверждении')
        self.assertContains(response, '350 мм')
        self.move_clock(8, 15)
        self.post('pause', task=self.group)
        self.assertIsNone(self.client.get(self.timer).json()['active_task'])
        self.post('resume')
        self.client.logout()
        self.client.force_login(self.one)
        self.assertEqual(self.client.get(self.timer).json()['active_task'], self.task.pk)
        self.move_clock(8, 30)
        self.post('finish')
        response = self.client.get(self.url)
        self.assertIsNone(response.context['current'])
        self.assertEqual([r['task'].pk for r in response.context['completed']], [self.task.pk])
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'started')

    def test_partial_joint_report_repeat_and_corrections(self):
        self.clock.side_effect = lambda: self.now
        self.together()
        self.move_clock(8)
        revision = self.order.revision
        joint = uuid4()
        self.post('result', item_id=self.item.pk, quantity=1, joint_id=joint)
        self.assertIn('изменён', self.post('result', item_id=self.item.pk, expected_revision=revision,
                                         quantity=1, joint_id=joint, status=409))
        first = WorkResult.objects.get()
        self.client.force_login(self.two)
        self.assertEqual(self.client.get(self.url).context['history'], [])
        self.assertIn('уже учтена', self.post('result', item_id=self.item.pk, quantity=1, joint_id=joint, status=409))
        self.post('correct', result_id=first.pk, quantity=0, reason='Попытка', status=403)
        self.client.force_login(self.one)
        self.post('result', item_id=self.item.pk, quantity=-1, status=422)
        self.post('result', item_id=self.group.items.first().pk, quantity=1, status=403)
        response = self.client.get(self.url)
        self.assertEqual(response.context['current']['done'], 1)
        self.assertEqual(response.context['snapshot']['total_time'], '01:00:00')
        self.assertContains(response, 'Сдать остаток (1)')
        self.post('result', item_id=self.item.pk, quantity='', remaining=1)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        self.post('correct', result_id=first.pk, quantity=0, reason='Лишняя деталь')
        response = self.client.get(self.url)
        self.assertContains(response, 'Первоначально 1 · Сейчас 0')
        self.assertContains(response, '1 → 0')
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'started')
        self.assertFalse(self.order.tasks.filter(is_rework=True).exists())
        Inspection.objects.create(order=self.order, number=1, submitted_by=self.head)
        self.assertIn('Обратитесь к руководителю', self.post('correct', result_id=first.pk, quantity=1,
                                                           reason='После передачи в ОТК', status=403))

    def test_preauthorized_partial_and_dependent_correction(self):
        component = self.order.positions.get(kind='component', source_id=self.component.pk)
        self.enterContext(patch('orders.services.readiness._component_receipts',
                                return_value={component.pk: Decimal('7.5')}))
        self.allow()
        self.call(assign_tasks, self.head, task_ids=self.task.pk, member_ids=self.order.members.get(user=self.two).pk)
        self.call(authorize_tasks, self.head, task_ids=self.task.pk, permission='when_ready')
        self.post('start', task=self.group)
        for item in self.group.items.all():
            self.post('result', task=self.group, item_id=item.pk, quantity=item.planned_quantity // 2)
        own_result = WorkResult.objects.filter(item__task=self.group).first()
        self.client.force_login(self.two)
        response = self.client.get(self.url)
        row = next(r for r in response.context['available'] if r['task'].pk == self.task.pk)
        self.assertEqual(row['rows'][0]['available'], 1)
        self.assertEqual(row['rows'][0]['remaining'], 2)
        self.post('start')
        self.assertContains(self.client.get(self.url), 'Сдать доступное (1)')
        self.post('result', item_id=self.item.pk, quantity=2, status=422)
        self.post('result', item_id=self.item.pk, remaining=1)
        self.client.force_login(self.one)
        self.assertIn('Обратитесь к руководителю', self.post('correct', result_id=own_result.pk, quantity=0,
                                                           reason='Проверка зависимости', status=422))

    def test_server_clock_break_manual_pause_and_overtime(self):
        self.clock.side_effect = lambda: self.now
        self.allow()
        self.post('start')
        self.move_clock(8, 21)
        data = self.client.get(self.timer).json()
        self.assertEqual(data['current_time'], '01:20:00')
        self.assertEqual(data['total_time'], data['current_time'])
        self.assertEqual(data['label'], 'Перерыв до 08:30')
        self.move_clock(8, 29)
        self.assertEqual(self.client.get(self.timer).json()['current_time'], data['current_time'])
        self.move_clock(8, 31)
        self.assertEqual(self.client.get(self.timer).json()['times']['regular'], '01:21:00')
        self.post('pause')
        self.move_clock(10, 31)
        self.assertIsNone(self.client.get(self.timer).json()['active_task'])
        self.assertEqual(self.client.get(self.timer).json()['times']['regular'], '01:21:00')
        self.move_clock(16)
        self.assertContains(self.client.get(self.url), 'Начать переработку')
        self.post('overtime-start', end='18:00')
        self.post('overtime-start', end='18:00', status=422)
        self.post('resume')
        shift = ExtraShift.objects.get(user=self.one)
        self.move_clock(17)
        self.client.force_login(self.two)
        self.post('overtime-extend', shift_id=shift.pk, end='19:00', status=403)
        self.assertEqual(self.client.get(self.timer).json()['total_time'], '00:00:00')
        self.client.force_login(self.one)
        self.post('overtime-extend', shift_id=shift.pk, end='19:00')
        self.assertEqual(self.client.get(self.timer).json()['shift_end'], '19:00')
        self.move_clock(18)
        self.post('overtime-stop', shift_id=shift.pk)
        self.assertEqual(self.client.get(self.timer).json()['times']['overtime'], '02:00:00')
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

    def test_weekend_schedule_shows_only_own_shift_and_limits_start(self):
        self.clock.side_effect = lambda: self.now
        self.allow()
        saturday = self.now.date() + timedelta(days=5)
        self.call(assign_weekend, self.head, day=saturday, start=time(8), end=time(12),
                  user_ids=self.one.pk, task_ids=self.task.pk, breaks=[])
        self.call(assign_weekend, self.head, day=saturday, start=time(9), end=time(13),
                  user_ids=self.two.pk, task_ids=self.group.pk, breaks=[])
        self.move_clock(7, days=5)
        response = self.client.get(self.url)
        self.assertContains(response, 'Назначенная выходная смена 08:00–12:00')
        self.assertNotContains(response, '09:00–13:00')
        self.assertEqual([r['task'].pk for r in response.context['today']], [self.task.pk])
        self.post('start', status=403)
        self.move_clock(8)
        self.post('overtime-start', end='19:00', status=422)
        self.assertEqual(self.client.post(self.command_url('weekend-assign')).status_code, 404)
        self.post('start', task=self.group, status=403)
        self.post('start')
        self.move_clock(10)
        self.assertEqual(self.client.get(self.timer).json()['times']['weekend'], '02:00:00')
        self.move_clock(12)
        self.assertIsNone(self.client.get(self.timer).json()['active_task'])
        self.assertEqual([r['task'].pk for r in self.client.get(self.url).context['paused']], [self.task.pk])

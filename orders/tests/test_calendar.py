from datetime import time, timedelta
from unittest.mock import patch

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from equipment.permissions import DEPUTY_PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import CalendarException, DailyAssignment, OrderEvent, WorkResult
from orders.services import (
    assign_tasks, assign_weekend, create_order, order_readiness, start_overtime, start_task, time_totals,
)
from orders.services.daily import plan_daily
from orders.services.planning import PLAN_ACTION

from .test_access import employee, marked_position
from .test_execution import ExecutionFixture


COMMAND = {'X-Orders-Fragment': 'command'}


class CalendarTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        for model, field in ((OrderEvent, 'occurred_at'), (WorkResult, 'reported_at')):
            self.enterContext(patch.object(model._meta.get_field(field), '_get_default', lambda: timezone.now()))
        self.client.force_login(self.head)
        self.day = self.now.date()
        self.calendar_url = reverse('orders:calendar')

    def calendar(self, mode='day', day=None, **filters):
        response = self.client.get(self.calendar_url, {'mode': mode, 'date': day or self.day, **filters},
                                   headers={'X-Orders-Fragment': 'calendar'})
        self.assertEqual(response.status_code, 200)
        return response

    def plan(self, targets, start=None, end=None, *, expected=200):
        response = self.client.post(reverse('orders:calendar_plan', args=[self.order.pk]), {
            'revision': self.order.revision, 'targets': targets,
            'planned_start': start or '', 'planned_end': end or '',
        }, headers=COMMAND)
        self.assertEqual(response.status_code, expected, response.context and response.context.get('form', ''))
        self.order.refresh_from_db()
        return response

    def assign(self, *users):
        self.call(assign_tasks, self.head, task_ids=self.task.pk,
                  member_ids=list(self.order.members.filter(user__in=users).values_list('pk', flat=True)))
        return {a.member.user_id: a.pk for a in self.task.assignments.select_related('member')}

    def test_calendar_periods_and_filters(self):
        self.plan(['order'], self.day, self.day + timedelta(days=2))
        self.plan([f'area:{self.area.pk}'], self.day)
        for mode, count in (('day', 1), ('week', 7), ('month', 31)):
            response = self.calendar(mode, order=self.order.pk, equipment=self.equipment.pk, area=self.area.pk)
            self.assertEqual(len(response.context['days']), count)
            self.assertContains(response, 'Начало по плану')
            self.assertContains(response, f'order={self.order.pk}')
            self.assertNotContains(response, 'id="production-calendar"')
        self.assertNotContains(self.calendar(status='shipped'), 'Начало по плану')
        self.assertContains(self.client.get(self.calendar_url), 'id="production-calendar"')
        self.assertFalse(self.calendar(order=2147483647).context['valid'])
        self.assertFalse(self.calendar('gantt', first=self.day, last=self.day - timedelta(days=1)).context['valid'])

    def test_individual_bulk_history_and_no_execution(self):
        targets = [f'area:{self.area.pk}', f'assembly:{self.task.assembly_id}', f'task:{self.task.pk}',
                   f'operation:{self.item.operation_id}']
        self.plan(['order'], self.day, self.day + timedelta(days=1))
        self.plan(targets, self.day - timedelta(days=2), self.day - timedelta(days=1))
        self.assertEqual(self.order.stages.count(), len(targets))
        self.assertEqual(self.order.status, self.order.Status.PREPARATION)
        self.assertIsNone(self.order.started_at)
        self.task.refresh_from_db()
        self.assertEqual(self.task.permission, self.task.Permission.BLOCKED)
        self.assertFalse(self.task.assignments.exists())
        response = self.calendar('gantt', order=self.order.pk, first=self.day - timedelta(days=3), last=self.day)
        self.assertContains(response, 'Сроки за границами заказа')
        self.assertContains(response, 'Просрочено')
        self.plan(targets, self.day, self.day - timedelta(days=1), expected=422)
        self.plan([f'task:{self.task.pk}'])
        self.assertIsNone(self.task.plan_stage.planned_start)
        history = self.order.events.filter(action=PLAN_ACTION).order_by('pk')
        self.assertEqual(history.count(), 6)
        last = history.last()
        self.assertEqual(last.author, self.head)
        self.assertEqual(last.before['planned_start'], (self.day - timedelta(days=2)).isoformat())
        self.assertIsNone(last.after['planned_start'])
        self.assertEqual(last.occurred_at.date(), self.day)
        page = self.client.get(reverse('orders:detail', args=[self.order.pk]), {'section': 'history'})
        self.assertContains(page, 'Изменены плановые сроки')

    def test_bulk_orders_rollback_and_permission(self):
        first = self.order
        self.prepare('B')
        second = self.order
        url = reverse('orders:calendar_orders_plan')
        data = {'orders': [f'{first.pk}:{first.revision}', f'{second.pk}:{second.revision + 1}'],
                'planned_start': self.day, 'planned_end': self.day}
        self.assertEqual(self.client.post(url, data, headers=COMMAND).status_code, 409)
        first.refresh_from_db()
        self.assertIsNone(first.planned_start)
        data['orders'][1] = f'{second.pk}:{second.revision}'
        self.assertEqual(self.client.post(url, data, headers=COMMAND).status_code, 200)
        for order in (first, second):
            order.refresh_from_db()
            self.assertEqual(order.planned_start, self.day)
        self.client.force_login(self.one)
        self.assertEqual(self.client.post(url, data, headers=COMMAND).status_code, 403)

    def test_gantt_registered_intervals_and_progress(self):
        self.plan(['order', f'task:{self.task.pk}'], self.day - timedelta(days=1), self.day + timedelta(days=1))
        self.allow()
        self.assign(self.one)
        self.call(start_task, task_id=self.task.pk)
        self.now += timedelta(minutes=15)
        self.report(self.item.planned_quantity)
        response = self.calendar('gantt', order=self.order.pk, first=self.day - timedelta(days=1),
                                 last=self.day + timedelta(days=2))
        order = response.context['rows'][0]
        self.assertEqual(order['start'], self.day - timedelta(days=1))
        self.assertEqual(order['actual_start'], self.day)
        self.assertIsNone(order['actual_end'])
        self.assertEqual(order['percent'], order_readiness(actor=self.head, order_id=self.order.pk).equipment.operation_percent)

        def descendants(row):
            yield row
            for child in row.get('children', ()):
                yield from descendants(child)

        task = next(row for row in descendants(order) if row['key'] == f'task:{self.task.pk}')
        self.assertEqual((task['actual_start'], task['actual_end'], task['percent']), (self.day, self.day, 100))
        self.assertContains(response, 'production-gantt-bar bg-info')
        self.assertContains(response, f'task={self.task.pk}')
        self.assertContains(response, '<details')
        self.assertContains(self.calendar(), 'Фактическое окончание')
        self.assertNotContains(self.calendar('gantt'), f'task={self.task.pk}')

    def test_daily_rollover_holidays_shifts_and_private_events(self):
        self.allow()
        assignments = self.assign(self.one, self.two)
        friday = self.day + timedelta(days=4 - self.day.weekday())
        monday = friday + timedelta(days=3)
        tuesday = monday + timedelta(days=1)
        saturday = friday + timedelta(days=1)
        self.call(plan_daily, self.head, day=friday, assignment_ids=[assignments[self.one.pk]], planned=True)
        self.call(plan_daily, self.head, day=monday, assignment_ids=[assignments[self.two.pk]], planned=True)
        workday_url = reverse('orders:calendar_day')
        for day, kind, end in ((monday, 'holiday', ''), (tuesday, 'short', '14:00'),
                               (saturday + timedelta(days=1), 'working', '')):
            self.assertEqual(self.client.post(workday_url, {'day': day, 'kind': kind, 'shift_end': end},
                                              headers=COMMAND).status_code, 200)
        self.call(assign_weekend, self.head, day=saturday, start=time(7), end=time(15),
                  user_ids=[self.one.pk], task_ids=[self.task.pk])
        self.assertContains(self.calendar(day=saturday), 'Выходная смена')
        self.assertEqual(self.client.post(workday_url, {'day': saturday, 'kind': 'working'},
                                         headers=COMMAND).status_code, 422)
        self.now += friday - self.day
        self.assertContains(self.calendar(day=monday), 'Праздник')
        self.assertNotContains(self.calendar(day=monday), 'Перенесено')
        self.assertContains(self.calendar(day=saturday + timedelta(days=1)), 'Перенесённый рабочий день')
        self.assertContains(self.calendar(day=saturday + timedelta(days=1)), 'Перенесено')
        self.assertNotContains(self.calendar(day=saturday), 'Перенесено')
        self.assertNotContains(self.calendar(day=tuesday, employee=self.one.pk), 'Перенесено')
        self.now += monday - friday
        self.assertContains(self.calendar(day=tuesday, employee=self.one.pk), 'Перенесено')
        self.assertNotContains(self.calendar(day=tuesday + timedelta(days=1), employee=self.one.pk), 'Перенесено')
        self.assertContains(self.calendar(day=tuesday), '14:00')
        self.assertEqual(DailyAssignment.objects.count(), 2)
        self.client.force_login(self.one)
        self.assertNotContains(self.calendar(day=monday), f'Задание № {self.task.pk}')
        self.assertContains(self.calendar(day=tuesday), 'Исходная дата')
        self.assertNotContains(self.calendar(day=tuesday), '>two<')
        self.assertEqual(self.client.get(self.calendar_url, {'mode': 'gantt'}).status_code, 403)
        self.assertEqual(self.client.get(workday_url).status_code, 403)
        self.client.force_login(self.two)
        self.assertNotContains(self.calendar(day=saturday), 'Выходная смена')
        self.assertTrue(CalendarException.objects.filter(date=monday, working=False).exists())

    def test_partial_and_completed_daily_state(self):
        self.allow()
        assignment = self.assign(self.one)[self.one.pk]
        self.call(plan_daily, self.head, day=self.day, assignment_ids=[assignment], planned=True)
        self.call(start_task, task_id=self.task.pk)
        self.now += timedelta(minutes=15)
        self.report(1)
        self.assertContains(self.calendar(), 'Частично выполнено')
        self.report(self.item.planned_quantity - 1)
        measured = time_totals(actor=self.head, order_id=self.order.pk)
        self.assertEqual(self.client.post(reverse('orders:calendar_day'), {
            'day': self.day, 'kind': 'short', 'shift_end': '14:00',
        }, headers=COMMAND).status_code, 422)
        self.assertEqual(time_totals(actor=self.head, order_id=self.order.pk), measured)
        self.assertContains(self.calendar(), 'Выполнено')
        self.assertNotContains(self.calendar(day=self.day + timedelta(days=1)), 'Перенесено')

    def test_carry_history_survives_later_plan_removal(self):
        self.allow()
        assignment = self.assign(self.one)[self.one.pk]
        self.call(plan_daily, self.head, day=self.day, assignment_ids=[assignment], planned=True)
        self.now += timedelta(days=2)
        self.call(plan_daily, self.head, day=self.day, assignment_ids=[assignment], planned=False)
        self.assertContains(self.calendar(day=self.day), 'План на день')
        self.assertContains(self.calendar(day=self.day + timedelta(days=1)), 'Перенесено')
        self.assertNotContains(self.calendar(day=self.day + timedelta(days=2)), 'Перенесено')

    def test_shipping_events_and_hidden_customer(self):
        order = create_order(actor=self.director, number='КАЛ-ОТГР', equipment_id=self.equipment.pk,
                             purpose='customer', customer='Закрытое имя', planned_shipping=self.day)
        response = self.calendar('gantt', order=order.pk)
        self.assertContains(response, 'План отгрузки')
        self.assertContains(response, 'production-gantt-bar bg-warning')
        self.assertNotContains(response, 'Закрытое имя')
        keeper = employee('keeper-calendar', marked_position('Склад календаря', 'order_role_storekeeper'))
        self.client.force_login(keeper)
        self.assertContains(self.calendar(order=order.pk), 'План отгрузки')
        self.assertNotContains(self.calendar(order=order.pk), 'Закрытое имя')

    def test_overtime_respects_employee_and_order_filters(self):
        self.allow()
        self.assign(self.one)
        self.now = self.now.replace(hour=17)
        start_overtime(actor=self.one, end=time(19))
        self.assertContains(self.calendar(employee=self.one.pk), 'Переработка')
        self.assertNotContains(self.calendar(order=self.order.pk), 'Переработка')
        self.call(start_task, task_id=self.task.pk)
        self.assertContains(self.calendar(order=self.order.pk), 'Переработка')
        self.client.force_login(self.two)
        self.assertNotContains(self.calendar(), 'Переработка')

    def test_management_roles_csrf_and_foreign_targets(self):
        deputy = employee('deputy-calendar', create_position(DEPUTY_PRODUCTION_HEAD))
        url = reverse('orders:calendar_plan', args=[self.order.pk])
        day_url = reverse('orders:calendar_day')
        for user in (self.director, self.technical, self.head, deputy):
            self.client.force_login(user)
            self.assertContains(self.client.get(url), 'Плановые сроки')
            self.assertContains(self.client.get(day_url), 'Настроить рабочий день')
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.head)
        self.assertEqual(strict.post(url, {'targets': ['order']}).status_code, 403)
        original = self.order
        self.prepare('B')
        self.assertEqual(self.client.post(url, {
            'revision': original.revision, 'targets': [f'task:{self.task.pk}'], 'planned_start': self.day,
        }, headers=COMMAND).status_code, 422)

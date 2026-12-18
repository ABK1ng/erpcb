from datetime import time, timedelta
from unittest.mock import patch

from django.db import connection, models
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from equipment.models import ProductionArea
from equipment.permissions import DEPUTY_PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import DailyAssignment, OrderEvent, PlanStage, ProductionOrder, ResultCorrection, TaskItem, WorkResult
from orders.services import (
    OrderAccess, assign_tasks, assign_weekend, authorize_tasks, correct_result, create_rework, order_materials,
    order_readiness, pause_task, plan_external, resume_task, return_external, send_external,
    start_overtime, start_task, time_totals,
)
from orders.services.materials import material_deficits
from orders.services.readiness import readiness_overview
from warehouse.models import GoodsPiece, Warehouse

from .test_access import employee, marked_position
from .test_execution import ExecutionFixture


class DashboardTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        for model, field in ((OrderEvent, 'occurred_at'), (WorkResult, 'reported_at'), (ResultCorrection, 'created_at')):
            self.enterContext(patch.object(model._meta.get_field(field), '_get_default', lambda: timezone.now()))

    def report_data(self, **params):
        response = self.client.get(reverse('orders:production_data'), params)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('no-store', response['Cache-Control'])
        return response.json()

    def detail(self, user, **params):
        self.client.force_login(user)
        return self.client.get(reverse('orders:detail', args=[self.order.pk]), params)

    def cards(self, data):
        return {card['key']: card['value'] for card in data['cards']}

    def chart(self, data, name):
        return next(row['rows'] for row in data['charts'] if row['title'] == name)

    def test_permissions_on_page_api_and_overview(self):
        self.together()
        self.now += timedelta(minutes=25)
        deputy = employee('deputy-dashboard', create_position(DEPUTY_PRODUCTION_HEAD))
        keeper = employee('keeper-dashboard', marked_position('Склад отчётов', 'order_role_storekeeper'))
        for user in (self.director, self.technical, self.head, deputy):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(reverse('orders:production'))
                self.assertContains(response, 'Аналитика производства')
                self.assertContains(response, 'one')
                self.assertEqual(self.cards(self.report_data())['busy'], 2)
        for user in (self.one, keeper):
            for route in ('orders:production', 'orders:production_data'):
                self.client.force_login(user)
                self.assertEqual(self.client.get(reverse(route)).status_code, 403)
                self.assertEqual(self.client.get(reverse(route), headers={'X-Orders-Fragment': 'dashboard'}).status_code, 403)
        response = self.detail(self.one, period='today')
        self.assertContains(response, 'Мои трудозатраты')
        self.assertNotContains(response, '<td>two</td>')
        self.assertNotContains(response, 'Аналитика производства')
        response = self.detail(keeper)
        self.assertContains(response, 'Дефицит материалов')
        self.assertNotContains(response, 'Готовность оборудования')
        self.assertNotContains(response, 'Трудозатраты')

    def test_current_metrics_filters_daily_completion_and_historical_events(self):
        self.allow()
        self.call(assign_tasks, self.head, task_ids=self.task.pk,
                  member_ids=self.order.members.get(user=self.one).pk)
        assignment = self.task.assignments.get()
        today = self.now.date()
        DailyAssignment.objects.create(assignment=assignment, date=today)
        self.call(start_task, task_id=self.task.pk)
        self.now += timedelta(minutes=15)
        self.report(self.item.planned_quantity)
        self.client.force_login(self.head)
        data = self.report_data(order=self.order.pk, area=self.area.pk, equipment=self.equipment.pk, period='today')
        self.assertEqual(self.cards(data), dict(active=1, production=1, inspection=0, shipping=0,
                                               overdue=0, busy=0, completed=1))
        self.assertEqual(data['completed'][0]['id'], self.task.pk)
        response = self.client.get(data['completed'][0]['url'])
        self.assertContains(response, f'№ {self.task.pk} · Завершено')
        daily = self.chart(data, 'Выполнение ежедневного плана')
        self.assertEqual([bar['value'] for bar in daily[0]['bars']], [1, 1])
        self.assertEqual(self.chart(data, 'Динамика выполнения операций')[0]['bars'][0]['value'],
                         self.item.planned_quantity)
        self.assertEqual(self.report_data(status='inspection')['orders'], [])
        other_area, _ = ProductionArea.objects.get_or_create(code='dashboard-test', defaults={'name': 'Прочий'})
        self.assertEqual(self.report_data(area=other_area.pk)['orders'], [])
        past = (today - timedelta(days=1)).isoformat()
        later = (today + timedelta(days=1)).isoformat()
        outside = self.report_data(period='custom', first=past, last=past)
        self.assertEqual(self.cards(outside)['completed'], 0)
        self.assertEqual(self.chart(outside, 'Динамика выполнения операций'), [])
        self.assertEqual(outside['time']['seconds'], 0)
        for invalid in ({'period': 'custom'}, {'period': 'custom', 'first': later, 'last': past}, {'order': '999999'}):
            response = self.client.get(reverse('orders:production_data'), invalid)
            self.assertEqual(response.status_code, 400)
            self.assertIn('errors', response.json())
        self.now += timedelta(days=1)
        self.call(correct_result, result_id=self.item.results.get().pk, quantity=0, reason='Исправление выпуска')
        correction = self.chart(self.report_data(period='today'), 'Динамика выполнения операций')
        self.assertEqual([bar['value'] for bar in correction[0]['bars']], [0, -self.item.planned_quantity])
        response = self.detail(self.head, period='custom', first=today, last=today)
        chart = response.context['overview_charts'][0]
        self.assertEqual(len(chart['rows']), 1)
        self.assertGreater(chart['rows'][0]['bars'][0]['value'], 0)
        response = self.detail(self.head, period='today')
        self.assertEqual(response.context['overview_charts'][0]['rows'][0]['bars'][0]['value'], 0)

    def test_occupancy_and_time_by_direct_node_work_and_kind(self):
        self.together()
        self.now += timedelta(minutes=84)
        self.call(pause_task, self.two, task_id=self.task.pk)
        self.client.force_login(self.head)
        data = self.report_data()
        self.assertEqual({row['employee']: row['state'] for row in data['occupancy']},
                         {'one': 'break', 'two': 'paused'})
        self.assertEqual(self.cards(data)['busy'], 1)
        self.now += timedelta(minutes=10)
        self.call(start_task, self.one, task_id=self.group.pk)
        self.call(create_rework, self.head, area_id=self.area.pk, assembly_id=self.group.assembly_id,
                  member_ids=self.order.members.get(user=self.two).pk, description='Доработать', reason='design')
        rework = self.order.tasks.get(is_rework=True)
        self.call(authorize_tasks, self.head, task_ids=rework.pk, permission='allowed')
        self.call(start_task, self.two, task_id=rework.pk)
        self.now += timedelta(minutes=20)
        data = self.report_data(metric='busy')
        self.assertEqual({row['state'] for row in data['occupancy']}, {'working'})
        self.assertCountEqual([(row['employee'], row['rework'], row['node']) for row in data['time']['detail']], [
            ('one', False, self.task.assembly.name), ('one', False, self.group.assembly.name),
            ('two', False, self.task.assembly.name), ('two', True, self.group.assembly.name),
        ])
        self.assertAlmostEqual(sum(row['seconds'] for row in data['time']['detail']), data['time']['seconds'], places=3)
        totals = time_totals(actor=self.head, order_id=self.order.pk)
        self.assertAlmostEqual(data['time']['seconds'], totals['regular'].total_seconds(), delta=1)
        self.assertEqual([bar['label'] for bar in data['charts'][-1]['rows'][0]['bars']], ['Человеко-время'])
        self.assertAlmostEqual(self.chart(data, 'Основные работы и доработки')[1]['bars'][0]['value'], 1200, delta=1)
        self.now = self.now.replace(hour=16, minute=1)
        self.assertEqual({row['state'] for row in self.report_data()['occupancy']}, {'no_task'})

    def test_deficits_stage_links_and_bulk_readiness(self):
        self.allow()
        self.call(start_task, task_id=self.task.pk)
        warehouse = Warehouse.objects.create(name='Склад дашборда', code='dashboard', kind='mixed')
        GoodsPiece.objects.create(nomenclature=self.goods, warehouse=warehouse, length_mm=3000)
        pk = self.order.pk
        today = self.now.date()
        stage = PlanStage.objects.create(order=self.order, operation=self.item.operation,
                                         planned_start=today - timedelta(days=2), planned_end=today - timedelta(days=1))
        self.client.force_login(self.head)
        access = OrderAccess.for_user(self.head)
        self.assertEqual(material_deficits(access=access, order_ids=[pk])[pk], tuple(
            row for row in order_materials(actor=self.head, order_id=pk) if row.deficit
        ))
        self.assertEqual(readiness_overview(access=access, order_ids=[pk])[pk],
                         order_readiness(actor=self.head, order_id=pk).equipment)
        data = self.report_data(period='custom', first=today - timedelta(days=2), last=today)
        self.assertEqual(data['stages'][0]['planned_end'], stage.planned_end.isoformat())
        self.assertIsNone(data['stages'][0]['actual_end'])
        self.assertEqual(len(self.client.get(data['stages'][0]['url']).context['stage_page']), 1)
        issues = data['problems'][0]['issues']
        self.assertTrue(any(issue['label'].startswith('Передача в ОТК') for issue in issues))
        missed = next(issue for issue in issues if issue['label'].startswith('Просроченное задание'))
        self.assertEqual(missed['url'], reverse('orders:detail', args=[pk]) + f'?section=tasks&task={self.task.pk}')
        deficit = next(issue for issue in issues if issue['label'].startswith('Дефицит'))
        response = self.client.get(deficit['url'])
        self.assertEqual(len(response.context['page']), 1)
        self.assertGreater(response.context['page'][0][0].deficit, 0)
        response = self.client.get(reverse('orders:production'), {'metric': 'production'},
                                   headers={'X-Orders-Fragment': 'dashboard'})
        self.assertTemplateUsed(response, 'orders/_dashboard.html')
        self.assertNotContains(response, '<!DOCTYPE html>')

    def test_current_snapshot_without_historical_evidence_does_not_create_points(self):
        self.allow()
        models.QuerySet.update(TaskItem.objects.filter(pk=self.item.pk), completed_quantity=1)
        response = self.detail(self.head, period='today')
        self.assertEqual(response.context['summary']['data'].completed_operations, 1)
        self.assertEqual(response.context['overview_charts'][0]['rows'], [])
        self.assertContains(response, 'журнал не позволяет восстановить процент')

    def test_external_returns_in_operation_history_without_employee_time(self):
        self.allow()
        operation_ids = [self.item.operation_id]
        self.call(plan_external, self.technical, operation_ids=operation_ids)
        self.call(send_external, self.technical, operation_ids=operation_ids)
        self.client.force_login(self.technical)
        pending = self.report_data()
        issue = next(issue for issue in pending['problems'][0]['issues'] if 'Сторонняя обработка' in issue['label'])
        self.assertContains(self.client.get(issue['url']), 'Подтвердить возврат')
        self.assertEqual(self.chart(pending, 'Динамика выполнения операций'), [])
        self.now += timedelta(minutes=10)
        self.call(return_external, self.technical, operation_ids=operation_ids)
        data = self.report_data()
        self.assertEqual(self.chart(data, 'Динамика выполнения операций')[0]['bars'][0]['value'],
                         self.item.planned_quantity)
        self.assertEqual(data['time']['seconds'], 0)
        chart = self.detail(self.technical).context['overview_charts'][0]
        self.assertGreater(chart['rows'][0]['bars'][0]['value'], 0)

    def test_regular_overtime_and_weekend_are_separate_in_the_period(self):
        self.clock.side_effect = lambda: self.now
        self.allow()
        monday = self.now.date()
        saturday = monday + timedelta(days=5)
        self.call(assign_weekend, self.head, day=saturday, start=time(8), end=time(11),
                  user_ids=[self.one.pk], task_ids=[self.task.pk])
        self.call(start_task, task_id=self.task.pk)
        self.now = self.now.replace(hour=16)
        start_overtime(actor=self.one, end=time(18))
        self.call(resume_task, task_id=self.task.pk)
        self.now = (self.now + timedelta(days=5)).replace(hour=8)
        self.call(resume_task, task_id=self.task.pk)
        self.now = self.now.replace(hour=9)
        self.client.force_login(self.head)
        data = self.report_data(period='custom', first=monday, last=saturday)
        dashboard_time = self.chart(data, 'Рабочее время по видам')
        self.assertEqual([row['bars'][0]['value'] for row in dashboard_time], [470 * 60, 120 * 60, 50 * 60])
        self.assertEqual(data['time']['seconds'], (470 + 120 + 50) * 60)
        self.assertEqual(self.report_data(period='today')['time']['seconds'], 50 * 60)

    def test_summary_query_count_does_not_grow_per_order(self):
        self.allow()
        self.call(start_task, task_id=self.task.pk)
        self.client.force_login(self.head)
        with CaptureQueriesContext(connection) as single:
            self.report_data()
        for number in ('B', 'C', 'D'):
            self.prepare(number)
            self.allow()
            self.call(start_task, task_id=self.task.pk)
        with CaptureQueriesContext(connection) as multiple:
            self.assertEqual(len(self.report_data()['orders']), 4)
        self.assertEqual(len(single), len(multiple))

    def test_shipping_inspection_and_overdue_cards_match_their_results(self):
        day = self.now.date()
        states = (
            ('A', 'inspection', day + timedelta(days=7)),
            ('B', 'stored', day - timedelta(days=1)),
            ('C', 'shipped', day - timedelta(days=1)),
        )
        for number, status, planned in states:
            if number != 'A':
                self.prepare(number)
            stamp = timezone.now()
            models.QuerySet.update(
                ProductionOrder.objects.filter(pk=self.order.pk), status=status, planned_shipping=planned,
                released_at=stamp, released_by=self.director, started_at=stamp,
                stored_at=stamp if status in ('stored', 'shipped') else None,
                shipped_at=stamp if status == 'shipped' else None,
            )
        self.client.force_login(self.director)
        report = self.report_data(period='custom', first=day - timedelta(days=1), last=day + timedelta(days=7))
        for metric, expected in (('active', ['A', 'B']), ('inspection', ['A']), ('shipping', ['B']),
                                 ('overdue', ['B'])):
            self.assertEqual(self.cards(report)[metric], len(expected))
            data = self.report_data(metric=metric)
            self.assertEqual([row['number'] for row in data['orders']], expected)
        chart = self.chart(report, 'План и факт отгрузки')
        self.assertEqual([[bar['value'] for bar in row['bars']] for row in chart], [[2, None], [None, 1], [1, None]])
        self.assertTrue(any(row['label'].startswith('Отгрузка до') for group in report['problems']
                            if group['number'] == 'A' for row in group['issues']))

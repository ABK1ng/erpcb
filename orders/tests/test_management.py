from datetime import timedelta

from django.test import TestCase
from django.urls import reverse

from custom_user.models import Position
from orders.models import AreaPosition, DailyAssignment, ExtraShift, Inspection, WorkInterval
from orders.services import finish_work, record_result, release_order, start_task

from .test_execution import ExecutionFixture
from warehouse.models import GoodsMovement

from .test_inspection import InspectionFixture


FRAGMENT = {'X-Orders-Fragment': 'command'}


class CommandClient:
    def action(self, action, data=None, *, expected=200, order=None):
        order = order or self.order
        url = reverse('orders:manage', args=[order.pk, action])
        if data is None:
            response = self.client.get(url, headers=FRAGMENT)
        else:
            response = self.client.post(url, {'revision': order.revision, **data}, headers=FRAGMENT)
            order.refresh_from_db()
        self.assertEqual(response.status_code, expected, response.context and response.context.get('form', ''))
        return response

    def section(self, section, **params):
        return self.client.get(reverse('orders:detail', args=[self.order.pk]),
                               {'section': section, **params}, headers={'X-Orders-Fragment': 'section'})


class ProductionManagementTests(CommandClient, ExecutionFixture, TestCase):
    def test_queue_restriction_retains_historical_work_and_rejects_active_exclusion(self):
        self.client.force_login(self.head)
        self.action('authorize', {'task_ids': [self.task.pk, self.group.pk], 'permission': 'allowed'}, expected=422)
        self.allow()
        self.action('queue', {'task_ids': [self.task.pk]})
        for worker in (self.one, self.two):
            self.call(start_task, worker, task_id=self.task.pk)
        member = self.order.members.get(user=self.one)
        restriction = {'task_ids': [self.task.pk], 'member_ids': [member.pk]}
        self.action('restrict', restriction, expected=422)
        self.call(finish_work, self.two, task_id=self.task.pk)
        self.action('restrict', restriction)
        self.assertFalse(self.task.assignments.get(member__user=self.two).enabled)
        self.assertTrue(WorkInterval.objects.filter(user=self.two, assignment__task=self.task).exists())
        self.assertFalse(self.task in self.queue('queue', self.two))
        self.action('assign', {'task_ids': [self.task.pk], 'member_ids': [self.order.members.get(user=self.two).pk]})
        self.assertTrue(self.task.assignments.get(member__user=self.two).enabled)

    def test_daily_time_history_and_private_sections(self):
        self.allow()
        self.client.force_login(self.head)
        member = self.order.members.get(user=self.one)
        self.action('assign', {'task_ids': [self.task.pk], 'member_ids': [member.pk]})
        assignment = self.task.assignments.get(member=member)
        day = self.now.date()
        values = {'assignment_ids': [assignment.pk], 'day': day.isoformat(), 'planned': '1'}
        self.action('daily', values)
        self.assertTrue(DailyAssignment.objects.filter(assignment=assignment, date=day).exists())
        self.assertContains(self.section('planning', day=day.isoformat()), 'Запланировано')
        self.assertContains(self.section('planning', day=(day + timedelta(days=1)).isoformat()), 'Перенесено')
        self.call(start_task, self.one, task_id=self.task.pk)
        self.call(record_result, self.one, task_id=self.task.pk, item_id=self.item.pk, quantity=1)
        self.now += timedelta(minutes=20)
        self.call(finish_work, self.one, task_id=self.task.pk)
        self.assertContains(self.section('planning', day=day.isoformat()), 'Выполнено')
        interval = WorkInterval.objects.get(assignment=assignment)
        self.action('time-correct', {'interval_id': interval.pk, 'start': f'{day}T07:01',
                                     'end': f'{day}T07:15', 'reason': 'Уточнено по смене'})
        self.assertContains(self.section('time'), 'Уточнено по смене')
        self.client.force_login(self.two)
        self.assertEqual(self.section('time').status_code, 403)
        self.action('daily', values, expected=403)

    def test_area_positions_only_existing_roles_and_duties(self):
        position = Position.objects.create(name='Вторая должность')
        request = {'area_id': self.area.pk, 'position_id': position.pk}
        url = reverse('orders:configure_new', args=['areas'])
        self.client.force_login(self.technical)
        self.assertEqual(self.client.post(url, request).status_code, 403)
        self.client.force_login(self.head)
        self.assertEqual(self.client.post(url, request, headers=FRAGMENT).status_code, 200)
        link = AreaPosition.objects.get(area=self.area, position=position)
        self.assertContains(self.client.get(reverse('orders:configuration', args=['areas'])), position.name)
        self.assertEqual(self.client.post(reverse('orders:configure', args=['areas', link.pk]), request,
                                          headers=FRAGMENT).status_code, 200)
        self.assertFalse(AreaPosition.objects.filter(pk=link.pk).exists())

    def test_weekend_shift_selection_and_display(self):
        self.allow()
        self.client.force_login(self.head)
        day = self.now.date() + timedelta(days=(5 - self.now.weekday()) % 7 or 7)
        self.action('weekend', {'user_ids': [self.one.pk, self.two.pk], 'task_ids': [self.task.pk],
                                'day': day.isoformat(), 'start': '09:00', 'end': '12:30'})
        self.assertEqual(ExtraShift.objects.filter(kind='weekend', assignments__task=self.task).count(), 2)
        response = self.section('time')
        self.assertContains(response, '09:00')
        self.assertContains(response, '12:30')

    def test_external_commands_and_history(self):
        self.client.force_login(self.head)
        self.action('external-plan', {'operation_ids': [self.item.operation_id]}, expected=403)
        self.client.force_login(self.technical)
        self.action('external-plan', {'operation_ids': [self.item.operation_id]})
        self.assertContains(self.section('external'), 'Сначала разрешите производство заказа')
        self.call(release_order, self.director)
        self.action('external-send', {'operation_ids': [self.item.operation_id]})
        self.action('external-return', {'all_eligible': '1'})
        self.assertContains(self.section('external'), 'Возвращено')
        self.assertEqual(self.order.events.filter(action='external_processing').count(), 3)


class InspectionManagementTests(CommandClient, InspectionFixture, TestCase):
    def test_component_distribution_form_and_remaining_quantity(self):
        supply = GoodsMovement.objects.create(type='write_off', nomenclature=self.goods, length_mm=17000,
                                              warehouse=self.warehouse, order=self.order.warehouse_order, user_ref=self.one)
        self.client.force_login(self.head)
        self.assertContains(self.action('allocate'), self.goods.name_display)
        data = {'requirement_id': self.requirement.pk, 'movement_id': supply.pk,
                'quantity': str(self.requirement.quantity)}
        self.action('allocate', data)
        row = next(row for row in self.section('materials').context['component_allocation']
                   if row['pk'] == self.requirement.pk)
        self.assertEqual((row['received'], row['assigned'], row['free']),
                         (17, self.requirement.quantity, 17 - self.requirement.quantity))
        self.assertEqual(GoodsMovement.objects.filter(order=self.order.warehouse_order).count(), 1)

    def test_inspection_commands_rework_and_repeat_acceptance(self):
        self.ready()
        self.client.force_login(self.head)
        self.assertContains(self.section('inspection'), 'Есть комплектующие без складской привязки')
        self.action('inspection-submit', self.confirmation)
        self.client.force_login(self.inspector)
        self.assertContains(self.client.get(reverse('orders:inspection_queue')), self.order.warehouse_order.number)
        first = self.order.inspections.latest('number')
        self.action('inspection-start', {'inspection_id': first.pk})
        first.refresh_from_db()
        self.assertContains(self.section('inspection'), first.checklist_snapshot[0]['text'])
        self.fill(first)
        item = first.checklist_snapshot[0]
        self.action('inspection-result', {'inspection_id': first.pk, 'item_id': item['id'],
                                          'verdict': 'failed', 'comment': 'Проверить зазор'})
        self.action('inspection-return', {'inspection_id': first.pk})
        first.refresh_from_db()
        remark = first.results.get(verdict='failed')
        self.client.force_login(self.head)
        self.assertContains(self.section('inspection'), 'Создать доработку')
        member = self.order.members.get(user=self.one)
        self.action('rework', {'area_id': self.area.pk, 'member_ids': [member.pk], 'description': 'Устранить зазор',
                               'reason': 'inspection', 'remark_id': remark.pk, 'planned_minutes': 10})
        rework = self.order.tasks.get(is_rework=True)
        self.action('authorize', {'task_ids': [rework.pk], 'permission': 'allowed'})
        self.assertContains(self.section('rework'), 'Устранить зазор')
        self.produce(rework)
        self.action('inspection-submit', self.confirmation)
        second = self.order.inspections.latest('number')
        self.client.force_login(self.inspector)
        self.action('inspection-start', {'inspection_id': second.pk})
        second.refresh_from_db()
        self.fill(second)
        self.action('inspection-accept', {'inspection_id': second.pk}, expected=422)
        self.action('inspection-confirm', {'inspection_id': second.pk, 'remark_id': remark.pk, 'comment': 'Зазор устранён'})
        self.action('inspection-accept', {'inspection_id': second.pk})
        self.assertEqual(self.order.status, 'accepted')
        self.assertEqual(self.order.inspections.filter(status=Inspection.Status.RETURNED).count(), 1)
        self.assertContains(self.section('inspection'), 'Зазор устранён')


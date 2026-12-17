from datetime import timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.utils import timezone

from orders.models import ChecklistItem, Inspection, InspectionResult, ReworkDetail, WorkInterval
from orders.services import (
    authorize_tasks, correct_result, correct_time, create_rework, has_open_rework, pause_task,
    record_result, record_rework_time, release_order, rework_tasks, start_task, time_totals,
)
from orders.services.exceptions import OrderServiceError

from .test_execution import ExecutionFixture


class ReworkTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.args = dict(area_id=self.area.pk, member_ids=list(self.order.members.values_list('pk', flat=True)),
                         description='Правка', reason='design')

    def create(self, **kwargs):
        self.call(create_rework, self.head, **(self.args | kwargs))
        return self.order.tasks.filter(is_rework=True).latest('pk')

    def test_validation_and_rollback(self):
        for change in (dict(description=' '), dict(reason=''), dict(reason='unknown'), dict(reason='other'),
                       dict(planned_minutes=-1), dict(member_ids=[]), dict(area_id=999999),
                       dict(reason='inspection'), dict(part_id=self.task.assembly_id),
                       dict(original_id=self.task.pk, assembly_id=self.group.assembly_id)):
            with self.subTest(change=change), self.assertRaises(OrderServiceError):
                self.create(**change)
        for actor in (self.one, self.technical):
            with self.assertRaises(PermissionDenied):
                self.call(create_rework, actor, **self.args)
        self.assertFalse(ReworkDetail.objects.exists())
        self.assertFalse(self.order.tasks.filter(is_rework=True).exists())
        other = self.create(reason='other', explanation='Перенос крепления', planned_minutes=60)
        self.assertIsNone(other.assembly_id)
        self.assertEqual(other.rework.planned_minutes, 60)
        self.assertEqual(other.rework.explanation, 'Перенос крепления')

    def test_part_and_inspection(self):
        inspection = Inspection.objects.create(order=self.order, submitted_by=self.head, number=1)
        remark = InspectionResult.objects.create(
            inspection=inspection, item=ChecklistItem.objects.create(text='Размер'),
            text='Размер', verdict='failed', remark='Проверить размер',
        )
        inspection.status, inspection.inspector, inspection.decided_at = 'returned', self.head, timezone.now()
        inspection.save()
        part = self.order.positions.get(kind='part', source_id=self.part.pk)
        task = self.create(part_id=part.pk, original_id=self.group.pk, reason='inspection', remark_id=remark.pk)
        self.assertEqual(task.assembly_id, self.group.assembly_id)
        self.assertEqual(task.rework.remark, remark)
        self.assertTrue(has_open_rework(actor=self.head, order_id=self.order.pk, part_id=part.pk))
        self.prepare('Б')
        self.args['member_ids'] = self.order.members.first().pk
        for fields in (dict(part_id=part.pk), dict(original_id=task.pk), dict(remark_id=remark.pk)):
            with self.assertRaises(PermissionDenied):
                self.create(**fields)

    def test_joint_rework_preserves_original(self):
        self.allow()
        self.call(start_task, task_id=self.task.pk)
        self.now += timedelta(minutes=10)
        self.report(2)
        initial = time_totals(actor=self.head, order_id=self.order.pk, is_rework=False)
        first = self.create(original_id=self.task.pk)
        second = self.create(assembly_id=self.task.assembly_id, member_ids=self.order.members.get(user=self.one).pk)
        self.assertEqual(list(rework_tasks(actor=self.two, order_id=self.order.pk)), [first])
        self.assertEqual(list(rework_tasks(actor=self.head, order_id=self.order.pk)), [first, second])
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=first.pk)
        self.call(authorize_tasks, self.head, task_ids=first.pk, permission='allowed')
        for actor in (self.one, self.two):
            self.call(start_task, actor, task_id=first.pk)
        self.now += timedelta(minutes=15)
        item = first.items.get()
        self.call(record_result, task_id=first.pk, item_id=item.pk, quantity=1)
        first.refresh_from_db()
        self.assertEqual(first.status, 'completed')
        self.assertTrue(has_open_rework(actor=self.one, order_id=self.order.pk, assembly_id=self.task.assembly_id))
        self.assertEqual(initial, time_totals(actor=self.head, order_id=self.order.pk, is_rework=False))
        extra = time_totals(actor=self.head, order_id=self.order.pk, is_rework=True)
        self.assertAlmostEqual(extra['regular'].total_seconds(), 1800, delta=1)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        self.call(correct_result, result_id=item.results.get().pk, quantity=0, reason='Ошибка')
        self.item.refresh_from_db()
        self.assertEqual(self.item.completed_quantity, 2)
        self.assertEqual(self.item.results.get().quantity, 2)

    def test_manual_first_interval(self):
        task = self.create()
        self.call(release_order, self.director)
        fields = dict(assignment_id=task.assignments.get(member__user=self.one).pk, reason='Работа без таймера',
                      start=self.now + timedelta(minutes=5), end=self.now + timedelta(minutes=25))
        with self.assertRaises(OrderServiceError):
            self.call(record_rework_time, self.head, **fields)
        self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
        self.now += timedelta(minutes=30)
        self.call(record_rework_time, self.head, **fields)
        self.assertEqual(self.order.started_at, fields['start'])
        self.assertFalse(WorkInterval.objects.get().approximate)
        self.assertIn(task, self.queue('paused'))
        self.assertEqual(time_totals(actor=self.head, task_id=task.pk)['regular'], timedelta(minutes=20))

    def test_manual_time_and_overlap(self):
        task = self.create()
        self.call(release_order, self.director)
        self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
        self.call(start_task, task_id=task.pk)
        self.now += timedelta(minutes=20)
        self.call(pause_task, task_id=task.pk)
        self.now += timedelta(hours=2)
        fields = dict(assignment_id=task.assignments.get(member__user=self.one).pk, reason='Забыт таймер',
                      start=self.now - timedelta(hours=1), end=self.now, approximate=True)
        with self.assertRaises(PermissionDenied):
            self.call(record_rework_time, self.technical, **fields)
        with self.assertRaises(ValidationError):
            self.call(record_rework_time, self.head, **(fields | dict(start=self.now - timedelta(hours=2, minutes=10))))
        self.call(record_rework_time, self.head, **fields)
        with self.assertRaises(ValidationError):
            self.call(record_rework_time, self.head, **fields)
        manual = WorkInterval.objects.get(manual=True)
        self.assertTrue(manual.approximate)
        log = manual.corrections.get()
        self.assertEqual((log.author, log.reason, log.approximate), (self.head, fields['reason'], True))
        self.assertEqual(time_totals(actor=self.head, task_id=task.pk, begin=fields['start'])['regular'],
                         timedelta(minutes=50))
        self.call(correct_time, self.head, interval_id=manual.pk, reason='Уточнение',
                  start=self.now - timedelta(minutes=15), end=self.now)
        self.assertEqual(manual.corrections.count(), 2)
        self.assertEqual(WorkInterval.objects.count(), 2)

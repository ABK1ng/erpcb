from datetime import time, timedelta
from io import StringIO

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from orders.models import ExtraShift, TimeCorrection, WorkInterval
from orders.services import (
    assign_weekend, change_overtime, correct_time, finish_work, pause_task, resume_task,
    set_calendar_day, start_overtime, start_task, time_totals,
)

from .test_execution import ExecutionFixture


class WorkTimeTests(ExecutionFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.clock.side_effect = lambda: self.now
        self.day = self.now.date()
        self.allow()

    def moment(self, hour, minute=0, days=0):
        return self.now.replace(hour=hour, minute=minute) + timedelta(days=days)

    def minutes(self, kind='regular', **filters):
        return time_totals(actor=self.head, **filters)[kind] / timedelta(minutes=1)

    def run_command(self):
        call_command('pause_expired_work', stdout=StringIO())

    def test_late_and_repeated_command(self):
        with timezone.override('UTC'):
            self.call(start_task, task_id=self.task.pk)
            self.now = self.moment(16, 3)
            self.assertEqual(self.minutes(), 470)
            self.assertFalse(self.queue('active').exists())
            self.assertTrue(self.queue('paused').exists())
            self.run_command()
            self.run_command()
            self.assertEqual(WorkInterval.objects.get().end, self.moment(16))
            self.assertEqual(self.order.events.filter(action='work_paused').count(), 1)
            self.now = self.moment(8, days=1)
            self.assertEqual(self.minutes(), 470)
            self.call(resume_task, task_id=self.task.pk)
            self.now = self.moment(9)
            self.assertEqual(self.minutes(), 520)

    def test_pause_and_breaks(self):
        self.now = self.moment(8, 25)
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(10, 25)
        self.assertTrue(self.queue('active').exists())
        self.call(pause_task, task_id=self.task.pk)
        self.now = self.moment(11)
        self.assertEqual(self.minutes(), 110)
        self.assertTrue(self.queue('paused').exists())
        self.call(resume_task, task_id=self.task.pk)
        self.now = self.moment(12, 15)
        self.call(finish_work, task_id=self.task.pk)
        self.assertEqual(self.minutes(), 170)
        self.assertEqual(self.minutes(begin=self.moment(10), end=self.moment(11, 30)), 50)

    def test_expiry_on_report_and_short_day(self):
        set_calendar_day(actor=self.head, day=self.day, working=True, shift_end=time(13))
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(13)
        with self.assertRaises(PermissionDenied):
            self.report(1)
        self.assertEqual(WorkInterval.objects.get().end, self.now)
        with self.assertRaises(ValidationError):
            set_calendar_day(actor=self.head, day=self.day, working=False)
        self.assertEqual(self.minutes(), 300)

    def test_overtime(self):
        self.call(start_task, task_id=self.task.pk)
        with self.assertRaises(ValidationError):
            start_overtime(actor=self.one, end=time(18))
        self.now = self.moment(16)
        with self.assertRaises(ValidationError):
            start_overtime(actor=self.one, end=time(1))
        shift = start_overtime(actor=self.one, end=time(18))
        self.call(resume_task, task_id=self.task.pk)
        self.now = self.moment(17)
        with self.assertRaises(PermissionDenied):
            change_overtime(actor=self.two, shift_id=shift.pk)
        change_overtime(actor=self.one, shift_id=shift.pk, end=time(19))
        self.now = self.moment(19, 5)
        with self.assertRaises(PermissionDenied):
            change_overtime(actor=self.one, shift_id=shift.pk, end=time(20))
        self.run_command()
        self.assertEqual(WorkInterval.objects.get(kind='overtime').end, self.moment(19))
        self.assertEqual(self.minutes('overtime'), 180)
        self.assertEqual(self.minutes(), 470)

    def test_early_stop(self):
        self.now = self.moment(16)
        shift = start_overtime(actor=self.one, end=time(19))
        self.now = self.moment(17)
        self.assertEqual(self.minutes('overtime'), 0)
        self.call(start_task, task_id=self.group.pk)
        self.now = self.moment(17, 30)
        change_overtime(actor=self.one, shift_id=shift.pk)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())
        self.assertEqual(self.minutes('overtime'), 30)

    def test_weekend(self):
        saturday = self.moment(8, days=5)
        args = dict(day=saturday.date(), start=time(8), end=time(13),
                    user_ids=[self.one.pk, self.two.pk], task_ids=[self.task.pk])
        with self.assertRaises(PermissionDenied):
            self.call(assign_weekend, **args)
        self.call(assign_weekend, self.head, **args)
        with self.assertRaises(ValidationError):
            self.call(assign_weekend, self.head, **args)
        self.assertEqual(ExtraShift.objects.count(), 2)
        self.now = saturday
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=self.group.pk)
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(15)
        self.run_command()
        self.assertEqual(self.minutes('weekend'), 240)
        self.assertEqual(WorkInterval.objects.get().end, self.moment(13))
        with self.assertRaises(PermissionDenied):
            self.call(resume_task, task_id=self.task.pk)
        with self.assertRaises(ValidationError):
            start_overtime(actor=self.one, end=time(20))

    def test_holiday_and_transfer(self):
        with self.assertRaises(PermissionDenied):
            set_calendar_day(actor=self.one, day=self.day, working=False)
        set_calendar_day(actor=self.head, day=self.day, working=False, reason='Праздник')
        with self.assertRaises(PermissionDenied):
            self.call(start_task, task_id=self.task.pk)
        self.call(assign_weekend, self.head, day=self.day, start=time(8), end=time(10),
                  user_ids=self.one.pk, task_ids=self.task.pk, breaks=[(time(9), time(9, 5))])
        self.now = self.moment(8)
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(7, days=5)
        set_calendar_day(actor=self.head, day=self.now.date(), working=True)
        self.call(resume_task, task_id=self.task.pk)
        self.now = self.moment(8)
        self.assertEqual(self.minutes('weekend'), 115)
        self.assertEqual(self.minutes(), 60)

    def test_corrections(self):
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(8)
        self.call(start_task, task_id=self.group.pk)
        self.now = self.moment(9)
        first = WorkInterval.objects.get(end__isnull=False)
        args = dict(interval_id=first.pk, start=self.moment(7, 15), end=self.moment(8),
                    reason='Уточнение', approximate=True)
        for user in (self.one, self.technical):
            with self.assertRaises(PermissionDenied):
                self.call(correct_time, user, **args)
        for changes in [dict(end=self.moment(8, 1)), dict(end=self.moment(7)), dict(reason=' ')]:
            with self.assertRaises(ValidationError):
                self.call(correct_time, self.head, **(args | changes))
        self.assertFalse(TimeCorrection.objects.exists())
        self.call(correct_time, self.head, **args)
        correction = TimeCorrection.objects.get()
        self.assertEqual(correction.previous_start, first.start)
        self.assertEqual(correction.author, self.head)
        self.assertTrue(correction.interval.approximate)
        self.assertEqual(self.minutes(), 95)
        self.assertEqual(self.minutes(assembly_id=self.task.assembly_id, order_id=self.order.pk), 45)
        self.assertEqual(self.minutes(assembly_id=self.task.assembly_id, order_id=self.order.pk,
                                      include_children=True), 95)

    def test_scope(self):
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(8)
        self.assertEqual(self.minutes(area_id=self.area.pk, task_id=self.task.pk), 60)
        with self.assertRaises(PermissionDenied):
            time_totals(actor=self.one, order_id=self.order.pk, user_id=self.two.pk)
        with self.assertRaises(PermissionDenied):
            time_totals(actor=self.one)

    def test_regular_correction_stays_within_order_and_membership(self):
        # Заказ разрешён в 07:00, сотрудник вступил в команду позже.
        member = self.order.members.get(user=self.one)
        member.joined_at = self.moment(8)
        member.save(update_fields=['joined_at'])
        self.now = self.moment(8, 30)
        self.call(start_task, task_id=self.task.pk)
        self.now = self.moment(9)
        self.call(finish_work, task_id=self.task.pk)
        member.left_at = self.moment(9, 15)
        member.save(update_fields=['left_at'])
        self.now = self.moment(10)
        interval = WorkInterval.objects.get()
        args = dict(interval_id=interval.pk, start=self.moment(8, 30), end=self.moment(9), reason='Сверка')
        for changes in (dict(start=self.moment(7, 30)), dict(end=self.moment(9, 30))):
            with self.assertRaises(ValidationError):
                self.call(correct_time, self.head, **(args | changes))
        interval.refresh_from_db()
        self.assertEqual((interval.start, interval.end), (args['start'], args['end']))
        self.assertFalse(TimeCorrection.objects.exists())
        self.call(correct_time, self.head, **(args | {'end': member.left_at}))
        self.assertEqual(self.minutes(), 45)


class JointTimeTests(ExecutionFixture, TestCase):
    def test_joint_labor(self):
        self.clock.side_effect = lambda: self.now
        self.together()
        self.now += timedelta(hours=1)
        self.report(2)
        self.assertEqual(time_totals(actor=self.head)['regular'], timedelta(hours=2))
        self.assertEqual(time_totals(actor=self.one, order_id=self.order.pk)['regular'], timedelta(hours=1))
        self.assertEqual(self.item.results.count(), 1)

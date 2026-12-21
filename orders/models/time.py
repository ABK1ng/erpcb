from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .guards import SnapshotQuerySet
from .base import ImmutableRecord, OrderModel, employee


class CalendarException(OrderModel):
    date = models.DateField('дата', unique=True)
    working = models.BooleanField('рабочий день')
    shift_end = models.TimeField('окончание смены', null=True, blank=True)
    reason = models.CharField('основание', max_length=255, blank=True)


class TimeKind(models.TextChoices):
    REGULAR = 'regular', 'Основное'
    OVERTIME = 'overtime', 'Переработка'
    WEEKEND = 'weekend', 'Выходной'


class ExtraShift(OrderModel):
    user = employee('сотрудник')
    created_by = employee('оформил')
    kind = models.CharField('вид смены', max_length=10, choices=TimeKind.choices[1:])
    start = models.DateTimeField('начало')
    end = models.DateTimeField('плановое окончание')
    breaks = models.JSONField('перерывы в минутах от полуночи', default=list, blank=True)
    assignments = models.ManyToManyField('TaskAssignment', through='ShiftAssignment', related_name='shifts')
    fixed_fields = ('user_id', 'kind')

    class Meta(OrderModel.Meta):
        indexes = [models.Index(fields=['user', 'start'])]
        constraints = [
            models.CheckConstraint(condition=Q(end__gt=F('start')), name='orders_shift_period'),
            models.CheckConstraint(condition=Q(kind__in=['weekend', 'overtime']), name='orders_shift_kind'),
        ]


class ShiftAssignment(OrderModel):
    shift = models.ForeignKey(ExtraShift, on_delete=models.PROTECT)
    assignment = models.ForeignKey('TaskAssignment', on_delete=models.PROTECT)

    class Meta(OrderModel.Meta):
        constraints = [models.UniqueConstraint(fields=['shift', 'assignment'], name='orders_shift_assignment')]

    def check_links(self):
        if self.shift_id and self.assignment_id and self.shift.user_id != self.assignment.member.user_id:
            raise ValidationError('Смена другого сотрудника.')


class WorkInterval(OrderModel):
    # Прямой ключ нужен для уникальности по сотруднику во всех заказах.
    user = employee('сотрудник')
    assignment = models.ForeignKey('TaskAssignment', on_delete=models.PROTECT, related_name='intervals')
    kind = models.CharField('вид времени', max_length=10, choices=TimeKind, default=TimeKind.REGULAR)
    start = models.DateTimeField('начало')
    end = models.DateTimeField('окончание', null=True, blank=True)
    shift = models.ForeignKey(ExtraShift, null=True, blank=True, on_delete=models.PROTECT)
    limit = models.DateTimeField('граница смены', null=True, blank=True)
    breaks = models.JSONField('перерывы в минутах от полуночи', default=list, blank=True)
    manual = models.BooleanField('введено вручную', default=False)
    approximate = models.BooleanField('приблизительно', default=False)
    fixed_fields = ('user_id', 'assignment_id')

    class Meta(OrderModel.Meta):
        indexes = [models.Index(fields=['user', 'start']), models.Index(fields=['end', 'kind'])]
        constraints = [
            models.UniqueConstraint(fields=['user'], condition=Q(end=None), name='orders_one_open_interval'),
            models.CheckConstraint(condition=Q(end__gt=F('start')), name='orders_interval_period'),
            models.CheckConstraint(condition=Q(approximate=False) | Q(manual=True), name='orders_estimate_manual'),
            models.CheckConstraint(condition=Q(manual=False) | Q(end__isnull=False), name='orders_manual_closed'),
        ]

    def check_links(self):
        if self.assignment_id and self.user_id != self.assignment.member.user_id:
            raise ValidationError('Интервал другого исполнителя.')
        if self.user_id and self.start:
            others = WorkInterval.objects.filter(user_id=self.user_id).exclude(pk=self.pk)
            if self.end:
                others = others.filter(start__lt=self.end)
            if others.filter(Q(end=None) | Q(end__gt=self.start)).exists():
                raise ValidationError('Рабочие интервалы сотрудника пересекаются.')


class TimeCorrection(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    previous_manual = models.BooleanField('ручной ввод до изменения', default=False)
    previous_approximate = models.BooleanField('оценка до изменения', default=False)
    approximate = models.BooleanField('приблизительно', default=False)
    interval = models.ForeignKey(WorkInterval, on_delete=models.PROTECT, related_name='corrections')
    author = employee('исправил')
    reason = models.TextField('причина')
    created_at = models.DateTimeField('время исправления', default=timezone.now)
    previous_start = models.DateTimeField('начало до изменения')
    previous_end = models.DateTimeField('окончание до изменения', null=True, blank=True)
    previous_kind = models.CharField('вид до изменения', max_length=10, choices=TimeKind)
    start = models.DateTimeField('новое начало')
    end = models.DateTimeField('новое окончание', null=True, blank=True)
    kind = models.CharField('новый вид', max_length=10, choices=TimeKind)

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(condition=~Q(reason=''), name='orders_time_reason'),
            models.CheckConstraint(condition=Q(previous_end__gt=F('previous_start')), name='orders_time_before'),
            models.CheckConstraint(condition=Q(end__gt=F('start')), name='orders_time_after'),
        ]

    def check_links(self):
        if not self.reason.strip():
            raise ValidationError('Укажите причину корректировки.')

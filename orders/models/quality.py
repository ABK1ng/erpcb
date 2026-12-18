from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import ImmutableRecord, OrderModel, employee
from .guards import SnapshotQuerySet
from .structure import OrderPosition


class ChecklistItem(OrderModel):
    text = models.TextField('пункт проверки')
    display_order = models.PositiveIntegerField('порядок', default=0)
    active = models.BooleanField('активен', default=True)
    required = models.BooleanField('обязательный', default=True)


class Inspection(OrderModel):
    objects = SnapshotQuerySet.as_manager()

    class Status(models.TextChoices):
        PENDING = 'pending', 'На проверке'
        ACCEPTED = 'accepted', 'Принято'
        RETURNED = 'returned', 'На доработку'

    order = models.ForeignKey('ProductionOrder', on_delete=models.PROTECT, related_name='inspections')
    number = models.PositiveIntegerField('номер попытки')
    submitted_by = employee('передал')
    submitted_at = models.DateTimeField('передано', default=timezone.now)
    component_confirmation = models.JSONField('подтверждение комплектации', default=dict, blank=True)
    checklist_snapshot = models.JSONField('снимок листа проверки', null=True, blank=True)
    started_by = employee('начал проверку', optional=True)
    started_at = models.DateTimeField('начало проверки', null=True, blank=True)
    draft_results = models.JSONField('черновик результатов', default=dict, blank=True)
    inspector = employee('проверил', optional=True)
    decided_at = models.DateTimeField('проверено', null=True, blank=True)
    status = models.CharField('решение', max_length=10, choices=Status, default=Status.PENDING, db_index=True)
    fixed_fields = ('order_id', 'number', 'submitted_by_id', 'submitted_at', 'component_confirmation')

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['order', 'number'], name='orders_inspection_attempt'),
            models.UniqueConstraint(fields=['order'], condition=Q(status='pending'), name='orders_one_inspection'),
            models.CheckConstraint(condition=Q(number__gt=0), name='orders_attempt_positive'),
            models.CheckConstraint(
                condition=Q(started_at=None, started_by=None, checklist_snapshot=None)
                | Q(started_at__isnull=False, started_at__gte=F('submitted_at'),
                    started_by__isnull=False, checklist_snapshot__isnull=False),
                name='orders_inspection_start',
            ),
            models.CheckConstraint(
                condition=Q(status='pending', inspector=None, decided_at=None)
                | Q(status__in=['accepted', 'returned'], inspector__isnull=False,
                    decided_at__isnull=False, decided_at__gte=F('submitted_at')),
                name='orders_inspection_decision',
            ),
        ]

    def check_links(self):
        previous = Inspection.objects.filter(pk=self.pk).first() if self.pk else None
        if previous:
            if previous.status != self.Status.PENDING:
                raise ValidationError('Решение ОТК уже зафиксировано.')
            if previous.started_at and (
                self.started_at != previous.started_at or self.started_by_id != previous.started_by_id
                or self.checklist_snapshot != previous.checklist_snapshot
            ):
                raise ValidationError('Снимок листа проверки изменять нельзя.')


class InspectionResult(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()

    class Verdict(models.TextChoices):
        PASSED = 'passed', 'Принято'
        FAILED = 'failed', 'Не принято'
        NA = 'na', 'Не применимо'

    inspection = models.ForeignKey(Inspection, on_delete=models.PROTECT, related_name='results')
    item = models.ForeignKey(ChecklistItem, on_delete=models.PROTECT, null=True, blank=True)
    text = models.TextField('текст при проверке')
    verdict = models.CharField('результат', max_length=10, choices=Verdict)
    remark = models.TextField('замечание', blank=True)

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['inspection', 'item'], name='orders_inspection_item'),
            models.CheckConstraint(condition=~Q(verdict='failed') | ~Q(remark=''), name='orders_failed_remark'),
            models.CheckConstraint(
                condition=Q(item__isnull=False) | Q(verdict='failed'), name='orders_standalone_remark_failed',
            ),
        ]

    def check_links(self):
        if self.verdict == self.Verdict.FAILED and not self.remark.strip():
            raise ValidationError('Укажите замечание.')
        if not self.item_id and self.verdict != self.Verdict.FAILED:
            raise ValidationError('Отдельное замечание требует отрицательного результата.')
        if self.inspection_id and Inspection.objects.filter(pk=self.inspection_id).exclude(
            status=Inspection.Status.PENDING,
        ).exists():
            raise ValidationError('Попытка ОТК уже завершена.')


class InspectionResolution(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()

    remark = models.OneToOneField(InspectionResult, on_delete=models.PROTECT, related_name='resolution')
    inspection = models.ForeignKey(Inspection, on_delete=models.PROTECT, related_name='resolutions')
    confirmed_by = employee('подтвердил устранение')
    confirmed_at = models.DateTimeField('устранение подтверждено', default=timezone.now)
    comment = models.TextField('комментарий', blank=True)

    def check_links(self):
        if self.remark_id and self.inspection_id:
            previous = self.remark.inspection
            if (self.remark.verdict != InspectionResult.Verdict.FAILED or previous.order_id != self.inspection.order_id
                    or previous.number >= self.inspection.number or previous.status != Inspection.Status.RETURNED
                    or self.inspection.status != Inspection.Status.PENDING or not self.inspection.started_at
                    or self.confirmed_at < self.inspection.started_at):
                raise ValidationError('Устранение подтверждается при повторной проверке этого заказа.')


class ReworkDetail(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()

    class Reason(models.TextChoices):
        PRODUCTION = 'production', 'Производственная ошибка'
        DESIGN = 'design', 'Конструкторская ошибка'
        DRAWING = 'drawing', 'Изменение чертежей'
        MATERIAL = 'material', 'Брак материала'
        EXTRA = 'extra', 'Дополнительные работы'
        INSPECTION = 'inspection', 'Замечание ОТК'
        OTHER = 'other', 'Другое'

    task = models.OneToOneField('WorkTask', on_delete=models.PROTECT, related_name='rework')
    original = models.ForeignKey('WorkTask', on_delete=models.PROTECT, related_name='reworks', null=True, blank=True)
    reason = models.CharField('причина', max_length=12, choices=Reason)
    explanation = models.TextField('пояснение причины', blank=True)
    part = models.ForeignKey(OrderPosition, on_delete=models.PROTECT, null=True, blank=True)
    planned_minutes = models.PositiveIntegerField('плановые человеко-минуты', null=True, blank=True)
    description = models.TextField('описание')
    remark = models.ForeignKey(InspectionResult, on_delete=models.PROTECT, related_name='reworks', null=True, blank=True)

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(condition=~Q(reason='inspection') | Q(remark__isnull=False), name='orders_rework_remark'),
        ]

    def check_links(self):
        if not self.task_id:
            return
        if not self.task.is_rework or self.original_id == self.task_id:
            raise ValidationError('Доработка требует отдельного задания.')
        if not self.description.strip() or (self.reason == self.Reason.OTHER and not self.explanation.strip()):
            raise ValidationError('Укажите описание и поясните нестандартную причину.')
        if self.part_id and (self.part.kind != OrderPosition.Kind.PART or self.part.order_id != self.task.order_id
                             or self.part.parent_id != self.task.assembly_id):
            raise ValidationError('Укажите деталь соответствующего узла заказа.')
        if self.original_id and self.original.order_id != self.task.order_id:
            raise ValidationError('Исходное задание другого заказа.')
        if self.remark_id and (not self.remark.remark.strip() or self.remark.inspection.order_id != self.task.order_id):
            raise ValidationError('Укажите замечание ОТК этого заказа.')


class ExternalProcessing(OrderModel):
    class Status(models.TextChoices):
        PLANNED = 'planned', 'Назначено'
        SENT = 'sent', 'Передано'
        RETURNED = 'returned', 'Возвращено'

    operation = models.OneToOneField('OrderOperation', on_delete=models.PROTECT, related_name='external_processing')
    status = models.CharField('состояние', max_length=10, choices=Status, default=Status.PLANNED, db_index=True)
    sent_by = employee('передал', optional=True)
    sent_at = models.DateTimeField('передано', null=True, blank=True)
    returned_by = employee('принял', optional=True)
    returned_at = models.DateTimeField('возвращено', null=True, blank=True)
    fixed_fields = ('operation_id',)

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=Q(status='planned', sent_by=None, sent_at=None, returned_by=None, returned_at=None)
                | Q(status='sent', sent_by__isnull=False, sent_at__isnull=False, returned_by=None, returned_at=None)
                | Q(status='returned', sent_by__isnull=False, sent_at__isnull=False,
                    returned_by__isnull=False, returned_at__isnull=False, returned_at__gte=F('sent_at')),
                name='orders_external_dates',
            ),
        ]

    def check_links(self):
        if self.operation_id and self.operation.area.code not in ('turning', 'milling'):
            raise ValidationError('На сторону передают токарные и фрезерные операции.')

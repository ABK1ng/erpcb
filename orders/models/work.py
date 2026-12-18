from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import ImmutableRecord, OrderModel, employee
from .guards import SnapshotQuerySet
from .structure import OrderPosition


class AreaPosition(OrderModel):
    area = models.ForeignKey('equipment.ProductionArea', on_delete=models.PROTECT, related_name='position_links')
    position = models.ForeignKey('custom_user.Position', on_delete=models.PROTECT, related_name='area_links')

    class Meta(OrderModel.Meta):
        constraints = [models.UniqueConstraint(fields=['area', 'position'], name='orders_area_position')]


class OrderMember(OrderModel):
    order = models.ForeignKey('ProductionOrder', on_delete=models.PROTECT, related_name='members')
    user = employee('сотрудник')
    automatic = models.BooleanField('добавлен автоматически', default=False)
    joined_at = models.DateTimeField('добавлен', default=timezone.now)
    left_at = models.DateTimeField('выведен', null=True, blank=True)
    fixed_fields = ('order_id', 'user_id')

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['order', 'user'], condition=Q(left_at=None), name='orders_active_member'),
            models.CheckConstraint(condition=Q(left_at__gte=F('joined_at')), name='orders_member_period'),
        ]


class PlanStage(OrderModel):
    order = models.ForeignKey('ProductionOrder', on_delete=models.PROTECT, related_name='stages')
    area = models.ForeignKey('equipment.ProductionArea', on_delete=models.PROTECT, null=True, blank=True)
    assembly = models.ForeignKey(OrderPosition, on_delete=models.PROTECT, null=True, blank=True)
    operation = models.ForeignKey('OrderOperation', on_delete=models.PROTECT, null=True, blank=True)
    task = models.OneToOneField('WorkTask', on_delete=models.PROTECT, null=True, blank=True, related_name='plan_stage')
    planned_start = models.DateField('план начала', null=True, blank=True, db_index=True)
    planned_end = models.DateField('план окончания', null=True, blank=True, db_index=True)
    actual_start = models.DateField('факт начала', null=True, blank=True)
    actual_end = models.DateField('факт окончания', null=True, blank=True)
    fixed_fields = ('order_id', 'area_id', 'assembly_id', 'operation_id', 'task_id')

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=Q(area__isnull=False, assembly=None, operation=None, task=None)
                | Q(area=None, assembly__isnull=False, operation=None, task=None)
                | Q(area=None, assembly=None, operation__isnull=False, task=None)
                | Q(area=None, assembly=None, operation=None, task__isnull=False),
                name='orders_stage_one_target',
            ),
            *[models.UniqueConstraint(fields=['order', field], name='orders_stage_' + field)
              for field in ('area', 'assembly', 'operation')],
            models.CheckConstraint(condition=Q(planned_end__gte=F('planned_start')), name='orders_stage_plan'),
            models.CheckConstraint(
                condition=Q(actual_end=None) | Q(actual_start__isnull=False, actual_end__gte=F('actual_start')),
                name='orders_stage_actual',
            ),
        ]

    def check_links(self):
        if self.assembly_id and (self.assembly.order_id != self.order_id or self.assembly.kind != OrderPosition.Kind.ASSEMBLY):
            raise ValidationError('Укажите узел этого заказа.')
        if self.operation_id and self.operation.position.order_id != self.order_id:
            raise ValidationError('Операция другого заказа.')
        if self.task_id and self.task.order_id != self.order_id:
            raise ValidationError('Задание другого заказа.')


class WorkTask(OrderModel):
    class Permission(models.TextChoices):
        BLOCKED = 'blocked', 'Не разрешено'
        ALLOWED = 'allowed', 'Разрешено руководителем'
        WHEN_READY = 'when_ready', 'Предварительно разрешено'

    class Status(models.TextChoices):
        PENDING = 'pending', 'Ожидает'
        STARTED = 'started', 'Начато'
        COMPLETED = 'completed', 'Завершено'

    order = models.ForeignKey('ProductionOrder', on_delete=models.PROTECT, related_name='tasks')
    assembly = models.ForeignKey(OrderPosition, on_delete=models.PROTECT, null=True, blank=True, related_name='tasks')
    area = models.ForeignKey('equipment.ProductionArea', on_delete=models.PROTECT, related_name='work_tasks')
    is_rework = models.BooleanField('дополнительное', default=False)
    shared_queue = models.BooleanField('открыто для общей очереди', default=False)
    permission = models.CharField('разрешение', max_length=12, choices=Permission, default=Permission.BLOCKED)
    status = models.CharField('состояние', max_length=12, choices=Status, default=Status.PENDING, db_index=True)
    fixed_fields = ('order_id', 'assembly_id', 'area_id', 'is_rework')

    class Meta(OrderModel.Meta):
        indexes = [models.Index(fields=['order', 'status']), models.Index(fields=['area', 'permission', 'status'])]
        constraints = [
            models.UniqueConstraint(
                fields=['order', 'area', 'assembly'], condition=Q(is_rework=False, assembly__isnull=False),
                name='orders_main_assembly_task',
            ),
            models.UniqueConstraint(
                fields=['order', 'area'], condition=Q(is_rework=False, assembly=None), name='orders_main_root_task',
            ),
        ]

    def check_links(self):
        if self.assembly_id and (self.assembly.order_id != self.order_id or self.assembly.kind != OrderPosition.Kind.ASSEMBLY):
            raise ValidationError('Укажите узел этого заказа.')


class TaskItem(OrderModel):
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='items')
    operation = models.OneToOneField('OrderOperation', on_delete=models.PROTECT, null=True, blank=True)
    description = models.TextField('дополнительная работа', blank=True)
    planned_quantity = models.PositiveBigIntegerField('план')
    completed_quantity = models.PositiveBigIntegerField('выполнено', default=0)
    fixed_fields = ('task_id', 'operation_id', 'planned_quantity')

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=Q(planned_quantity__gt=0, completed_quantity__lte=F('planned_quantity')),
                name='orders_item_plan',
            ),
        ]

    def check_links(self):
        if not self.task_id:
            return
        if self.task.is_rework:
            if self.operation_id or not self.description.strip():
                raise ValidationError('Опишите доработку отдельно от исходной операции.')
            return
        if not self.operation_id:
            raise ValidationError('Не указана операция.')
        position = self.operation.position
        assembly_id = position.pk if position.kind == OrderPosition.Kind.ASSEMBLY else position.parent_id
        if (self.task.order_id != position.order_id or self.task.assembly_id != assembly_id
                or self.task.area_id != self.operation.area_id or self.planned_quantity != self.operation.planned_quantity):
            raise ValidationError('Операция или план не соответствует заданию.')


class TaskAssignment(OrderModel):
    task = models.ForeignKey(WorkTask, on_delete=models.PROTECT, related_name='assignments')
    member = models.ForeignKey(OrderMember, on_delete=models.PROTECT, related_name='assignments')
    finished_at = models.DateTimeField('завершил работу', null=True, blank=True)
    enabled = models.BooleanField('действующее назначение', default=True)
    fixed_fields = ('task_id', 'member_id')

    class Meta(OrderModel.Meta):
        constraints = [models.UniqueConstraint(fields=['task', 'member'], name='orders_assignment_unique')]

    def check_links(self):
        if self.task_id and self.member_id and (
            self.task.order_id != self.member.order_id or (self._state.adding and self.member.left_at)
        ):
            raise ValidationError('Исполнитель должен входить в команду заказа.')


class DailyAssignment(OrderModel):
    assignment = models.ForeignKey(TaskAssignment, on_delete=models.PROTECT, related_name='days')
    date = models.DateField('рабочий день', db_index=True)

    class Meta(OrderModel.Meta):
        constraints = [models.UniqueConstraint(fields=['assignment', 'date'], name='orders_assignment_day')]


class WorkResult(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    joint_id = models.UUIDField('ключ совместной сдачи', null=True, blank=True)
    item = models.ForeignKey(TaskItem, on_delete=models.PROTECT, related_name='results')
    reported_by = models.ForeignKey(TaskAssignment, on_delete=models.PROTECT, related_name='results')
    quantity = models.PositiveBigIntegerField('сдано')
    reported_at = models.DateTimeField('время сдачи', default=timezone.now)

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name='orders_result_positive'),
            models.UniqueConstraint(fields=['item', 'joint_id'], name='orders_joint_result'),
        ]

    def check_links(self):
        if self.item_id and self.reported_by_id and self.item.task_id != self.reported_by.task_id:
            raise ValidationError('Исполнитель другого задания.')
        if self.item_id and self.quantity is not None and self.quantity > self.item.planned_quantity:
            raise ValidationError('Количество превышает план.')


class ResultCorrection(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    result = models.ForeignKey(WorkResult, on_delete=models.PROTECT, related_name='corrections')
    previous_quantity = models.PositiveBigIntegerField('было')
    quantity = models.PositiveBigIntegerField('стало')
    reason = models.TextField('причина')
    author = employee('исправил')
    created_at = models.DateTimeField('время исправления', default=timezone.now)

    def check_links(self):
        if self.result_id and self.quantity is not None and self.quantity > self.result.item.planned_quantity:
            raise ValidationError('Количество превышает план.')

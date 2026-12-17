from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from equipment.models import EquipmentVersion

from .base import ImmutableRecord, OrderModel, employee
from .guards import OrderQuerySet, SnapshotQuerySet


class ProductionOrder(OrderModel):
    objects = OrderQuerySet.as_manager()
    service_fields = ('status', 'released_by', 'released_by_id', 'released_at', 'started_at',
                      'stored_at', 'shipped_at', 'revision')
    class Purpose(models.TextChoices):
        CUSTOMER = 'customer', 'Под заказчика'
        STOCK = 'stock', 'На склад'

    class Status(models.TextChoices):
        PREPARATION = 'preparation', 'Подготовка'
        RELEASED = 'released', 'Разрешён'
        PRODUCTION = 'production', 'Производство'
        INSPECTION = 'inspection', 'ОТК'
        ACCEPTED = 'accepted', 'Принят ОТК'
        STORED = 'stored', 'Принят на склад'
        SHIPPED = 'shipped', 'Отгружен'

    warehouse_order = models.OneToOneField(
        'warehouse.Order', on_delete=models.PROTECT, related_name='production_order',
    )
    chat = models.OneToOneField(
        'project_chats.Chat', on_delete=models.PROTECT, related_name='production_order', null=True, blank=True,
    )
    version = models.ForeignKey(EquipmentVersion, on_delete=models.PROTECT, related_name='production_orders')
    equipment_name = models.CharField('модель при создании', max_length=150)
    version_number = models.CharField('версия при создании', max_length=32)
    purpose = models.CharField('назначение', max_length=10, choices=Purpose)
    customer = models.CharField('заказчик', max_length=255, blank=True)
    notes = models.TextField('примечание', blank=True)
    status = models.CharField('статус', max_length=16, choices=Status, default=Status.PREPARATION, db_index=True)
    created_by = employee('автор')
    created_at = models.DateTimeField('создан', default=timezone.now, db_index=True)
    released_by = employee('разрешил', optional=True)
    released_at = models.DateTimeField('разрешён', null=True, blank=True)
    started_at = models.DateTimeField('начало производства', null=True, blank=True)
    stored_at = models.DateTimeField('приёмка на склад', null=True, blank=True)
    planned_shipping = models.DateField('план отгрузки', null=True, blank=True, db_index=True)
    planned_start = models.DateField('план начала производства', null=True, blank=True)
    planned_end = models.DateField('план окончания производства', null=True, blank=True)
    shipped_at = models.DateTimeField('отгружен', null=True, blank=True)
    revision = models.PositiveIntegerField('редакция', default=1)
    technical_data = models.JSONField('реквизиты технической версии', default=dict, blank=True)
    fixed_fields = ('warehouse_order_id', 'version_id', 'equipment_name', 'version_number', 'created_by_id', 'created_at',
                    'chat_id')

    class Meta(OrderModel.Meta):
        verbose_name = 'производственный заказ'
        verbose_name_plural = 'производственные заказы'
        permissions = (
            ('order_role_storekeeper', 'Заказы — кладовщик'),
            ('order_role_inspector', 'Заказы — ОТК'),
        )
        constraints = [
            models.CheckConstraint(condition=Q(planned_end__gte=F('planned_start')), name='orders_production_plan'),
            models.CheckConstraint(
                condition=Q(purpose='stock') | Q(purpose='customer', planned_shipping__isnull=False),
                name='orders_shipping_required',
            ),
            models.CheckConstraint(
                condition=Q(released_at__isnull=True, released_by__isnull=True)
                | Q(released_at__gte=F('created_at'), released_at__isnull=False, released_by__isnull=False),
                name='orders_release_pair',
            ),
            *[
                models.CheckConstraint(
                    condition=Q(**{end + '__isnull': True})
                    | Q(**{start + '__isnull': False, end + '__gte': F(start)}),
                    name='orders_after_' + start,
                )
                for start, end in [('released_at', 'started_at'), ('started_at', 'stored_at'), ('stored_at', 'shipped_at')]
            ],
        ]

    def check_links(self):
        if self._state.adding:
            if self.status != self.Status.PREPARATION or self.revision != 1 or any(
                getattr(self, field) is not None for field in self.service_fields
                if field not in ('status', 'revision', 'released_by')
            ):
                raise ValidationError('Новый заказ создаётся только в подготовке.')
        elif type(self).objects.filter(pk=self.pk).exclude(**{
            field: getattr(self, field) for field in (*self.service_fields, 'technical_data')
            if field != 'released_by'
        }).exists():
            raise ValidationError('Изменяйте состояние заказа через сервис orders.')
        if self.warehouse_order_id and self.warehouse_order.is_system:
            raise ValidationError('Нельзя использовать системный заказ.')
        if self._state.adding and self.version_id and self.version.status != EquipmentVersion.Status.APPROVED:
            raise ValidationError('Требуется утверждённая версия.')

    def __str__(self):
        return self.warehouse_order.number


class OrderEvent(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    order = models.ForeignKey(ProductionOrder, on_delete=models.PROTECT, related_name='events')
    author = employee('автор')
    occurred_at = models.DateTimeField('время', default=timezone.now)
    action = models.CharField('событие', max_length=80)
    before = models.JSONField('до', default=dict, blank=True)
    after = models.JSONField('после', default=dict, blank=True)

    class Meta(OrderModel.Meta):
        indexes = [models.Index(fields=['order', 'occurred_at'])]

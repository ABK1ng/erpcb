from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.utils import timezone

from equipment.models import AssemblyUnit, Part, ProductionOperation, PurchasedComponent
from warehouse.models import GoodsKind, GoodsMovement

from .base import ImmutableRecord, OrderModel, employee
from .guards import SnapshotQuerySet


class OrderPosition(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    class Kind(models.TextChoices):
        ASSEMBLY = 'assembly', 'Узел'
        PART = 'part', 'Деталь'
        COMPONENT = 'component', 'Покупное комплектующее'

    order = models.ForeignKey('ProductionOrder', on_delete=models.PROTECT, related_name='positions')
    parent = models.ForeignKey('self', on_delete=models.PROTECT, related_name='children', null=True, blank=True)
    kind = models.CharField('тип', max_length=12, choices=Kind)
    source_id = models.PositiveBigIntegerField('ключ строки версии')
    name = models.CharField('наименование', max_length=255)
    drawing_number = models.CharField('чертёж', max_length=100, blank=True)
    quantity = models.DecimalField('на единицу родителя', max_digits=12, decimal_places=3)
    effective_quantity = models.DecimalField('на заказ', max_digits=21, decimal_places=3)
    unit = models.CharField('единица', max_length=10, blank=True)
    display_order = models.PositiveIntegerField('порядок', default=0)
    technical_data = models.JSONField('материал, заготовка и исходные реквизиты', default=dict, blank=True)

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['order', 'kind', 'source_id'], name='orders_position_source'),
            models.CheckConstraint(condition=Q(quantity__gt=0, effective_quantity__gt=0), name='orders_position_qty'),
        ]

    def check_links(self):
        if self.parent_id and (self.parent.kind != self.Kind.ASSEMBLY or self.parent.order_id != self.order_id):
            raise ValidationError('Родителем может быть только узел этого заказа.')
        source = {self.Kind.ASSEMBLY: AssemblyUnit, self.Kind.PART: Part, self.Kind.COMPONENT: PurchasedComponent}
        if self.kind not in source or not self.order_id:
            return
        parent_key = 'parent_id' if self.kind == self.Kind.ASSEMBLY else 'assembly_unit_id'
        parent_id = self.parent.source_id if self.parent_id else None
        quantity = source[self.kind].objects.filter(
            pk=self.source_id, version_id=self.order.version_id, **{parent_key: parent_id},
        ).values_list('quantity', flat=True).first()
        if quantity is None or quantity != self.quantity:
            raise ValidationError('Строка или количество не соответствует версии или узлу заказа.')
        if self.quantity is not None and self.effective_quantity is not None:
            factor = self.parent.effective_quantity if self.parent_id else 1
            if self.effective_quantity != self.quantity * factor:
                raise ValidationError('Количество на заказ не соответствует вложенности.')


class OrderOperation(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    position = models.ForeignKey(OrderPosition, on_delete=models.PROTECT, related_name='operations')
    source = models.ForeignKey(ProductionOperation, on_delete=models.PROTECT, related_name='+')
    area = models.ForeignKey('equipment.ProductionArea', on_delete=models.PROTECT)
    area_name = models.CharField('участок', max_length=150)
    description = models.TextField('описание работы', blank=True)
    display_order = models.PositiveIntegerField('порядок', null=True, blank=True)
    planned_quantity = models.PositiveBigIntegerField('число исполнений')

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['position', 'source'], name='orders_operation_source'),
            models.CheckConstraint(condition=Q(planned_quantity__gt=0), name='orders_operation_qty'),
        ]

    def check_links(self):
        if not self.position_id or not self.source_id:
            return
        targets = {
            OrderPosition.Kind.ASSEMBLY: self.source.assembly_unit_id,
            OrderPosition.Kind.PART: self.source.part_id,
        }
        if targets.get(self.position.kind) != self.position.source_id or self.source.area_id != self.area_id:
            raise ValidationError('Операция не соответствует позиции или участку.')
        if self.planned_quantity != self.position.effective_quantity:
            raise ValidationError('План не соответствует количеству позиции.')


class Requirement(ImmutableRecord):
    objects = SnapshotQuerySet.as_manager()
    position = models.OneToOneField(OrderPosition, on_delete=models.PROTECT, related_name='requirement')
    metal = models.ForeignKey('warehouse.MetalNomenclature', on_delete=models.PROTECT, null=True, blank=True)
    goods = models.ForeignKey('warehouse.GoodsNomenclature', on_delete=models.PROTECT, null=True, blank=True)
    quantity = models.DecimalField('норма на заказ', max_digits=21, decimal_places=3, null=True, blank=True)
    unit = models.CharField('единица', max_length=16, blank=True)
    blank_length_mm = models.DecimalField('длина заготовки, мм', max_digits=12, decimal_places=3, null=True, blank=True)

    class Meta(OrderModel.Meta):
        constraints = [
            models.CheckConstraint(condition=Q(metal=None) | Q(goods=None), name='orders_one_catalog'),
            models.CheckConstraint(condition=Q(quantity__gte=0, blank_length_mm__gt=0), name='orders_norm_bounds'),
        ]

    def check_links(self):
        if self.position_id:
            if self.position.kind == OrderPosition.Kind.ASSEMBLY:
                raise ValidationError('Укажите деталь или покупное комплектующее.')
            if self.position.kind == OrderPosition.Kind.COMPONENT and self.metal_id:
                raise ValidationError('Комплектующее должно быть из каталога товаров.')


class ComponentAllocation(OrderModel):
    requirement = models.ForeignKey(Requirement, on_delete=models.PROTECT, related_name='allocations')
    movement = models.ForeignKey(GoodsMovement, on_delete=models.PROTECT, related_name='component_allocations')
    quantity = models.DecimalField('выделено в единицах потребности', max_digits=21, decimal_places=3)
    author = employee('распределил')
    allocated_at = models.DateTimeField('дата распределения', default=timezone.now)
    fixed_fields = ('requirement_id', 'movement_id')

    class Meta(OrderModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=['movement', 'requirement'], name='orders_allocation_unique'),
            models.CheckConstraint(condition=Q(quantity__gt=0), name='orders_allocation_qty'),
        ]

    def check_links(self):
        if not self.requirement_id or not self.movement_id:
            return
        position = self.requirement.position
        if (position.kind != OrderPosition.Kind.COMPONENT
                or self.movement.type != GoodsMovement.Type.WRITE_OFF or self.movement.is_reverted
                or self.movement.order_id != position.order.warehouse_order_id
                or self.movement.nomenclature_id != self.requirement.goods_id):
            raise ValidationError('Требуется действующее списание комплектующего по этому заказу.')
        if self.quantity is None:
            return
        unit = self.movement.nomenclature.unit
        if self.requirement.unit != unit:
            raise ValidationError('Единицы потребности и списания не совпадают.')
        if unit == GoodsKind.Unit.PCS and self.quantity != int(self.quantity):
            raise ValidationError('Укажите целое количество штук.')
        available = self.movement.quantity
        if unit == GoodsKind.Unit.M:
            available = Decimal(self.movement.length_mm or 0) / 1000
        others = ComponentAllocation.objects.filter(movement_id=self.movement_id).exclude(pk=self.pk)
        if available is None or sum(others.values_list('quantity', flat=True)) + self.quantity > available:
            raise ValidationError('Распределение превышает количество списания.')

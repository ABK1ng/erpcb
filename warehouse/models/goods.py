from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError

from .core import (
    Warehouse, StorageLocation, GoodsKind, MaterialType, MaterialMark,
    Order, InventorySession,
)


# ============================================================
# GoodsSpec — спецификация (типоразмер + материал)
# ============================================================
class GoodsSpec(models.Model):
    kind = models.ForeignKey(
        GoodsKind, on_delete=models.PROTECT, related_name='specs',
    )
    name = models.CharField(max_length=100)
    type = models.ForeignKey(
        MaterialType, on_delete=models.PROTECT,
        null=True, blank=True, related_name='goods_specs',
    )
    mark = models.ForeignKey(
        MaterialMark, on_delete=models.PROTECT,
        null=True, blank=True, related_name='goods_specs',
    )

    class Meta:
        verbose_name = 'Спецификация'
        verbose_name_plural = 'Спецификации'
        ordering = ['kind__name', 'name']
        constraints = [
            models.UniqueConstraint(
                fields=['kind', 'name', 'type', 'mark'],
                name='unique_goods_spec',
            ),
        ]

    @property
    def full_name(self):
        parts = [self.kind.name, self.name]
        if self.mark:
            parts.append(self.mark.name)
        return ' '.join(parts)

    def __str__(self):
        return self.full_name


# ============================================================
# GoodsNomenclature — номенклатура товара
# ============================================================
class GoodsNomenclature(models.Model):
    kind = models.ForeignKey(
        GoodsKind, on_delete=models.PROTECT, related_name='nomenclatures',
    )
    spec = models.ForeignKey(
        GoodsSpec, on_delete=models.PROTECT,
        null=True, blank=True, related_name='nomenclatures',
    )
    name = models.CharField(max_length=150, blank=True)

    class Meta:
        verbose_name = 'Номенклатура товара'
        verbose_name_plural = 'Номенклатура товара'
        ordering = ['kind__name', 'name']

    def clean(self):
        if not self.spec and not self.name:
            raise ValidationError('Укажите spec или name')

    @property
    def name_display(self):
        if self.spec:
            return self.spec.full_name
        return self.name

    @property
    def unit(self):
        return self.kind.unit

    @property
    def is_returnable(self):
        return self.kind.is_returnable

    def __str__(self):
        return self.name_display


# ============================================================
# GoodsPiece — физическая единица товара
# ============================================================
class GoodsPiece(models.Model):
    nomenclature = models.ForeignKey(
        GoodsNomenclature, on_delete=models.PROTECT, related_name='pieces',
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='goods_pieces',
    )
    storage_location = models.ForeignKey(
        StorageLocation, on_delete=models.PROTECT,
        null=True, blank=True, related_name='goods_pieces',
    )
    quantity = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
    )
    length_mm = models.IntegerField(null=True, blank=True)
    issued_to = models.CharField(max_length=150, null=True, blank=True)
    issued_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='created_goods_pieces', verbose_name='создал',
    )

    class Meta:
        verbose_name = 'Единица товара'
        verbose_name_plural = 'Единицы товара'
        ordering = ['nomenclature', 'id']
        indexes = [
            models.Index(fields=['warehouse', 'nomenclature']),
            models.Index(fields=['warehouse', 'storage_location']),
            models.Index(fields=['issued_to']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(quantity__isnull=False, length_mm__isnull=True)
                    | models.Q(quantity__isnull=True, length_mm__isnull=False)
                ),
                name='goods_piece_quantity_xor_length',
            ),
        ]

    def clean(self):
        if (self.quantity is None) == (self.length_mm is None):
            raise ValidationError('Укажите ровно одно из quantity / length_mm')

        if self.nomenclature.kind.unit == 'm' and self.length_mm is None:
            raise ValidationError('Для товара в метрах обязателен length_mm')
        if self.nomenclature.kind.unit in ('pcs', 'kg') and self.quantity is None:
            raise ValidationError('Для товара в шт/кг обязателен quantity')

        if self.storage_location is not None:
            if self.storage_location.warehouse_id != self.warehouse_id:
                raise ValidationError('Локация принадлежит другому складу')
            if self.storage_location.location_type != 'shelf':
                raise ValidationError(
                    'Кусок можно разместить только на полке (не на стеллаже или секции)'
                )

        if not self.warehouse.has_locations and self.storage_location is not None:
            raise ValidationError('Для этого склада локация не применяется')

        if (self.issued_to is None) != (self.issued_at is None):
            raise ValidationError('issued_to и issued_at задаются вместе')

    @property
    def is_issued(self):
        return self.issued_to is not None

    def __str__(self):
        amount = (
            f'{self.quantity} шт' if self.quantity is not None
            else f'{self.length_mm} мм'
        )
        suffix = f' (у {self.issued_to})' if self.issued_to else ''
        return f'{self.nomenclature.name_display} — {amount} @ {self.warehouse.code}{suffix}'


# ============================================================
# GoodsMovement — движение товара
# ============================================================
class GoodsMovement(models.Model):
    class Type(models.TextChoices):
        RECEIPT = 'receipt', 'Приход'
        WRITE_OFF = 'write_off', 'Списание'
        WASTE = 'waste', 'В отходы'
        ISSUE = 'issue', 'Выдано'
        RETURN = 'return', 'Возврат'
        INVENTORY_SHORTAGE = 'inventory_shortage', 'Инв. недостача'
        INVENTORY_SURPLUS = 'inventory_surplus', 'Инв. излишек'

    type = models.CharField(max_length=25, choices=Type.choices)
    nomenclature = models.ForeignKey(
        GoodsNomenclature, on_delete=models.PROTECT, related_name='movements',
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='goods_movements',
    )
    quantity = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
    )
    length_mm = models.IntegerField(null=True, blank=True)
    issued_to = models.CharField(max_length=150, blank=True)
    order = models.ForeignKey(
        Order, on_delete=models.PROTECT,
        null=True, blank=True, related_name='goods_movements',
    )
    inventory_session = models.ForeignKey(
        InventorySession, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='goods_movements',
    )
    user_ref = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='goods_movements', verbose_name='сотрудник',
    )
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_reverted = models.BooleanField(default=False)
    reverted_by = models.ForeignKey(
        'self', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='reverts',
    )
    reverted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = 'Движение товара'
        verbose_name_plural = 'Движения товара'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['nomenclature', 'warehouse', 'created_at']),
            models.Index(fields=['warehouse', 'type', 'created_at']),
            models.Index(fields=['order']),
            models.Index(fields=['issued_to']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(quantity__isnull=False, length_mm__isnull=True)
                    | models.Q(quantity__isnull=True, length_mm__isnull=False)
                ),
                name='goods_movement_quantity_xor_length',
            ),
            models.CheckConstraint(
                condition=~models.Q(
                    order__isnull=False, inventory_session__isnull=False,
                ),
                name='goods_movement_order_xor_session',
            ),
        ]

    def clean(self):
        if (self.quantity is None) == (self.length_mm is None):
            raise ValidationError('Укажите ровно одно из quantity / length_mm')

        if self.type in (self.Type.ISSUE, self.Type.RETURN):
            if not self.issued_to:
                raise ValidationError(f'Для типа «{self.get_type_display()}» обязателен issued_to')

        if self.type in (self.Type.INVENTORY_SHORTAGE, self.Type.INVENTORY_SURPLUS):
            if self.inventory_session is None:
                raise ValidationError('Для инвентаризации обязательна сессия')
        else:
            if self.inventory_session is not None:
                raise ValidationError('Сессия допустима только для инвентаризации')

        if self.is_reverted and (not self.reverted_by or not self.reverted_at):
            raise ValidationError('Отменённое движение требует reverted_by и reverted_at')

    def __str__(self):
        amount = self.quantity if self.quantity is not None else self.length_mm
        return f'{self.get_type_display()} {self.nomenclature.name_display} ({amount})'


# ============================================================
# GoodsInventoryLine — строка инвентаризации товара
# ============================================================
class GoodsInventoryLine(models.Model):
    session = models.ForeignKey(
        InventorySession, on_delete=models.CASCADE, related_name='goods_lines',
    )
    nomenclature = models.ForeignKey(
        GoodsNomenclature, on_delete=models.PROTECT, related_name='inventory_lines',
    )
    expected_quantity = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
    )
    expected_length_mm = models.IntegerField(null=True, blank=True)
    actual_quantity = models.DecimalField(
        max_digits=12, decimal_places=3, null=True, blank=True,
    )
    actual_length_mm = models.IntegerField(null=True, blank=True)
    comment = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Строка инвентаризации (товар)'
        verbose_name_plural = 'Строки инвентаризации (товар)'
        ordering = ['session', 'nomenclature']

    def __str__(self):
        return f'{self.nomenclature.name_display} ({self.session})'

import uuid

from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError

from .core import (
    Warehouse, StorageLocation, MetalKind, MaterialType, MaterialMark,
    Order, InventorySession,
)


# ============================================================
# MetalNomenclature — номенклатура металла
# ============================================================
class MetalNomenclature(models.Model):
    class ArrivalUnit(models.TextChoices):
        M = 'm', 'м'
        KG = 'kg', 'кг'

    kind = models.ForeignKey(
        MetalKind, on_delete=models.PROTECT, related_name='nomenclatures',
    )
    type = models.ForeignKey(
        MaterialType, on_delete=models.PROTECT, related_name='metal_nomenclatures',
    )
    mark = models.ForeignKey(
        MaterialMark, on_delete=models.PROTECT, related_name='metal_nomenclatures',
    )
    thickness_mm = models.DecimalField(
        max_digits=6, decimal_places=2, null=True, blank=True,
    )
    width_mm = models.DecimalField(
        max_digits=7, decimal_places=2, null=True, blank=True,
    )
    height_mm = models.DecimalField(
        max_digits=7, decimal_places=2, null=True, blank=True,
    )
    diameter_mm = models.DecimalField(
        max_digits=7, decimal_places=2, null=True, blank=True,
    )
    arrival_unit = models.CharField(
        max_length=10, choices=ArrivalUnit.choices, default=ArrivalUnit.M,
    )
    weight_per_m_kg = models.DecimalField(
        max_digits=10, decimal_places=4,
        null=True, blank=True,
        help_text='Кэш: вес 1 м (кг). Для кг-номенклатуры',
    )

    class Meta:
        verbose_name = 'Номенклатура металла'
        verbose_name_plural = 'Номенклатура металла'
        ordering = [
            'kind__name', 'mark__name',
            'diameter_mm', 'width_mm', 'thickness_mm',
        ]
        constraints = [
            models.UniqueConstraint(
                fields=[
                    'kind', 'type', 'mark',
                    'thickness_mm', 'width_mm', 'height_mm', 'diameter_mm',
                ],
                name='unique_metal_nomenclature',
            ),
        ]
        indexes = [
            models.Index(fields=['kind', 'type', 'mark']),
            models.Index(fields=['diameter_mm']),
            models.Index(fields=['width_mm', 'height_mm']),
        ]

    def clean(self):
        fields = set(self.kind.geometry_fields or [])
        all_geometry = {'thickness_mm', 'width_mm', 'height_mm', 'diameter_mm'}

        # Обязательные — заполнены
        for f in fields:
            if f not in all_geometry:
                continue
            if getattr(self, f) is None:
                raise ValidationError(f'Для вида «{self.kind.name}» поле {f} обязательно')
        # Лишние — пусты
        for f in all_geometry - fields:
            if getattr(self, f) is not None:
                raise ValidationError(f'Для вида «{self.kind.name}» поле {f} должно быть пустым')

        # Квадрат: width == height
        if self.kind.name == 'Квадрат':
            if self.width_mm != self.height_mm:
                raise ValidationError('У квадрата ширина и высота должны быть равны')

        # Кг-номенклатура: у марки должна быть плотность
        if self.arrival_unit == self.ArrivalUnit.KG:
            if not self.mark.density_g_cm3:
                raise ValidationError(
                    'Для кг-номенклатуры у марки должна быть указана плотность'
                )

    @property
    def size_display(self):
        dimensions = {
            'diameter_mm': self.diameter_mm, 'width_mm': self.width_mm,
            'height_mm': self.height_mm, 'thickness_mm': self.thickness_mm,
        }
        sizes = []
        for field in self.kind.geometry_fields or dimensions:
            if (value := dimensions.get(field)) is not None:
                number = format(value, 'f')
                sizes.append(number.rstrip('0').rstrip('.').replace('.', ',') if '.' in number else number)
        return 'x'.join(sizes)

    @property
    def name_display(self):
        mark_name = self.mark.name
        kind = self.kind.name
        if kind == 'Лист':
            return f'Лист {self.size_display} мм {mark_name}'
        if kind == 'Труба':
            return f'Труба Ø{self.size_display} {mark_name}'
        if kind == 'Круг':
            return f'Круг Ø{self.size_display} {mark_name}'
        if self.size_display:
            return f'{kind} {self.size_display} {mark_name}'
        return f'{kind} {mark_name}'

    def __str__(self):
        return self.name_display


# ============================================================
# MetalPiece — физический кусок металла
# ============================================================
class MetalPiece(models.Model):
    nomenclature = models.ForeignKey(
        MetalNomenclature, on_delete=models.PROTECT, related_name='pieces',
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='metal_pieces',
    )
    storage_location = models.ForeignKey(
        StorageLocation, on_delete=models.PROTECT,
        null=True, blank=True, related_name='metal_pieces',
    )
    length_mm = models.IntegerField(null=True, blank=True)
    width_mm = models.IntegerField(null=True, blank=True)
    height_mm = models.IntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
        related_name='created_metal_pieces', verbose_name='создал',
    )

    class Meta:
        verbose_name = 'Кусок металла'
        verbose_name_plural = 'Куски металла'
        ordering = ['nomenclature', 'length_mm']
        indexes = [
            models.Index(fields=['warehouse', 'nomenclature']),
            models.Index(fields=['warehouse', 'storage_location']),
            models.Index(fields=['nomenclature', 'length_mm']),
        ]

    def clean(self):
        is_sheet = self.nomenclature.kind.name == 'Лист'
        if is_sheet:
            if self.width_mm is None or self.height_mm is None:
                raise ValidationError('У листа обязательны width_mm и height_mm')
            if self.length_mm is not None:
                raise ValidationError('У листа length_mm должен быть пустым')
        else:
            if self.length_mm is None:
                raise ValidationError('У погонажа обязателен length_mm')
            if self.width_mm is not None or self.height_mm is not None:
                raise ValidationError('У погонажа width/height должны быть пустыми')

        if self.nomenclature.arrival_unit == 'kg' and self.weight_kg is None:
            raise ValidationError('Для кг-номенклатуры обязателен weight_kg')

        if self.storage_location is not None:
            if self.storage_location.warehouse_id != self.warehouse_id:
                raise ValidationError('Локация принадлежит другому складу')
            if self.storage_location.location_type != 'shelf':
                raise ValidationError(
                    'Кусок можно разместить только на полке (не на стеллаже или секции)'
                )

        if not self.warehouse.has_locations and self.storage_location is not None:
            raise ValidationError('Для этого склада локация не применяется')

    @property
    def is_below_threshold(self):
        kind = self.nomenclature.kind
        if kind.name == 'Лист':
            if kind.min_keep_side_mm is None:
                return False
            return (
                (self.width_mm or 0) < kind.min_keep_side_mm
                or (self.height_mm or 0) < kind.min_keep_side_mm
            )
        if kind.min_keep_length_mm is None:
            return False
        return (self.length_mm or 0) < kind.min_keep_length_mm

    def __str__(self):
        dim = (
            f'{self.width_mm}×{self.height_mm}'
            if self.width_mm and self.height_mm
            else f'{self.length_mm} мм'
        )
        return f'{self.nomenclature.name_display} — {dim} @ {self.warehouse.code}'


# ============================================================
# MetalMovement — движение металла
# ============================================================
class MetalMovement(models.Model):
    class Type(models.TextChoices):
        RECEIPT = 'receipt', 'Приход'
        WRITE_OFF = 'write_off', 'Списание'
        WASTE = 'waste', 'В отходы'
        INVENTORY_SHORTAGE = 'inventory_shortage', 'Инв. недостача'
        INVENTORY_SURPLUS = 'inventory_surplus', 'Инв. излишек'

    type = models.CharField(max_length=25, choices=Type.choices)
    nomenclature = models.ForeignKey(
        MetalNomenclature, on_delete=models.PROTECT, related_name='movements',
    )
    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='metal_movements',
    )
    length_mm = models.IntegerField()
    width_mm = models.IntegerField(null=True, blank=True)
    height_mm = models.IntegerField(null=True, blank=True)
    weight_kg = models.DecimalField(
        max_digits=10, decimal_places=3, null=True, blank=True,
    )
    order = models.ForeignKey(
        Order, on_delete=models.PROTECT,
        null=True, blank=True, related_name='metal_movements',
    )
    inventory_session = models.ForeignKey(
        InventorySession, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='metal_movements',
    )
    user_ref = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
        related_name='metal_movements', verbose_name='сотрудник',
    )
    batch_id = models.UUIDField(
        null=True,
        blank=True,
        db_index=True,
        help_text='Идентификатор партии (одна отправка формы приёмки). '
                  'Движения, созданные одной формой, имеют одинаковый batch_id.',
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
        verbose_name = 'Движение металла'
        verbose_name_plural = 'Движения металла'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['nomenclature', 'warehouse', 'created_at']),
            models.Index(fields=['warehouse', 'type', 'created_at']),
            models.Index(fields=['order']),
            models.Index(fields=['type', 'created_at']),
        ]
        constraints = [
            models.CheckConstraint(
                condition=~models.Q(
                    order__isnull=False, inventory_session__isnull=False,
                ),
                name='metal_movement_order_xor_session',
            ),
        ]

    def clean(self):
        # Лист vs погонаж
        if self.nomenclature.kind.name == 'Лист':
            if self.length_mm != 1:
                raise ValidationError('Для листа length_mm = 1 (маркер «штука»)')
            if not self.width_mm or not self.height_mm:
                raise ValidationError('Для листа width_mm и height_mm обязательны')
        else:
            if self.width_mm is not None or self.height_mm is not None:
                raise ValidationError('Для погонажа width/height должны быть пустыми')
            if self.length_mm <= 0:
                raise ValidationError('length_mm должен быть > 0')

        # Кг — обязателен вес
        if self.nomenclature.arrival_unit == 'kg' and not self.weight_kg:
            raise ValidationError('Для кг-номенклатуры обязателен weight_kg')

        # Инвентаризация — обязательна сессия
        if self.type in (self.Type.INVENTORY_SHORTAGE, self.Type.INVENTORY_SURPLUS):
            if self.inventory_session is None:
                raise ValidationError('Для инвентаризации обязательна сессия')
        else:
            if self.inventory_session is not None:
                raise ValidationError('Сессия допустима только для инвентаризации')

        if self.is_reverted and (not self.reverted_by or not self.reverted_at):
            raise ValidationError('Отменённое движение требует reverted_by и reverted_at')

    def __str__(self):
        return f'{self.get_type_display()} {self.nomenclature.name_display} — {self.length_mm} мм'


# ============================================================
# MetalInventoryLine — строка инвентаризации металла
# ============================================================
class MetalInventoryLine(models.Model):
    session = models.ForeignKey(
        InventorySession, on_delete=models.CASCADE, related_name='metal_lines',
    )
    piece = models.ForeignKey(
        MetalPiece, on_delete=models.PROTECT, related_name='inventory_lines', null=True, blank=True,
    )
    piece_description = models.CharField(max_length=250, blank=True, editable=False)
    expected_length_mm = models.IntegerField(null=True, blank=True)
    expected_width_mm = models.IntegerField(null=True, blank=True)
    expected_height_mm = models.IntegerField(null=True, blank=True)
    actual_length_mm = models.IntegerField(null=True, blank=True)
    actual_width_mm = models.IntegerField(null=True, blank=True)
    actual_height_mm = models.IntegerField(null=True, blank=True)
    comment = models.TextField(blank=True)

    class Meta:
        verbose_name = 'Движение металла'
        verbose_name_plural = 'Движения металла'
        ordering = ['session', 'piece']

    def __str__(self):
        name = self.piece_description or (self.piece.nomenclature.name_display if self.piece else 'Кусок металла')
        return f'{name} ({self.session})'

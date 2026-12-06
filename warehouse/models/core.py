from django.db import models


# ============================================================
# Warehouse — склад / зона
# ============================================================
class Warehouse(models.Model):
    class Kind(models.TextChoices):
        METAL = 'metal', 'Металл'
        GOODS = 'goods', 'Товар'
        MIXED = 'mixed', 'Смешанный'

    name = models.CharField(max_length=100)
    code = models.SlugField(max_length=30, unique=True)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    has_locations = models.BooleanField(
        default=False,
        help_text='Есть ли адреса (стеллаж → секция → полка)',
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Склад'
        verbose_name_plural = 'Склады'
        ordering = ['name']

    def __str__(self):
        return self.name


# ============================================================
# StorageLocation — локация (стеллаж → секция → полка)
# ============================================================
class StorageLocation(models.Model):
    class Type(models.TextChoices):
        RACK = 'rack', 'Стеллаж'
        SECTION = 'section', 'Секция'
        SHELF = 'shelf', 'Полка'

    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='locations',
    )
    parent = models.ForeignKey(
        'self', on_delete=models.PROTECT,
        null=True, blank=True, related_name='children',
    )
    location_type = models.CharField(max_length=10, choices=Type.choices)
    code = models.CharField(max_length=20)
    name = models.CharField(max_length=100, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        verbose_name = 'Локация'
        verbose_name_plural = 'Локации'
        ordering = ['warehouse', 'parent_id', 'code']
        constraints = [
            models.UniqueConstraint(
                fields=['warehouse', 'parent', 'code'],
                name='unique_location_code_in_parent',
            ),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError

        # Родитель должен быть на том же складе
        if self.parent is not None and self.parent.warehouse_id != self.warehouse_id:
            raise ValidationError('Родительская локация должна быть на том же складе')

        if self.location_type == self.Type.RACK and self.parent is not None:
            raise ValidationError('Стеллаж не может иметь родителя')
        if self.location_type == self.Type.SECTION:
            if self.parent is None or self.parent.location_type != self.Type.RACK:
                raise ValidationError('Секция должна быть внутри стеллажа')
        if self.location_type == self.Type.SHELF:
            if self.parent is None or self.parent.location_type != self.Type.SECTION:
                raise ValidationError('Полка должна быть внутри секции')

    @property
    def full_code(self):
        prefixes = {
            self.Type.RACK: 'ст',
            self.Type.SECTION: 'с',
            self.Type.SHELF: 'п',
        }
        parts = []
        node = self
        while node is not None:
            parts.append(f'{prefixes[node.location_type]}{node.code}')
            node = node.parent
        return ''.join(reversed(parts))

    @property
    def full_path(self) -> str:
        """Читаемый путь: «Лазер — Стеллаж 1 — Секция 2 — Полка 3»."""
        chain = []
        node = self
        while node is not None:
            chain.append(node.name or f'{node.get_location_type_display()} {node.code}')
            node = node.parent
        parts = [self.warehouse.name] + list(reversed(chain))
        return ' — '.join(parts)

    @property
    def short_path(self) -> str:
        """Компактно: «Лазер / ст1с2п3»."""
        return f'{self.warehouse.name} / {self.full_code}'

    def __str__(self):
        return self.name or self.full_code


# ============================================================
# MetalKind — вид металла
# ============================================================
class MetalKind(models.Model):
    name = models.CharField(max_length=50, unique=True)
    min_keep_length_mm = models.IntegerField(
        null=True, blank=True,
        help_text='Порог отходов по длине (мм). null — не применяется',
    )
    min_keep_side_mm = models.IntegerField(
        null=True, blank=True,
        help_text='Порог отходов по стороне листа (мм)',
    )
    geometry_fields = models.JSONField(
        default=list,
        help_text='Список полей геометрии, обязательных для вида',
    )

    class Meta:
        verbose_name = 'Вид металла'
        verbose_name_plural = 'Виды металла'
        ordering = ['name']

    def __str__(self):
        return self.name


# ============================================================
# GoodsKind — вид товара
# ============================================================
class GoodsKind(models.Model):
    class Unit(models.TextChoices):
        PCS = 'pcs', 'шт'
        M = 'm', 'м'
        KG = 'kg', 'кг'

    name = models.CharField(max_length=50, unique=True)
    unit = models.CharField(max_length=10, choices=Unit.choices)
    is_returnable = models.BooleanField(
        default=False,
        help_text='Возвратный (инструмент) — да; расходник — нет',
    )

    class Meta:
        verbose_name = 'Вид товара'
        verbose_name_plural = 'Виды товара'
        ordering = ['name']

    def __str__(self):
        return self.name


# ============================================================
# MaterialType — тип материала
# ============================================================
class MaterialType(models.Model):
    name = models.CharField(max_length=50, unique=True)

    class Meta:
        verbose_name = 'Тип материала'
        verbose_name_plural = 'Типы материала'
        ordering = ['name']

    def __str__(self):
        return self.name


# ============================================================
# MaterialMark — маркировка + плотность
# ============================================================
class MaterialMark(models.Model):
    name = models.CharField(max_length=50, unique=True)
    material_type = models.ForeignKey(
        MaterialType, on_delete=models.PROTECT, related_name='marks',
    )
    density_g_cm3 = models.DecimalField(
        max_digits=5, decimal_places=3,
        null=True, blank=True,
        help_text='Плотность, г/см³. null — калькулятор не применяется',
    )

    class Meta:
        verbose_name = 'Марка'
        verbose_name_plural = 'Марки'
        ordering = ['name']

    def __str__(self):
        return f'{self.name} ({self.material_type.name})'


# ============================================================
# Order — временная заглушка под будущее приложение orders
# ============================================================
class Order(models.Model):
    number = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=150)
    is_system = models.BooleanField(
        default=False,
        help_text='Системная запись (например, «Нужды производства»)',
    )

    class Meta:
        verbose_name = 'Заказ'
        verbose_name_plural = 'Заказы'
        ordering = ['-id']

    def __str__(self):
        return self.name


# ============================================================
# InventorySession — сессия инвентаризации склада
# ============================================================
class InventorySession(models.Model):
    class Status(models.TextChoices):
        OPEN = 'open', 'Открыта'
        CLOSED = 'closed', 'Закрыта'
        CANCELLED = 'cancelled', 'Отменена'

    warehouse = models.ForeignKey(
        Warehouse, on_delete=models.PROTECT, related_name='inventory_sessions',
    )
    date = models.DateTimeField(auto_now_add=True)
    responsible = models.CharField(max_length=150)
    status = models.CharField(
        max_length=10, choices=Status.choices, default=Status.OPEN,
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0, editable=False)

    class Meta:
        verbose_name = 'Инвентаризация'
        verbose_name_plural = 'Инвентаризации'
        ordering = ['-date']

    def __str__(self):
        return f'Инв. {self.warehouse.name} от {self.date:%d.%m.%Y}'

from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models, router
from django.db.models.functions import Cast, Floor

from warehouse.models import GoodsKind


class ItemQuantityField(models.PositiveIntegerField):
    """Отвергает дробное количество при валидации и при записи через ORM."""

    def to_python(self, value):
        try:
            integer = super().to_python(value)
        except OverflowError as exc:
            raise ValidationError('Количество должно быть целым числом.') from exc
        if value is not None and not isinstance(value, str) and value != integer:
            raise ValidationError('Количество должно быть целым числом.')
        return integer

    def get_prep_value(self, value):
        return super().get_prep_value(self.to_python(value))


def validate_assembly_version(item):
    try:
        assembly = item.assembly_unit
    except ObjectDoesNotExist:
        return  # Существование внешнего ключа проверяет full_clean().
    if assembly is not None and assembly.version_id != item.version_id:
        raise ValidationError({'assembly_unit': 'Сборочный узел относится к другой версии.'})


class AssemblyUnit(models.Model):
    version = models.ForeignKey(
        'EquipmentVersion', verbose_name='версия', on_delete=models.CASCADE, related_name='assembly_units',
    )
    parent = models.ForeignKey(
        'self', verbose_name='родительский узел', on_delete=models.CASCADE,
        null=True, blank=True, related_name='children',
    )
    name = models.CharField('наименование', max_length=150)
    drawing_number = models.CharField('обозначение чертежа', max_length=100, blank=True)
    quantity = ItemQuantityField('количество', default=1)
    description = models.TextField('описание', blank=True)
    notes = models.TextField('примечания', blank=True)
    excel_source = models.JSONField('исходная строка Excel', default=dict, blank=True)
    display_order = models.PositiveIntegerField('порядок отображения', default=0)
    created_at = models.DateTimeField('создан', auto_now_add=True)
    updated_at = models.DateTimeField('изменён', auto_now=True)

    class Meta:
        ordering = ('display_order', 'pk')
        verbose_name = 'Сборочный узел'
        verbose_name_plural = 'Сборочные узлы'
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0, quantity=Cast('quantity', models.IntegerField())),
                name='equipment_assembly_positive_count',
            ),
            models.CheckConstraint(condition=~models.Q(parent=models.F('pk')), name='equipment_assembly_not_self'),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        using = router.db_for_write(type(self), instance=self)
        nodes = type(self)._base_manager.using(using)
        if self.pk is not None and nodes.filter(pk=self.pk).exclude(version_id=self.version_id).exists():
            raise ValidationError({'version': 'Версию существующего сборочного узла изменить нельзя.'})

        seen = {self.pk}
        parent_id = self.parent_id
        while parent_id is not None:
            if parent_id in seen:
                raise ValidationError({'parent': 'Иерархия сборочных узлов не может содержать цикл.'})
            seen.add(parent_id)
            parent = nodes.filter(pk=parent_id).values_list('version_id', 'parent_id').first()
            if parent is None:
                return  # Существование внешнего ключа проверяет full_clean().
            version_id, parent_id = parent
            if version_id != self.version_id:
                raise ValidationError({'parent': 'Родительский узел относится к другой версии.'})


class Part(models.Model):
    version = models.ForeignKey(
        'EquipmentVersion', verbose_name='версия', on_delete=models.CASCADE, related_name='parts',
    )
    assembly_unit = models.ForeignKey(
        AssemblyUnit, verbose_name='сборочный узел', on_delete=models.CASCADE,
        null=True, blank=True, related_name='parts',
    )
    name = models.CharField('наименование', max_length=150)
    drawing_number = models.CharField('обозначение чертежа', max_length=100, blank=True)
    quantity = ItemQuantityField('количество', default=1)
    metal_nomenclature = models.ForeignKey(
        'warehouse.MetalNomenclature', verbose_name='номенклатура металла', on_delete=models.PROTECT,
        null=True, blank=True, related_name='equipment_parts',
    )
    goods_nomenclature = models.ForeignKey(
        'warehouse.GoodsNomenclature', verbose_name='номенклатура товара', on_delete=models.PROTECT,
        null=True, blank=True, related_name='equipment_parts',
    )
    material_consumption = models.DecimalField(
        'норма расхода на деталь', max_digits=12, decimal_places=3, null=True, blank=True,
    )
    consumption_unit = models.CharField(
        'единица нормы расхода', max_length=10, choices=GoodsKind.Unit.choices, blank=True,
    )
    material_snapshot = models.JSONField('исходный материал при утверждении', default=dict, blank=True)
    description = models.TextField('описание', blank=True)
    notes = models.TextField('примечания', blank=True)
    excel_source = models.JSONField('исходная строка Excel', default=dict, blank=True)
    display_order = models.PositiveIntegerField('порядок отображения', default=0)
    created_at = models.DateTimeField('создана', auto_now_add=True)
    updated_at = models.DateTimeField('изменена', auto_now=True)

    class Meta:
        ordering = ('display_order', 'pk')
        verbose_name = 'Изготавливаемая деталь'
        verbose_name_plural = 'Изготавливаемые детали'
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0, quantity=Cast('quantity', models.IntegerField())),
                name='equipment_part_positive_count',
            ),
            models.CheckConstraint(
                condition=models.Q(metal_nomenclature__isnull=True) | models.Q(goods_nomenclature__isnull=True),
                name='equipment_part_at_most_one_material',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(material_consumption__isnull=True, consumption_unit='')
                    | models.Q(
                        material_consumption__isnull=False, material_consumption__gt=0,
                        consumption_unit__in=GoodsKind.Unit.values,
                    )
                ),
                name='equipment_part_valid_consumption',
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(metal_nomenclature__isnull=True)
                    | models.Q(consumption_unit__in=('', GoodsKind.Unit.M, GoodsKind.Unit.KG))
                ),
                name='equipment_part_metal_consumption_unit',
            ),
        ]

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        validate_assembly_version(self)


class PurchasedComponent(models.Model):
    version = models.ForeignKey(
        'EquipmentVersion', verbose_name='версия', on_delete=models.CASCADE, related_name='purchased_components',
    )
    assembly_unit = models.ForeignKey(
        AssemblyUnit, verbose_name='сборочный узел', on_delete=models.CASCADE,
        null=True, blank=True, related_name='purchased_components',
    )
    goods_nomenclature = models.ForeignKey(
        'warehouse.GoodsNomenclature', verbose_name='номенклатура товара', on_delete=models.PROTECT,
        null=True, blank=True, related_name='equipment_purchased_components',
    )
    quantity = models.DecimalField('количество', max_digits=12, decimal_places=3)
    unit = models.CharField('единица количества', max_length=10, choices=GoodsKind.Unit.choices, blank=True)
    nomenclature_snapshot = models.JSONField('номенклатура при утверждении', default=dict, blank=True)
    notes = models.TextField('примечание', blank=True)
    excel_source = models.JSONField('исходная строка Excel', default=dict, blank=True)
    display_order = models.PositiveIntegerField('порядок отображения', default=0)

    class Meta:
        ordering = ('display_order', 'pk')
        verbose_name = 'Покупное комплектующее'
        verbose_name_plural = 'Покупные комплектующие'
        default_permissions = ()
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name='equipment_purchase_positive_quantity'),
            models.CheckConstraint(
                condition=(
                    models.Q(unit__in=(GoodsKind.Unit.M, GoodsKind.Unit.KG))
                    | models.Q(unit=GoodsKind.Unit.PCS, quantity=Floor('quantity'))
                    | models.Q(goods_nomenclature__isnull=True, unit='')
                ),
                name='equipment_purchase_valid_unit_count',
            ),
            models.CheckConstraint(
                condition=models.Q(goods_nomenclature__isnull=False) | models.Q(excel_source__has_key='name'),
                name='equipment_purchase_has_source',
            ),
        ]

    @property
    def source_label(self):
        source = self.excel_source
        if not isinstance(source, dict):
            return ''
        return str(source.get('name') or '').strip() or str(source.get('drawing') or '').strip()

    def __str__(self):
        snapshot_name = self.nomenclature_snapshot.get('name')
        if snapshot_name:
            return snapshot_name
        if self.goods_nomenclature_id is not None:
            return str(self.goods_nomenclature)
        return self.source_label or 'Неподвязанное комплектующее'

    def clean(self):
        super().clean()
        errors = {}
        try:
            validate_assembly_version(self)
        except ValidationError as exc:
            errors.update(exc.message_dict)
        try:
            nomenclature = self.goods_nomenclature
        except ObjectDoesNotExist:
            nomenclature = None  # Существование внешнего ключа проверяет full_clean().
        if nomenclature is not None and self.unit != nomenclature.unit:
            errors['unit'] = 'Единица комплектующего должна совпадать со складской единицей товара.'
        if self.goods_nomenclature_id is None and (not self.source_label or 'name' not in self.excel_source):
            errors['excel_source'] = 'Укажите исходное наименование или артикул неподвязанного комплектующего.'
        if errors:
            raise ValidationError(errors)

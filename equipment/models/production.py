from django.core.exceptions import ValidationError
from django.db import models, router


class ProductionArea(models.Model):
    code = models.SlugField('код', max_length=50, unique=True)
    name = models.CharField('наименование', max_length=150)
    description = models.TextField('описание', blank=True)
    display_order = models.PositiveIntegerField('порядок отображения', default=0)
    is_active = models.BooleanField('активен', default=True)

    class Meta:
        ordering = ('display_order', 'name', 'pk')
        verbose_name = 'Производственный участок'
        verbose_name_plural = 'Производственные участки'
        default_permissions = ()

    def __str__(self):
        return self.name

    def clean(self):
        super().clean()
        using = router.db_for_write(type(self), instance=self)
        if self.pk is not None and type(self)._base_manager.using(using).filter(pk=self.pk).exclude(code=self.code).exists():
            raise ValidationError({'code': 'Код существующего участка изменить нельзя.'})


class ProductionOperation(models.Model):
    part = models.ForeignKey(
        'Part', verbose_name='деталь', on_delete=models.CASCADE, null=True, blank=True,
        related_name='operations',
    )
    assembly_unit = models.ForeignKey(
        'AssemblyUnit', verbose_name='сборочный узел', on_delete=models.CASCADE,
        null=True, blank=True, related_name='operations',
    )
    area = models.ForeignKey(
        ProductionArea, verbose_name='производственный участок', on_delete=models.PROTECT,
        related_name='operations',
    )
    work_description = models.TextField('описание работы', blank=True)
    display_order = models.PositiveIntegerField('порядок отображения', null=True, blank=True)
    area_name_snapshot = models.CharField('участок при утверждении', max_length=150, blank=True)

    class Meta:
        ordering = (models.F('display_order').asc(nulls_last=True), 'pk')
        verbose_name = 'Производственная операция'
        verbose_name_plural = 'Производственные операции'
        default_permissions = ()
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(part__isnull=False, assembly_unit__isnull=True)
                    | models.Q(part__isnull=True, assembly_unit__isnull=False)
                ),
                name='equipment_operation_one_target',
            ),
        ]

    def __str__(self):
        return self.work_description or self.area_name_snapshot or str(self.area)

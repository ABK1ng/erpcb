from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models


class EquipmentChangeLog(models.Model):
    equipment = models.ForeignKey(
        'Equipment', verbose_name='оборудование', on_delete=models.PROTECT, related_name='change_log',
    )
    version = models.ForeignKey(
        'EquipmentVersion', verbose_name='версия', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='change_log',
    )
    version_number = models.CharField('номер версии на момент действия', max_length=32, blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='сотрудник', on_delete=models.SET_NULL,
        null=True, blank=True, related_name='equipment_changes',
    )
    actor_full_name = models.CharField('ФИО сотрудника', max_length=452)
    actor_position = models.TextField('должность сотрудника', blank=True)
    action = models.CharField('действие', max_length=50)
    object_type = models.CharField('тип объекта', max_length=50)
    object_id = models.PositiveBigIntegerField('идентификатор объекта')
    object_name = models.CharField('наименование объекта', max_length=255)
    old_values = models.JSONField('старые значения', default=dict, blank=True)
    new_values = models.JSONField('новые значения', default=dict, blank=True)
    comment = models.TextField('комментарий', blank=True)
    created_at = models.DateTimeField('время действия', auto_now_add=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = 'Запись журнала оборудования'
        verbose_name_plural = 'Журнал изменений оборудования'
        default_permissions = ()

    def __str__(self):
        return f'{self.action}: {self.object_name}'

    def clean(self):
        super().clean()
        try:
            version = self.version
        except ObjectDoesNotExist:
            return  # Существование внешнего ключа проверяет full_clean().
        if version is not None and version.equipment_id != self.equipment_id:
            raise ValidationError({'version': 'Версия относится к другому оборудованию.'})

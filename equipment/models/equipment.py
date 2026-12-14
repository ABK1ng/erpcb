from django.conf import settings
from django.core.validators import MinValueValidator, RegexValidator
from django.db import models
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from core.icons import Icon, icon_constraint, icon_field, resolve_icon

from ..permissions import EQUIPMENT_PERMISSIONS


class EquipmentCategory(models.Model):
    name = models.CharField('наименование', max_length=150, unique=True)
    description = models.TextField('описание', blank=True)
    icon = icon_field()
    is_active = models.BooleanField('активна', default=True)
    created_at = models.DateTimeField('создана', auto_now_add=True)
    updated_at = models.DateTimeField('изменена', auto_now=True)

    class Meta:
        ordering = ('name',)
        verbose_name = 'Категория оборудования'
        verbose_name_plural = 'Категории оборудования'
        default_permissions = ()
        constraints = [icon_constraint('equipment_category_icon_allowed')]

    def __str__(self):
        return self.name

    @property
    def display_icon(self):
        return resolve_icon(self.icon, fallback=Icon.CATEGORY)


class Equipment(models.Model):
    name = models.CharField('наименование модели', max_length=150, unique=True)
    icon = icon_field()
    photo = models.FileField('фотография', upload_to='equipment/photos/', blank=True, editable=False)
    photo_thumbnail = models.FileField('миниатюра', upload_to='equipment/photos/', blank=True, editable=False)
    category = models.ForeignKey(
        EquipmentCategory, verbose_name='категория', on_delete=models.PROTECT,
        related_name='equipment',
    )
    responsible_designer = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='ответственный конструктор',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='assigned_equipment',
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='автор',
        on_delete=models.PROTECT, related_name='created_equipment',
    )
    created_at = models.DateTimeField('создано', auto_now_add=True)
    updated_at = models.DateTimeField('изменено', auto_now=True)

    class Meta:
        ordering = ('name',)
        verbose_name = 'Оборудование'
        verbose_name_plural = 'Оборудование'
        default_permissions = ()
        permissions = EQUIPMENT_PERMISSIONS
        constraints = [icon_constraint('equipment_icon_allowed')]

    def __str__(self):
        return self.name

    @property
    def display_icon(self):
        return resolve_icon(self.icon, self.category.icon)

    @property
    def approved_version(self):
        return self.versions.filter(status=EquipmentVersion.Status.APPROVED).first()


class EquipmentVersion(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', 'Черновик'
        PENDING = 'pending', 'На согласовании'
        APPROVED = 'approved', 'Утверждён'
        ARCHIVED = 'archived', 'Архивный'

    equipment = models.ForeignKey(
        Equipment, verbose_name='оборудование', on_delete=models.PROTECT,
        related_name='versions',
    )
    number = models.CharField(
        'номер версии', max_length=32, default='1.0',
        validators=[RegexValidator(
            r'\A(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z',
            'Укажите номер в формате major.minor, например 1.0 или 1.10.',
        )],
    )
    description = models.TextField('описание', blank=True)
    notes = models.TextField('примечания', blank=True)
    status = models.CharField('статус', max_length=10, choices=Status.choices, default=Status.DRAFT)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='автор', on_delete=models.PROTECT,
        related_name='created_equipment_versions',
    )
    created_at = models.DateTimeField('создана', auto_now_add=True)
    updated_at = models.DateTimeField('изменена', auto_now=True)
    submitted_at = models.DateTimeField('отправлена на согласование', null=True, blank=True)
    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='отправил на согласование',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='submitted_equipment_versions',
    )
    approved_at = models.DateTimeField('утверждена', null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='утвердил',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='approved_equipment_versions',
    )
    return_reason = models.TextField('причина возврата на доработку', blank=True)
    returned_at = models.DateTimeField('возвращена на доработку', null=True, blank=True)
    returned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='вернул на доработку',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='returned_equipment_versions',
    )
    archived_at = models.DateTimeField('архивирована', null=True, blank=True)
    archived_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name='архивировал',
        on_delete=models.SET_NULL, null=True, blank=True, related_name='archived_equipment_versions',
    )
    revision = models.PositiveIntegerField('ревизия', default=1, validators=[MinValueValidator(1)])
    equipment_name_snapshot = models.CharField('наименование при утверждении', max_length=150, blank=True)
    category_name_snapshot = models.CharField('категория при утверждении', max_length=150, blank=True)
    excel_import_exclusions = models.JSONField('исключённые строки импорта Excel', default=list, blank=True)

    class Meta:
        ordering = ('-created_at', '-pk')
        verbose_name = 'Версия шаблона'
        verbose_name_plural = 'Версии шаблонов'
        default_permissions = ()
        constraints = [
            models.UniqueConstraint(fields=('equipment', 'number'), name='equipment_version_unique_number'),
            models.UniqueConstraint(
                fields=('equipment',), condition=models.Q(status='approved'),
                name='equipment_version_one_approved',
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=('draft', 'pending', 'approved', 'archived')),
                name='equipment_version_valid_status',
            ),
            models.CheckConstraint(condition=models.Q(revision__gt=0), name='equipment_version_positive_revision'),
        ]

    def __str__(self):
        return f'{self.equipment_name_snapshot or self.equipment.name} · {self.number}'


@receiver(pre_delete, sender=EquipmentVersion)
def protect_published_version(sender, instance, using, **kwargs):
    status = (
        sender.objects.using(using).select_for_update().filter(pk=instance.pk)
        .values_list('status', flat=True).first()
    )
    if status is not None and status != sender.Status.DRAFT:
        raise models.ProtectedError('Физически удалить можно только черновик оборудования.', [instance])

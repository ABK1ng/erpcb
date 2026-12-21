import uuid

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models
from django.utils import timezone


class ExcelImportSession(models.Model):
    class Mode(models.TextChoices):
        CREATE = 'create', 'Создание модели'
        REPLACE = 'replace', 'Обновление состава черновика'
        NEW_VERSION = 'new-version', 'Создание версии из Excel'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    filename = models.CharField(max_length=255)
    workbook = models.BinaryField(null=True, editable=False)
    workbook_size = models.PositiveIntegerField()
    details = models.JSONField(default=dict)
    analysis = models.JSONField(default=dict, encoder=DjangoJSONEncoder)
    references = models.JSONField(default=dict)
    revision = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    touched_at = models.DateTimeField(default=timezone.now, db_index=True)
    completed = models.BooleanField(default=False)
    equipment = models.ForeignKey('Equipment', null=True, on_delete=models.SET_NULL)
    mode = models.CharField(max_length=12, choices=Mode.choices, default=Mode.CREATE)
    source_version = models.ForeignKey('EquipmentVersion', null=True, on_delete=models.SET_NULL,
                                       related_name='+')
    source_revision = models.PositiveIntegerField(null=True)
    comparison_digest = models.CharField(max_length=64, blank=True)
    result_version = models.ForeignKey('EquipmentVersion', null=True, on_delete=models.SET_NULL,
                                       related_name='+')

    class Meta:
        default_permissions = ()

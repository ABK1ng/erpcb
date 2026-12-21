import unicodedata

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


_LOOKALIKES = str.maketrans('АВЕКМНОРСТУХІЅ', 'ABEKMHOPCTYXIS')


def grade_key(value):
    value = unicodedata.normalize('NFKC', value).upper().replace('Ё', 'Е')
    return ''.join(value.translate(_LOOKALIKES).split())


class MaterialGradeMatch(models.Model):
    source_grade = models.CharField('исходная марка', max_length=100)
    source_key = models.CharField(max_length=300, editable=False)
    target_mark = models.ForeignKey('MaterialMark', verbose_name='складская марка', on_delete=models.PROTECT)
    source_type = models.ForeignKey('MaterialType', verbose_name='контекст исходного типа',
                                   null=True, blank=True, on_delete=models.PROTECT)
    comment = models.TextField('комментарий', blank=True, max_length=2000)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_permissions = ()
        ordering = ('source_grade', 'pk')
        constraints = [
            models.UniqueConstraint(fields=('source_key',), condition=models.Q(is_active=True),
                                    name='warehouse_unique_active_grade_match'),
        ]

    def clean(self):
        self.source_key = grade_key(self.source_grade)
        if not self.source_key:
            raise ValidationError({'source_grade': 'Укажите исходную марку.'})
        if len(self.source_key) > 300:
            raise ValidationError({'source_grade': 'Сократите обозначение марки.'})
        if self.target_mark_id and self.source_key == grade_key(self.target_mark.name):
            raise ValidationError({'target_mark': 'Выберите отличающуюся складскую марку.'})
        if (self.is_active and type(self).objects.filter(source_key=self.source_key, is_active=True)
                .exclude(pk=self.pk).exists()):
            raise ValidationError({'source_grade': 'Для исходной марки уже есть действующее соответствие.'})

    def save(self, *args, **kwargs):
        self.source_key = grade_key(self.source_grade)
        super().save(*args, **kwargs)


class MaterialGradeMatchChange(models.Model):
    match = models.ForeignKey(MaterialGradeMatch, on_delete=models.PROTECT, related_name='changes')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    actor_name = models.CharField(max_length=452)
    action = models.CharField(max_length=16)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_permissions = ()
        ordering = ('-created_at', '-pk')

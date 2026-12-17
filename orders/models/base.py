from datetime import datetime

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.utils import timezone


def employee(label, *, optional=False):
    return models.ForeignKey(
        settings.AUTH_USER_MODEL, verbose_name=label, on_delete=models.PROTECT,
        related_name='+', null=optional, blank=optional,
    )


class OrderModel(models.Model):
    # Переназначение родителя нарушило бы связи уже созданных дочерних записей.
    fixed_fields = ()

    class Meta:
        abstract = True
        default_permissions = ()

    def clean_fields(self, exclude=None):
        # Django при приведении к int молча отбрасывает дробную часть.
        for field in self._meta.fields:
            if isinstance(field, models.PositiveBigIntegerField) and field.name not in (exclude or ()):
                value = getattr(self, field.attname)
                if value is not None and not isinstance(value, str) and value != field.to_python(value):
                    raise ValidationError({field.name: 'Укажите целое число.'})
        super().clean_fields(exclude=exclude)

    def clean(self):
        super().clean()
        for field in self._meta.fields:
            if isinstance(field, models.DateTimeField):
                value = getattr(self, field.attname)
                if isinstance(value, datetime) and timezone.is_naive(value):
                    raise ValidationError({field.name: 'Укажите время с часовым поясом.'})
        if self.pk is not None and self.fixed_fields:
            values = {key: getattr(self, key) for key in self.fixed_fields}
            if type(self).objects.filter(pk=self.pk).exclude(**values).exists():
                raise ValidationError('Изменение исходных связей запрещено.')
        try:
            self.check_links()
        except ObjectDoesNotExist as exc:
            raise ValidationError('Связанная запись не найдена.') from exc

    def check_links(self):
        pass

    def save(self, *args, **kwargs):
        # Нормализуем Decimal и даты до межполевых проверок. Внешние ключи
        # защищены БД, не загружаем каждый справочник ради проверки наличия.
        self.clean_fields(exclude={field.name for field in self._meta.fields if field.is_relation})
        self.clean()
        return super().save(*args, **kwargs)


class ImmutableRecord(OrderModel):
    class Meta(OrderModel.Meta):
        abstract = True

    def clean(self):
        super().clean()
        if self.pk is not None and type(self).objects.filter(pk=self.pk).exists():
            raise ValidationError('Исходную запись изменять нельзя.')

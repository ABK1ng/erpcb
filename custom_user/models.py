from django.conf import settings
from django.contrib.auth.models import AbstractUser, Group
from django.core.exceptions import ValidationError
from django.db import models, router, transaction
from django.db.models import F, Q
from django.utils.translation import gettext_lazy as _
from django.utils.functional import cached_property

from .managers import UserManager


class User(AbstractUser):
    patronymic = models.CharField(_("отчество"), max_length=150, blank=True)
    birth_date = models.DateField(_("дата рождения"), null=True, blank=True)
    created_at = models.DateTimeField(_("создан"), auto_now_add=True)
    updated_at = models.DateTimeField(_("обновлён"), auto_now=True)

    objects = UserManager()

    class Meta(AbstractUser.Meta):
        ordering = ("last_name", "first_name", "patronymic")
        verbose_name = _("Пользователь")
        verbose_name_plural = _("Пользователи")

    def __str__(self):
        return self.get_full_name() or self.username

    def get_full_name(self):
        parts = (self.last_name, self.first_name, self.patronymic)
        return " ".join(part.strip() for part in parts if part.strip())

    def get_short_name(self):
        return self.first_name.strip() or self.username

    @cached_property
    def has_avatar(self):
        return self.pk is not None and UserAvatar.objects.filter(user_id=self.pk).exists()

    @property
    def current_employment(self):
        if self.pk is None:
            return None
        return self.employments.filter(termination_date__isnull=True).first()

    @property
    def is_employed(self):
        return self.pk is not None and self.employments.filter(termination_date__isnull=True).exists()

    @property
    def current_positions(self):
        employment = self.current_employment
        return employment.positions.all() if employment else Position.objects.none()


class UserAvatar(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    image = models.BinaryField()


class Position(models.Model):
    # Длина имени должна совпадать с ограничением auth.Group.name.
    name = models.CharField(_("название"), max_length=150, unique=True)
    parent = models.ForeignKey(
        "self",
        verbose_name=_("родительская должность"),
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="children",
    )
    description = models.TextField(_("описание"), blank=True)
    group = models.OneToOneField(
        Group,
        verbose_name=_("группа"),
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="position",
    )
    created_at = models.DateTimeField(_("создана"), auto_now_add=True)
    updated_at = models.DateTimeField(_("обновлена"), auto_now=True)

    class Meta:
        ordering = ("name",)
        verbose_name = _("Должность")
        verbose_name_plural = _("Должности")

    def __str__(self):
        return self.name

    def get_ancestors(self) -> list["Position"]:
        ancestors, seen = [], set()
        position = self
        while position is not None and position.pk not in seen:
            ancestors.append(position)
            seen.add(position.pk)
            position = position.parent
        return ancestors

    def clean(self):
        super().clean()
        errors = {}
        if self.pk and self.parent_id:
            if any(parent.pk == self.pk for parent in self.parent.get_ancestors()):
                errors["parent"] = _("Иерархия должностей не может содержать цикл.")
        using = router.db_for_write(type(self), instance=self)
        if Group.objects.using(using).filter(name=self.name).exclude(pk=self.group_id).exists():
            errors["name"] = _("Группа с таким именем уже существует.")
        if errors:
            raise ValidationError(errors)

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        using = using or router.db_for_write(type(self), instance=self)
        # Должность и связанная группа сохраняются одной транзакцией.
        with transaction.atomic(using=using):
            super().save(
                force_insert=force_insert, force_update=force_update,
                using=using, update_fields=update_fields,
            )


class Employment(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_("пользователь"),
        on_delete=models.CASCADE,
        related_name="employments",
    )
    hire_date = models.DateField(_("дата приёма"))
    termination_date = models.DateField(
        _("дата увольнения"),
        null=True,
        blank=True,
        help_text=_("Пусто = работает по настоящее время"),
    )
    positions = models.ManyToManyField(
        Position, verbose_name=_("должности"), related_name="employments", blank=True,
    )
    comment = models.TextField(_("комментарий"), blank=True)
    created_at = models.DateTimeField(_("создан"), auto_now_add=True)
    updated_at = models.DateTimeField(_("обновлён"), auto_now=True)

    class Meta:
        ordering = ("-hire_date",)
        verbose_name = _("Период работы")
        verbose_name_plural = _("Периоды работы")
        constraints = [
            models.CheckConstraint(
                condition=Q(termination_date__isnull=True) | Q(termination_date__gte=F("hire_date")),
                name="employment_termination_gte_hire",
                violation_error_message=_("Дата увольнения не может предшествовать дате приёма."),
            ),
            models.UniqueConstraint(
                fields=["user"],
                condition=Q(termination_date__isnull=True),
                name="employment_one_open_per_user",
                violation_error_message=_("У пользователя уже есть открытый период работы."),
            ),
        ]
        indexes = [models.Index(fields=["user", "termination_date"])]

    def __str__(self):
        return f"{self.user} · {self.hire_date}"

    @property
    def is_current(self):
        return self.termination_date is None

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        using = using or router.db_for_write(type(self), instance=self)
        # Изменение периода и пересчёт доступа должны завершиться вместе.
        with transaction.atomic(using=using):
            super().save(
                force_insert=force_insert, force_update=force_update,
                using=using, update_fields=update_fields,
            )

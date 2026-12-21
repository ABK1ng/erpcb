from itertools import groupby

from django import forms
from django.contrib import admin
from django.contrib.admin.utils import unquote
from django.contrib.auth.admin import UserAdmin as DjangoUserAdmin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Exists, OuterRef, Prefetch
from django.http import Http404
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from warehouse.models import WarehouseAccess
from warehouse.permissions import WarehousePermissions

from .models import Employment, Position, User
from .signals import sync_user_employment
from .urls import effective_permissions_urls

admin.site.site_header = _("Управление ERP")
admin.site.site_title = _("ERP")
admin.site.index_title = _("Администрирование")


class EmploymentInlineForm(forms.ModelForm):
    def validate_constraints(self):
        # Открытые периоды проверяются вместе с закрываемыми и удаляемыми строками.
        exclude = self._get_validation_exclusions() | {"user"}
        try:
            self.instance.validate_constraints(exclude=exclude)
        except ValidationError as error:
            self._update_errors(error)


class EmploymentInlineFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        open_count = sum(
            bool(form.cleaned_data)
            and not form.cleaned_data.get("DELETE")
            and form.cleaned_data.get("termination_date") is None
            for form in self.forms
        )
        if open_count > 1:
            raise ValidationError(_("У пользователя может быть только один открытый период работы."))

    @property
    def initial_forms(self):
        forms = super().initial_forms
        if getattr(self, "_saving_existing", False):
            # Закрываем и удаляем периоды до открытия другого периода.
            return sorted(
                forms,
                key=lambda form: not form.cleaned_data.get("DELETE")
                and form.cleaned_data.get("termination_date") is None,
            )
        return forms

    def save_existing_objects(self, commit=True):
        self._saving_existing = True
        try:
            return super().save_existing_objects(commit)
        finally:
            self._saving_existing = False


class EmploymentInline(admin.TabularInline):
    model = Employment
    form = EmploymentInlineForm
    formset = EmploymentInlineFormSet
    filter_horizontal = ("positions",)
    extra = 1


@admin.register(User)
class UserAdmin(DjangoUserAdmin):
    change_form_template = "admin/custom_user/user/change_form.html"
    fieldsets = DjangoUserAdmin.fieldsets + (
        (_("Личные данные"), {"fields": ("patronymic", "birth_date")}),
        (_("Аудит"), {"fields": ("created_at", "updated_at")}),
    )
    add_fieldsets = DjangoUserAdmin.add_fieldsets + (
        (_("Личные данные"), {"fields": ("last_name", "first_name", "patronymic", "birth_date")}),
    )
    readonly_fields = ("created_at", "updated_at")
    list_display = ("username", "get_full_name", "get_current_positions", "is_active", "is_employed", "is_staff")
    list_filter = ("is_active", "is_staff", "is_superuser", "employments__positions")
    search_fields = ("username", "last_name", "first_name", "patronymic", "email")
    inlines = (EmploymentInline,)
    ordering = User._meta.ordering

    def get_queryset(self, request):
        open_employments = Employment.objects.filter(termination_date__isnull=True)
        return (
            super().get_queryset(request)
            .annotate(open_employment_exists=Exists(open_employments.filter(user_id=OuterRef("pk"))))
            .prefetch_related(Prefetch(
                "employments", queryset=open_employments.prefetch_related("positions"), to_attr="open_employments",
            ))
        )

    @admin.display(description=_("ФИО"), ordering="last_name")
    def get_full_name(self, obj):
        return obj.get_full_name()

    @admin.display(description=_("Текущие должности"))
    def get_current_positions(self, obj):
        if obj.open_employments:
            return ", ".join(position.name for position in obj.open_employments[0].positions.all())
        return None

    @admin.display(description=_("Работает"), boolean=True, ordering="open_employment_exists")
    def is_employed(self, obj):
        return obj.open_employment_exists

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        # Стандартное поле групп не должно переопределять членство по должностям.
        sync_user_employment(form.instance.pk, form.instance._state.db, sync_active=False)

    def get_urls(self):
        return effective_permissions_urls(self) + super().get_urls()

    def effective_permissions_view(self, request, object_id):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        user = self.get_object(request, unquote(object_id))
        if user is None:
            raise Http404
        if not self.has_view_or_change_permission(request, user):
            raise PermissionDenied

        permissions = sorted(permission.split(".", 1) for permission in user.get_all_permissions())
        permissions_by_app = {
            app: [codename for _, codename in entries]
            for app, entries in groupby(permissions, key=lambda permission: permission[0])
        }
        request.current_app = self.admin_site.name
        return TemplateResponse(
            request,
            "admin/custom_user/user/effective_permissions.html",
            {
                **self.admin_site.each_context(request),
                "title": _("Эффективные права пользователя"),
                "opts": self.model._meta,
                "employee": user,
                "positions": user.current_positions,
                "groups": user.groups.order_by("name"),
                "permissions_by_app": permissions_by_app,
                "warehouse_scopes": WarehousePermissions(user).operation_scopes(),
            },
        )


class WarehouseAccessFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        scopes = set()
        for form in self.forms:
            data = form.cleaned_data
            if not data or data.get("DELETE"):
                continue
            scope = (data["operation"], data["warehouse"])
            if scope in scopes:
                raise ValidationError(_("Для этой операции склад уже указан."))
            scopes.add(scope)


class WarehouseAccessInline(admin.TabularInline):
    model = WarehouseAccess
    formset = WarehouseAccessFormSet
    fields = ("operation", "warehouse")
    extra = 0
    ordering = ("operation", "warehouse__name")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "warehouse":
            kwargs["empty_label"] = _("Все склады")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(Position)
class PositionAdmin(admin.ModelAdmin):
    list_display = ("name", "parent", "get_ancestors_count", "group")
    list_filter = ("parent",)
    list_select_related = ("parent", "group")
    search_fields = ("name",)
    readonly_fields = ("group", "edit_group_permissions", "inherited_from")

    def get_inlines(self, request, obj):
        if request.user.is_superuser:
            return (WarehouseAccessInline,)
        return super().get_inlines(request, obj)

    @admin.display(description=_("Родительских должностей"))
    def get_ancestors_count(self, obj):
        return len(obj.get_ancestors()) - 1

    @admin.display(description=_("Унаследовано от"))
    def inherited_from(self, obj):
        if obj:
            return ", ".join(position.name for position in obj.get_ancestors()[1:])
        return None

    @admin.display(description=_("Права группы"))
    def edit_group_permissions(self, obj):
        if obj and obj.group_id:
            url = reverse("admin:auth_group_change", args=[obj.group_id], current_app=self.admin_site.name)
            return format_html('<a href="{}">{}</a>', url, _("Редактировать права группы"))
        return None


@admin.register(Employment)
class EmploymentAdmin(admin.ModelAdmin):
    list_display = ("user", "hire_date", "termination_date", "is_current", "get_positions")
    list_filter = (("termination_date", admin.EmptyFieldListFilter), "positions")
    list_select_related = ("user",)
    search_fields = ("user__last_name", "user__first_name", "user__username")
    # Для должностей Django отдаёт приоритет автодополнению в отдельной форме.
    autocomplete_fields = ("user", "positions")
    filter_horizontal = ("positions",)
    readonly_fields = ("created_at", "updated_at")

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("positions")

    @admin.display(description=_("Работает"), boolean=True)
    def is_current(self, obj):
        return obj.is_current

    @admin.display(description=_("Должности"))
    def get_positions(self, obj):
        return ", ".join(position.name for position in obj.positions.all())

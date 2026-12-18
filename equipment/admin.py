from django.contrib import admin

from .access import EquipmentAccess
from .models import (
    AssemblyUnit,
    Equipment,
    EquipmentCategory,
    EquipmentChangeLog,
    EquipmentVersion,
    Part,
    ProductionArea,
    ProductionOperation,
    PurchasedComponent,
)
from .permissions import MANAGE_REFERENCES, VIEW_HISTORY, VIEW_TEMPLATES
from .services.references import save_reference


@admin.register(Equipment, EquipmentVersion, AssemblyUnit, Part, PurchasedComponent, ProductionOperation)
class EquipmentReadOnlyAdmin(admin.ModelAdmin):
    actions = None
    view_permission = VIEW_TEMPLATES

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if self.model is Equipment:
            return queryset.filter(versions__isnull=False).distinct()
        return queryset

    def has_module_permission(self, request):
        return self.has_view_permission(request)

    def has_view_permission(self, request, obj=None):
        return EquipmentAccess.for_user(request.user).allows(self.view_permission)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(EquipmentChangeLog)
class EquipmentChangeLogAdmin(EquipmentReadOnlyAdmin):
    view_permission = VIEW_HISTORY


@admin.register(EquipmentCategory, ProductionArea)
class EquipmentReferenceAdmin(EquipmentReadOnlyAdmin):
    list_display = ('name', 'is_active')

    def has_view_permission(self, request, obj=None):
        return self.has_change_permission(request, obj) or super().has_view_permission(request, obj)

    def has_add_permission(self, request):
        return EquipmentAccess.for_user(request.user).allows(MANAGE_REFERENCES)

    def has_change_permission(self, request, obj=None):
        return self.has_add_permission(request)

    def get_readonly_fields(self, request, obj=None):
        if isinstance(obj, ProductionArea):
            return ('code',)
        return super().get_readonly_fields(request, obj)

    def save_model(self, request, obj, form, change):
        fields = {name: form.cleaned_data[name] for name in form.changed_data if name in form.cleaned_data}
        saved = save_reference(self.model, actor=request.user, pk=obj.pk, **fields)
        obj.pk = saved.pk
        obj.refresh_from_db()

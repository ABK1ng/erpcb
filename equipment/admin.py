from django.contrib import admin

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


@admin.register(Equipment, EquipmentVersion, AssemblyUnit, Part, PurchasedComponent, ProductionOperation)
class EquipmentReadOnlyAdmin(admin.ModelAdmin):
    actions = None
    view_permission = VIEW_TEMPLATES

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm(f'equipment.{self.view_permission}')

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
        return request.user.has_perm(f'equipment.{MANAGE_REFERENCES}')

    def has_change_permission(self, request, obj=None):
        return self.has_add_permission(request)

    def get_readonly_fields(self, request, obj=None):
        if isinstance(obj, ProductionArea):
            return ('code',)
        return super().get_readonly_fields(request, obj)

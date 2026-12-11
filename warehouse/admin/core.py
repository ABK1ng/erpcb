from django.contrib import admin

from ..models import (
    Warehouse, StorageLocation,
    MetalKind, GoodsKind, MaterialType, MaterialMark,
    Order, InventorySession, WarehouseAccess,
    MetalInventoryLine, GoodsInventoryLine,
)


# ============================================================
# Warehouse
# ============================================================
@admin.register(Warehouse)
class WarehouseAdmin(admin.ModelAdmin):
    list_display = ('name', 'code', 'kind', 'has_locations', 'is_active', 'location_count')
    list_filter = ('kind', 'has_locations', 'is_active')
    search_fields = ('name', 'code')
    readonly_fields = ('location_count',)

    fieldsets = (
        (None, {'fields': ('name', 'code')}),
        ('Параметры', {'fields': ('kind', 'has_locations', 'is_active')}),
        ('Статистика', {'fields': ('location_count',)}),
    )

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('locations')

    @admin.display(description='Локаций')
    def location_count(self, obj):
        return obj.locations.count() if obj.pk else 0


# ============================================================
# StorageLocation
# ============================================================
@admin.register(StorageLocation)
class StorageLocationAdmin(admin.ModelAdmin):
    list_display = ('full_code', 'warehouse', 'location_type', 'name', 'is_active')
    list_filter = ('warehouse', 'location_type', 'is_active')
    search_fields = ('code', 'name', 'warehouse__name')
    autocomplete_fields = ('warehouse', 'parent')
    list_select_related = ('warehouse', 'parent')


# ============================================================
# MetalKind
# ============================================================
@admin.register(MetalKind)
class MetalKindAdmin(admin.ModelAdmin):
    list_display = ('name', 'min_keep_length_mm', 'min_keep_side_mm', 'geometry_fields_display')
    search_fields = ('name',)

    @admin.display(description='Поля геометрии')
    def geometry_fields_display(self, obj):
        return ', '.join(obj.geometry_fields or []) or '—'


# ============================================================
# GoodsKind
# ============================================================
@admin.register(GoodsKind)
class GoodsKindAdmin(admin.ModelAdmin):
    list_display = ('name', 'unit', 'is_returnable')
    list_filter = ('unit', 'is_returnable')
    search_fields = ('name',)


# ============================================================
# MaterialType
# ============================================================
@admin.register(MaterialType)
class MaterialTypeAdmin(admin.ModelAdmin):
    list_display = ('name', 'mark_count')
    search_fields = ('name',)

    @admin.display(description='Марок')
    def mark_count(self, obj):
        return obj.marks.count() if obj.pk else 0


# ============================================================
# MaterialMark
# ============================================================
@admin.register(MaterialMark)
class MaterialMarkAdmin(admin.ModelAdmin):
    list_display = ('name', 'material_type', 'density_g_cm3')
    list_filter = ('material_type',)
    search_fields = ('name',)
    autocomplete_fields = ('material_type',)
    list_select_related = ('material_type',)


# ============================================================
# Order
# ============================================================
@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ('number', 'name', 'is_system')
    list_filter = ('is_system',)
    search_fields = ('number', 'name')


# ============================================================
# InventorySession (с инлайнами)
# ============================================================
class MetalInventoryLineInline(admin.TabularInline):
    model = MetalInventoryLine
    extra = 0
    fields = (
        'piece',
        'expected_length_mm', 'actual_length_mm',
        'expected_width_mm', 'actual_width_mm',
        'expected_height_mm', 'actual_height_mm',
        'comment',
    )
    readonly_fields = (
        'expected_length_mm', 'expected_width_mm', 'expected_height_mm',
    )
    autocomplete_fields = ('piece',)


class GoodsInventoryLineInline(admin.TabularInline):
    model = GoodsInventoryLine
    extra = 0
    fields = (
        'nomenclature',
        'expected_quantity', 'actual_quantity',
        'expected_length_mm', 'actual_length_mm',
        'comment',
    )
    readonly_fields = ('expected_quantity', 'expected_length_mm')
    autocomplete_fields = ('nomenclature',)


@admin.register(InventorySession)
class InventorySessionAdmin(admin.ModelAdmin):
    list_display = ('warehouse', 'date', 'responsible', 'opened_by', 'status', 'closed_at')
    list_filter = ('status', 'warehouse', 'date')
    search_fields = ('responsible__username', 'responsible__last_name', 'warehouse__name')
    list_select_related = ('warehouse', 'responsible', 'opened_by')
    autocomplete_fields = ('warehouse',)
    readonly_fields = ('warehouse', 'responsible', 'opened_by', 'status', 'date', 'closed_at')
    inlines = (MetalInventoryLineInline, GoodsInventoryLineInline)

    fieldsets = (
        (None, {'fields': ('warehouse', 'responsible', 'opened_by', 'status')}),
        ('Даты', {'fields': ('date', 'closed_at')}),
    )

    # Пересчёт и закрытие выполняются через штатный складской процесс.
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(WarehouseAccess)
class WarehouseAccessAdmin(admin.ModelAdmin):
    list_display = ('position', 'operation', 'warehouse_scope')
    list_filter = ('position', 'operation', 'warehouse')
    search_fields = ('position__name', 'warehouse__name', 'warehouse__code')
    list_select_related = ('position', 'warehouse')
    ordering = ('position__name', 'operation', 'warehouse__name')

    @admin.display(description='Склад', ordering='warehouse__name')
    def warehouse_scope(self, obj):
        return obj.warehouse or 'Все склады'

    def has_module_permission(self, request):
        return request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    has_add_permission = has_view_permission
    has_change_permission = has_view_permission
    has_delete_permission = has_view_permission

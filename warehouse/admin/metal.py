from django.contrib import admin

from ..models import (
    MetalNomenclature, MetalPiece, MetalMovement, StorageLocation
)


@admin.register(MetalNomenclature)
class MetalNomenclatureAdmin(admin.ModelAdmin):
    list_display = (
        'name_display', 'kind', 'mark',
        'thickness_mm', 'width_mm', 'height_mm', 'diameter_mm',
        'arrival_unit', 'weight_per_m_kg',
    )
    list_filter = ('kind', 'type', 'mark', 'arrival_unit')
    search_fields = ('mark__name', 'kind__name', 'type__name')
    autocomplete_fields = ('kind', 'type', 'mark')
    list_select_related = ('kind', 'type', 'mark')
    readonly_fields = ('weight_per_m_kg',)

    fieldsets = (
        ('Классификация', {'fields': ('kind', 'type', 'mark')}),
        ('Геометрия', {
            'fields': ('thickness_mm', 'width_mm', 'height_mm', 'diameter_mm'),
            'description': 'Лист — толщина; труба — диаметр + стенка; '
                           'профиль — W×H + стенка; круг — диаметр; '
                           'квадрат — W=H; шестигранник — ширина.',
        }),
        ('Учёт', {'fields': ('arrival_unit', 'weight_per_m_kg')}),
    )

    @admin.display(description='Название')
    def name_display(self, obj):
        return obj.name_display


@admin.register(MetalPiece)
class MetalPieceAdmin(admin.ModelAdmin):
    list_display = (
        'nomenclature', 'warehouse', 'storage_location',
        'length_mm', 'width_mm', 'height_mm', 'weight_kg',
        'created_at', 'created_by',
    )
    list_filter = ('warehouse', 'nomenclature__kind')
    search_fields = (
        'nomenclature__mark__name', 'nomenclature__kind__name',
        'warehouse__name', 'created_by__username', 'created_by__last_name',
    )
    autocomplete_fields = ('nomenclature', 'warehouse', 'storage_location')
    readonly_fields = ('created_at',)
    list_select_related = ('nomenclature', 'warehouse', 'storage_location', 'created_by')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'storage_location':
            kwargs['queryset'] = StorageLocation.objects.filter(location_type='shelf')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(MetalMovement)
class MetalMovementAdmin(admin.ModelAdmin):
    list_display = (
        'type', 'nomenclature', 'warehouse',
        'length_mm', 'weight_kg',
        'order', 'inventory_session',
        'user_ref', 'created_at', 'is_reverted',
    )
    list_filter = ('type', 'warehouse', 'is_reverted', 'created_at')
    search_fields = (
        'nomenclature__mark__name', 'nomenclature__kind__name',
        'warehouse__name', 'user_ref__username', 'user_ref__last_name', 'order__number', 'comment',
    )
    autocomplete_fields = ('nomenclature', 'warehouse', 'order', 'inventory_session')
    readonly_fields = ('created_at', 'is_reverted', 'reverted_by', 'reverted_at')
    list_select_related = ('nomenclature', 'warehouse', 'order', 'inventory_session', 'user_ref')
    date_hierarchy = 'created_at'

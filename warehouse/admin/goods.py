from django.contrib import admin

from ..models import (
    GoodsSpec, GoodsNomenclature, GoodsPiece, GoodsMovement, StorageLocation
)


@admin.register(GoodsSpec)
class GoodsSpecAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'kind', 'name', 'type', 'mark')
    list_filter = ('kind', 'type', 'mark')
    search_fields = ('name', 'kind__name', 'mark__name')
    autocomplete_fields = ('kind', 'type', 'mark')
    list_select_related = ('kind', 'type', 'mark')


@admin.register(GoodsNomenclature)
class GoodsNomenclatureAdmin(admin.ModelAdmin):
    list_display = ('name_display', 'kind', 'spec', 'name')
    list_filter = ('kind',)
    search_fields = ('name', 'spec__name', 'spec__kind__name', 'spec__mark__name')
    autocomplete_fields = ('kind', 'spec')
    list_select_related = ('kind', 'spec', 'spec__mark')

    @admin.display(description='Название')
    def name_display(self, obj):
        return obj.name_display


@admin.register(GoodsPiece)
class GoodsPieceAdmin(admin.ModelAdmin):
    list_display = (
        'nomenclature', 'warehouse', 'storage_location',
        'quantity', 'length_mm', 'issued_to', 'issued_at', 'created_at',
    )
    list_filter = ('warehouse', 'nomenclature__kind', 'issued_to')
    search_fields = (
        'nomenclature__name', 'nomenclature__spec__name',
        'warehouse__name', 'issued_to', 'created_by__username', 'created_by__last_name',
    )
    autocomplete_fields = ('nomenclature', 'warehouse', 'storage_location')
    readonly_fields = ('created_at',)
    list_select_related = ('nomenclature', 'warehouse', 'storage_location')

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == 'storage_location':
            kwargs['queryset'] = StorageLocation.objects.filter(location_type='shelf')
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


@admin.register(GoodsMovement)
class GoodsMovementAdmin(admin.ModelAdmin):
    list_display = (
        'type', 'nomenclature', 'warehouse',
        'quantity', 'length_mm',
        'issued_to', 'order', 'inventory_session',
        'user_ref', 'created_at', 'is_reverted',
    )
    list_filter = ('type', 'warehouse', 'is_reverted', 'created_at')
    search_fields = (
        'nomenclature__name', 'nomenclature__spec__name',
        'warehouse__name', 'user_ref__username', 'user_ref__last_name', 'issued_to', 'order__number', 'comment',
    )
    autocomplete_fields = ('nomenclature', 'warehouse', 'order', 'inventory_session')
    readonly_fields = ('created_at', 'is_reverted', 'reverted_by', 'reverted_at')
    list_select_related = ('nomenclature', 'warehouse', 'order', 'inventory_session', 'user_ref')
    date_hierarchy = 'created_at'

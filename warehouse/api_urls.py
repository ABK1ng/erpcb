from django.urls import path

from . import api

app_name = 'api'

urlpatterns = [
    path('material-types/', api.api_material_types, name='material_types'),
    path('marks/', api.api_marks, name='marks'),
    path('nomenclatures/', api.api_nomenclatures, name='nomenclatures'),
    path('warehouses/', api.api_warehouses, name='warehouses'),
    path('locations/', api.api_locations, name='locations'),
    path('orders/', api.api_orders, name='orders'),
    path('kinds/', api.api_kinds, name='kinds'),
    path('receipt/', api.receipt_create, name='receipt_create'),
]

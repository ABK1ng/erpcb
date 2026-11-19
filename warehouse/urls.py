from django.urls import path
from . import views

app_name = 'warehouse'

urlpatterns = [
    # Остатки
    path('metal/', views.StubView.as_view(page_title='Остатки металла'), name='metal_stock'),
    path('goods/', views.StubView.as_view(page_title='Остатки товара'), name='goods_stock'),

    # Операции
    path('receipt/', views.StubView.as_view(page_title='Приёмка'), name='receipt'),
    path('movements/', views.StubView.as_view(page_title='Движения'), name='movements'),
    path('inventory/', views.StubView.as_view(page_title='Инвентаризация'), name='inventory_list'),

    # Справочники
    path('warehouses/', views.StubView.as_view(page_title='Склады'), name='warehouse_list'),
    path('metal-kinds/', views.StubView.as_view(page_title='Виды металла'), name='metal_kind_list'),
    path('material-marks/', views.StubView.as_view(page_title='Марки'), name='material_mark_list'),
]
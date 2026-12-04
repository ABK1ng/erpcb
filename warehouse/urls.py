from django.urls import path, include
from . import views

app_name = 'warehouse'

urlpatterns = [
    # Главная склада
    path('', views.WarehouseIndexView.as_view(), name='index'),

    # Остатки
    path('metal/', views.StubView.as_view(page_title='Остатки металла'), name='metal_stock'),
    path('goods/', views.StubView.as_view(page_title='Остатки товара'), name='goods_stock'),

    # Приёмка металла (реальная страница + модалка)
    path('receipt/', views.receipt, name='receipt'),

    # Движения — временная заглушка
    path('movements/', views.StubView.as_view(page_title='Движения'), name='movements'),

    # Инвентаризация
    path('inventory/', views.StubView.as_view(page_title='Инвентаризация'), name='inventory_list'),

    # JSON-API для формы приёмки
    path('api/', include('warehouse.api_urls')),
]

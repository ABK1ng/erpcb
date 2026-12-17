from django.urls import path, include
from django.views.generic import RedirectView
from . import finished_views, inventory_views, material_match_views, views

app_name = 'warehouse'

urlpatterns = [
    # Главная склада
    path('', views.WarehouseIndexView.as_view(), name='index'),
    path('finished/', finished_views.index, name='finished'),
    path('finished/<int:pk>/history/', finished_views.history, name='finished_history'),
    path('finished/<int:pk>/<slug:action>/', finished_views.command, name='finished_command'),
    path('material-grades/', material_match_views.grade_matches, name='grade_matches'),
    path('material-grades/new/', material_match_views.grade_match_editor, name='grade_match_create'),
    path('material-grades/<int:pk>/', material_match_views.grade_match_editor, name='grade_match_edit'),

    # Остатки
    path('metal/', views.metal_stock, name='metal_stock'),
    path('metal/table/', views.metal_stock, {'partial': True}, name='metal_stock_table'),
    path('goods/', views.goods_stock, name='goods_stock'),
    path('goods/table/', views.goods_stock, {'partial': True}, name='goods_stock_table'),

    # Старые ссылки на приёмку ведут к форме на странице остатков металла.
    path('receipt/', RedirectView.as_view(pattern_name='warehouse:metal_stock'), name='receipt'),

    path('movements/', views.movements, name='movements'),
    path('movements/table/', views.movements, {'partial': True}, name='movements_table'),
    path('movements/metal/', views.movements, {'category': 'metal'}, name='metal_movements'),
    path('movements/metal/table/', views.movements, {'category': 'metal', 'partial': True}, name='metal_movements_table'),
    path('movements/goods/', views.movements, {'category': 'goods'}, name='goods_movements'),
    path('movements/goods/table/', views.movements, {'category': 'goods', 'partial': True}, name='goods_movements_table'),

    # Инвентаризация
    path('inventory/', inventory_views.inventory_list, name='inventory_list'),
    path('inventory/<int:pk>/', inventory_views.inventory_detail, name='inventory_detail'),

    # JSON-API для формы приёмки и списания металла
    path('api/', include('warehouse.api_urls', namespace='api')),

    # API для обновления карточек движений
    path('api/metal-movements-card/', views.metal_movements_card_partial, name='metal_movements_card_partial'),
    path('api/goods-movements-card/', views.goods_movements_card_partial, name='goods_movements_card_partial'),
]

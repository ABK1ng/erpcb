from django.contrib.auth.decorators import login_required
from django.urls import path

from . import api
from . import api_views
from . import goods_api

app_name = 'api'

urlpatterns = [
    path('material-types/', login_required(api.api_material_types), name='material_types'),
    path('marks/', login_required(api.api_marks), name='marks'),
    path('nomenclatures/', login_required(api.api_nomenclatures), name='nomenclatures'),
    path('warehouses/', login_required(api.api_warehouses), name='warehouses'),
    path('locations/', login_required(api.api_locations), name='locations'),
    path('orders/', login_required(api.api_orders), name='orders'),
    path('kinds/', login_required(api.api_kinds), name='kinds'),
    path('receipt/', api.receipt_create, name='receipt_create'),

    # DRF-эндпоинты формы списания металла
    path('metal-kinds/', api_views.MetalKindsAPI.as_view(), name='metal_kinds'),
    path('metal-pieces/', api_views.MetalPiecesAPI.as_view(), name='metal_pieces'),
    path('write-off/', api_views.WriteOffCreateAPI.as_view(), name='write_off_create'),
    path('metal-movements/', api_views.MetalMovementsAPI.as_view(), name='metal_movements'),
    path('goods/catalog/', login_required(goods_api.catalog), name='goods_catalog'),
    path('goods/stock/', login_required(goods_api.stock), name='goods_available_stock'),
    path('goods/receipt/', goods_api.receipt, name='goods_receipt'),
    path('goods/write-off/', goods_api.write_off, name='goods_write_off'),
]

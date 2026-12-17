from django.urls import path

from . import dashboard_views, management_views, views, workspace


app_name = 'orders'
urlpatterns = [
    path('', views.catalog, name='catalog'),
    path('production/', dashboard_views.production, name='production'),
    path('production/data/', dashboard_views.production, {'json': True}, name='production_data'),
    path('create/', views.create, name='create'),
    path('inspection/', management_views.inspection_queue, name='inspection_queue'),
    path('settings/<slug:kind>/', management_views.configuration, name='configuration'),
    path('settings/<slug:kind>/new/', management_views.configure, name='configure_new'),
    path('settings/<slug:kind>/<int:pk>/', management_views.configure, name='configure'),
    path('workspace/', workspace.workspace, name='workspace'),
    path('workspace/time/', workspace.workspace_time, name='workspace_time'),
    path('workspace/actions/<slug:action>/', workspace.workspace_action, name='workspace_action'),
    path('<int:pk>/', views.detail, name='detail'),
    path('<int:pk>/manage/<slug:action>/', management_views.order_command, name='manage'),
    path('<int:pk>/photo/<slug:size>/', views.photo, name='photo'),
    path('<int:pk>/edit/', views.change, {'action': 'edit'}, name='edit'),
    path('<int:pk>/release/', views.change, {'action': 'release'}, name='release'),
    path('<int:pk>/convert-to-stock/', views.change, {'action': 'convert_to_stock'}, name='convert_to_stock'),
]

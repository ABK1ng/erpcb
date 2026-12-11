from django.urls import path

from . import views


app_name = 'equipment'

urlpatterns = [
    path('', views.catalog, name='catalog'),
    path('results/', views.catalog_results, name='catalog_results'),
    path('references/', views.references, name='references'),
    path('references/categories/inline/', views.create_category, name='create_category'),
    path('references/<slug:kind>/<slug:action>/', views.reference_change, name='reference_create'),
    path('references/<slug:kind>/<int:pk>/<slug:action>/', views.reference_change, name='reference_change'),
    path('<int:pk>/', views.detail, name='detail'),
    path('<int:pk>/designer/', views.assign_designer, name='assign_designer'),
    path('<int:pk>/versions/<int:version_id>/', views.detail, name='version_detail'),
]

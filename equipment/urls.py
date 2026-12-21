from django.urls import path

from . import history_views, import_views, views


app_name = 'equipment'

urlpatterns = [
    path('', views.catalog, name='catalog'),
    path('results/', views.catalog_results, name='catalog_results'),
    path('history/deleted-drafts/', history_views.deleted_draft_histories, name='deleted_draft_histories'),
    path('import/', import_views.excel_import, name='excel_import'),
    path('import/<uuid:pk>/', import_views.excel_import_session, name='excel_import_session'),
    path('import/<uuid:pk>/action/', import_views.excel_import_action, name='excel_import_action'),
    path('import/<uuid:pk>/summary/', import_views.excel_import_summary, name='excel_import_summary'),
    path('import/<uuid:pk>/nomenclature/', import_views.excel_import_nomenclature, name='excel_import_nomenclature'),
    path('references/', views.references, name='references'),
    path('references/categories/inline/', views.create_category, name='create_category'),
    path('references/<slug:kind>/<slug:action>/', views.reference_change, name='reference_create'),
    path('references/<slug:kind>/<int:pk>/<slug:action>/', views.reference_change, name='reference_change'),
    path('<int:pk>/', views.detail, name='detail'),
    path('<int:pk>/designer/', views.assign_designer, name='assign_designer'),
    path('<int:pk>/icon/', views.update_icon, name='update_icon'),
    path('<int:pk>/photo/<slug:size>/', views.equipment_photo, name='photo'),
    path('<int:pk>/history/', history_views.history, name='history'),
    path('<int:pk>/history/results/', history_views.history_results, name='history_results'),
    path('<int:pk>/history/<int:entry_id>/', history_views.history_entry, name='history_entry'),
    path('<int:pk>/versions/<int:version_id>/', views.detail, name='version_detail'),
    path('<int:pk>/versions/<int:version_id>/structure/', views.structure, name='structure'),
    path('<int:equipment_id>/versions/<int:version_id>/import/<slug:mode>/',
         import_views.excel_import, name='excel_import_version'),
    path('<int:pk>/versions/<int:version_id>/actions/<slug:action>/',
         views.version_action, name='version_action'),
    path('<int:pk>/versions/<int:version_id>/reports/<slug:kind>/<slug:key>/',
         views.report_detail, name='report_detail'),
    path('<int:pk>/versions/<int:version_id>/nomenclature/', views.nomenclature, name='nomenclature'),
    path('<int:pk>/versions/<int:version_id>/model/<slug:action>/', views.model_editor, name='model_editor'),
    path('<int:pk>/versions/<int:version_id>/structure/<slug:kind>/<slug:action>/',
         views.position_editor, name='position_add'),
    path('<int:pk>/versions/<int:version_id>/structure/<slug:kind>/<int:item_id>/<slug:action>/',
         views.position_editor, name='position_editor'),
]

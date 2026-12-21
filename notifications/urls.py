from django.urls import path

from . import views


app_name = 'notifications'
urlpatterns = [
    path('', views.inbox, name='inbox'),
    path('unread/', views.unread, name='unread'),
    path('read/', views.read, name='read_all'),
    path('<int:pk>/read/', views.read, name='read'),
    path('<int:pk>/open/', views.open_target, name='open'),
]

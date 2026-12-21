from django.urls import path

from . import views

app_name = "project_chats"

urlpatterns = [
    path("", views.index, name="index"),
    path("new/", views.create, name="create"),
    path("unread/", views.unread, name="unread"),
    path("<int:chat_id>/", views.detail, name="detail"),
    path("<int:chat_id>/members/", views.members, name="members"),
    path("<int:chat_id>/members/<int:user_id>/avatar/", views.member_avatar, name="member_avatar"),
    path("<int:chat_id>/feed/", views.feed, name="feed"),
    path("<int:chat_id>/read/", views.read, name="read"),
    path("files/<int:attachment_id>/", views.download, name="download"),
]

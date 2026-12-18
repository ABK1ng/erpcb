from django.urls import path


def effective_permissions_urls(model_admin):
    # ModelAdmin добавляет маршрут перед стандартными маршрутами пользователя.
    return [
        path(
            "<path:object_id>/effective-permissions/",
            model_admin.admin_site.admin_view(model_admin.effective_permissions_view),
            name="custom_user_user_effective_permissions",
        ),
    ]

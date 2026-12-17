from django.apps import AppConfig


class OrdersConfig(AppConfig):
    name = 'orders'
    verbose_name = 'Производственные заказы'

    def ready(self):
        from .services.notifications import register

        register()

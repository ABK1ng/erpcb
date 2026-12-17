from django.apps import AppConfig


class EquipmentConfig(AppConfig):
    name = 'equipment'
    verbose_name = 'Шаблоны оборудования'

    def ready(self):
        from .services.notifications import register

        register()

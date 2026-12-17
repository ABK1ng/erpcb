from django.core.management.base import BaseCommand

from orders.models import ProductionOrder
from orders.services.chats import ensure_order_chat


class Command(BaseCommand):
    help = 'Создаёт отсутствующие чаты производственных заказов.'

    def handle(self, *args, **options):
        missing = ProductionOrder.objects.filter(chat=None).order_by('pk').values_list('pk', flat=True)
        # Постраничная выборка отделяет чтение курсора SQLite от записи в ту же таблицу.
        last_id = 0
        processed = 0
        while ids := list(missing.filter(pk__gt=last_id)[:200]):
            for order_id in ids:
                ensure_order_chat(order_id)
                processed += 1
            last_id = ids[-1]
        self.stdout.write(self.style.SUCCESS(f'Обработано заказов: {processed}.'))

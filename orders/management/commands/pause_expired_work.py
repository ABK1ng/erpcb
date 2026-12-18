from django.core.management.base import BaseCommand

from orders.services.schedule import pause_expired


class Command(BaseCommand):
    help = 'Приостановить личные задания по окончании разрешённых смен.'

    def handle(self, **options):
        self.stdout.write(f'Закрыто интервалов — {pause_expired()}')

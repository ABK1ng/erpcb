from django.core.management.base import BaseCommand

from orders.services.deadline_notifications import check_deadlines


class Command(BaseCommand):
    help = 'Создать системные уведомления о сроках производственных заказов.'

    def handle(self, **options):
        self.stdout.write(f'Создано уведомлений — {check_deadlines()}')

from django.core.management.base import BaseCommand

from equipment.models import ExcelImportSession
from equipment.services.excel_import.session import expiration_cutoff


class Command(BaseCommand):
    help = 'Удалить просроченные сессии импорта Excel вместе с исходными файлами.'

    def handle(self, *args, **options):
        sessions = ExcelImportSession.objects.filter(touched_at__lte=expiration_cutoff())
        count, _ = sessions.delete()
        self.stdout.write(f'Удалено сессий импорта Excel: {count}.')

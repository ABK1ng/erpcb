"""Воспроизводимое локальное наполнение ERP через производственные сервисы."""
import secrets
import sqlite3
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from itertools import zip_longest
from pathlib import Path
from unittest.mock import patch

from django.apps import apps
from django.conf import settings
from django.contrib.auth import authenticate
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.backends.sqlite3._functions import register
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from custom_user.models import User
from equipment.models import ProductionArea
from orders.models import CalendarException
from orders.services import notifications

from ..demo_production import (
    AGES, DemoClock, DemoOrder, already_seeded, fill_stock_journals, seed_inventory, work_day_after,
)
from ..demo_reference import accounts, catalog, seed_initial_stock, stock_sites, versions


APPS = ('custom_user', 'equipment', 'orders', 'warehouse', 'project_chats', 'notifications')


def counts():
    return {m._meta.label_lower: m.objects.count()
            for app in APPS for m in apps.get_app_config(app).get_models()}


@contextmanager
def historical_clock(clock):
    # DateTimeField(default=timezone.now) хранит ссылку, захваченную при импорте модели.
    now = timezone.now
    with ExitStack() as context:
        for model in apps.get_models():
            for field in model._meta.local_fields:
                if field.default is now:
                    context.enter_context(patch.object(field, '_get_default', clock.now))
        context.enter_context(patch.object(timezone, 'now', clock.now))
        yield


def verify_backup(backup):
    source = Path(connection.settings_dict['NAME']).resolve()
    backup = backup.resolve()
    if source == backup or not backup.is_file():
        raise CommandError('Укажите существующий отдельный файл резервной копии.')
    with sqlite3.connect(f'{backup.as_uri()}?mode=ro', uri=True) as snapshot:
        register(snapshot)
        if snapshot.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise CommandError('Проверка целостности резервной копии не прошла.')
        if snapshot.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise CommandError('В резервной копии нарушены внешние ключи.')
        if any(current != saved for current, saved in zip_longest(
            connection.connection.iterdump(), snapshot.iterdump(),
        )):
            raise CommandError('Резервная копия отличается от текущей базы. Подготовьте свежую копию.')


class Command(BaseCommand):
    help = 'Добавить согласованный набор демонстрационных данных в локальную SQLite.'

    def add_arguments(self, parser):
        parser.add_argument('--backup', type=Path, help='Путь к актуальной SQLite-копии подключённой базы.')

    def handle(self, *args, **options):
        if connection.vendor != 'sqlite':
            raise CommandError('Команда предназначена для локальной SQLite.')
        migrations = MigrationExecutor(connection)
        if migrations.migration_plan(migrations.loader.graph.leaf_nodes()):
            raise CommandError('Сначала примените миграции к выбранной базе.')
        source = Path(connection.settings_dict['NAME']).resolve()
        default = (settings.BASE_DIR / 'db.custom_user.sqlite3').resolve()
        if source == default and options['backup'] is None:
            raise CommandError('Для основной локальной базы укажите актуальную копию через --backup.')

        password = secrets.token_urlsafe(18)
        with transaction.atomic():
            if options['backup'] is not None:
                verify_backup(options['backup'])
            before = counts()
            preserved = {row['id']: row for row in User.objects.values()}
            created = self.seed(password, options['verbosity'])
            for user, _ in created:
                login = authenticate(username=user.username, password=password)
                if login is None or login.pk != user.pk:
                    raise CommandError(f'Не удалось проверить вход для {user.username}.')
            if preserved != {row['id']: row for row in User.objects.filter(pk__in=preserved).values()}:
                raise CommandError('Состав или пароли существующих аккаунтов изменились.')
            after = counts()
        for label, previous in before.items():
            if after[label] != previous:
                self.stdout.write(f'{label}: {after[label] - previous:+d} ({after[label]})')
        if created:
            for user, position in created:
                self.stdout.write(f'{user.username} | {user.get_full_name()} | {position}')
            self.stdout.write(f'Пароль новых аккаунтов: {password}')
        if before == after:
            self.stdout.write('Новые записи не потребовались.')

    def seed(self, password, verbosity):
        today = timezone.localdate()
        start = today - timedelta(days=91)
        clock = DemoClock(timezone.now())
        areas = ProductionArea.objects.filter(is_active=True).in_bulk(field_name='code')
        metal_warehouse, location = stock_sites()
        exceptions = CalendarException.objects.in_bulk(field_name='date')
        with historical_clock(clock):
            clock.set(start - timedelta(days=5), 7)
            roster, workers, created = accounts(password, start - timedelta(days=15), areas,
                                                location.warehouse, metal_warehouse)
            goods, metal = catalog()
            approved = versions(roster, areas, goods, metal)
            seed_initial_stock(goods, metal, location, metal_warehouse, roster['warehouse_1'], clock, start)
            demo_ids = {user.pk for user in roster.values()}
            for index, age in enumerate(AGES):
                scenario = DemoOrder(index, roster, workers, location, metal_warehouse, clock, demo_ids)
                if already_seeded(scenario.number):
                    continue
                day = today - timedelta(days=age)
                work_day = work_day_after(day + timedelta(days=1), exceptions)
                if index < 16 and work_day >= today:
                    raise CommandError(f'Недостаточно прошедших смен для заказа {scenario.number}.')
                if verbosity > 1:
                    self.stdout.write(f'Создаётся {scenario.number}', self.style.NOTICE)
                with patch.object(notifications, 'notify', scenario.collect_notification):
                    scenario.seed(approved[index % len(approved)], day, work_day, today)
                scenario.deliver_notifications()
            inventory = seed_inventory(goods, metal, roster['warehouse_lead'], clock, today)
            fill_stock_journals(goods, metal, location, metal_warehouse, roster['warehouse_1'], clock, today, inventory)
        return created

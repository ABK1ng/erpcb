from django.contrib.auth.models import Group, Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.db.models import F

from custom_user.models import Position
from equipment.permissions import EQUIPMENT_PERMISSIONS, ROLE_MARKERS, ROLE_NAMES, ROLE_PERMISSIONS


class Command(BaseCommand):
    help = 'Настроить матрицу equipment для явно выбранных должностей. Без --apply выводится план.'

    def add_arguments(self, parser):
        for role, title in ROLE_NAMES.items():
            parser.add_argument(f'--{role}', type=int, required=True, metavar='ID', help=title)
        parser.add_argument('--apply', action='store_true', help='Применить показанные изменения.')

    @transaction.atomic
    def handle(self, *args, **options):
        role_ids = {role: options[role.replace('-', '_')] for role in ROLE_NAMES}
        if len(set(role_ids.values())) != len(role_ids):
            raise CommandError('Для каждой роли выберите отдельную должность.')

        groups = Group.objects.filter(position__isnull=False).order_by('pk')
        if options['apply'] and connection.vendor == 'sqlite':
            groups.update(name=F('name'))
        positions = list(Position.objects.order_by('pk').select_for_update())
        positions_by_id = {position.pk: position for position in positions}
        permissions = Permission.objects.filter(
            content_type__app_label='equipment', content_type__model='equipment',
            codename__in=dict(EQUIPMENT_PERMISSIONS),
        ).in_bulk(field_name='pk')
        by_code = {permission.codename: permission.pk for permission in permissions.values()}
        if by_code.keys() != dict(EQUIPMENT_PERMISSIONS).keys():
            raise CommandError('Разрешения equipment отсутствуют. Проверьте состояние миграций.')

        desired = {}
        for role, pk in role_ids.items():
            position = positions_by_id.get(pk)
            if position is None or position.group_id is None:
                raise CommandError(f'Должность #{pk} отсутствует или не имеет связанной группы.')
            desired[position.group_id] = {by_code[code] for code in ROLE_PERMISSIONS[role] | {ROLE_MARKERS[role]}}
            self.stdout.write(f'{ROLE_NAMES[role]} → #{pk} {position.name} (группа #{position.group_id})')

        for group in groups.select_for_update(of=('self',)):
            current = set(group.permissions.filter(pk__in=permissions).values_list('pk', flat=True))
            required = desired.get(group.pk, set())
            added, removed = required - current, current - required
            if not (added or removed):
                continue
            self.stdout.write(f'Группа #{group.pk} {group.name}')
            for prefix, ids in (('+', added), ('-', removed)):
                for code in sorted(permissions[pk].codename for pk in ids):
                    self.stdout.write(f'  {prefix} {code}')
            if options['apply']:
                group.permissions.remove(*removed)
                group.permissions.add(*added)

        self.stdout.write('Матрица применена.' if options['apply'] else 'Предпросмотр. Для записи используйте --apply.')

from datetime import date

from django.contrib.auth.models import Permission

from custom_user.models import Employment, Position
from equipment.permissions import ROLE_MARKERS, ROLE_NAMES, ROLE_PERMISSIONS


def create_position(role, **fields):
    fields.setdefault('name', ROLE_NAMES[role])
    position = Position.objects.create(**fields)
    position.group.permissions.add(*Permission.objects.filter(
        content_type__app_label='equipment', content_type__model='equipment',
        codename__in=ROLE_PERMISSIONS[role] | {ROLE_MARKERS[role]},
    ))
    return position


def hire(user, *positions):
    employment = Employment.objects.create(user=user, hire_date=date(2020, 1, 1))
    employment.positions.add(*positions)
    user.refresh_from_db()
    return employment

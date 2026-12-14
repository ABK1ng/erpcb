from contextlib import contextmanager
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.utils import timezone

from custom_user.models import Position
from equipment.access import EquipmentAccess
from equipment.models import EquipmentChangeLog
from equipment.permissions import VIEW_HISTORY


def equipment_history(*, equipment_id, actor):
    return tuple(equipment_history_query(equipment_id=equipment_id, actor=actor))


def equipment_history_query(*, equipment_id, actor):
    EquipmentAccess.for_user(actor).require(VIEW_HISTORY)
    return EquipmentChangeLog.objects.filter(equipment_id=equipment_id)


def _values(obj, fields):
    values = {field: getattr(obj, field) for field in sorted(fields)}
    return {
        key: value.isoformat() if isinstance(value, date) else str(value) if isinstance(value, Decimal) else value
        for key, value in values.items()
    }


def _log_event(version, actor, action, obj, *, old=None, new=None, comment=''):
    account = get_user_model().objects.get(pk=actor.pk)
    positions = Position.objects.filter(
        employments__user_id=actor.pk, employments__hire_date__lte=timezone.localdate(),
        employments__termination_date__isnull=True,
    ).values_list('name', flat=True).distinct()
    EquipmentChangeLog.objects.create(
        equipment_id=version.equipment_id, version=version, version_number=version.number,
        actor_id=account.pk, actor_full_name=account.get_full_name() or account.username,
        actor_position=', '.join(positions), action=action, object_type=obj._meta.model_name,
        object_id=obj.pk, object_name=str(obj)[:255], old_values=old or {}, new_values=new or {}, comment=comment,
    )


@contextmanager
def _log_position_change(version, actor, obj, fields, *, parent_field=None):
    old = _values(obj, fields) if obj.pk is not None else {}
    yield
    new = _values(obj, fields)
    if new != old:
        action = 'add' if not old else 'update'
        if old and parent_field and old[parent_field] != new[parent_field]:
            action = 'move'
        _log_event(version, actor, action, obj, old=old, new=new)


def _log_position_deletion(version, actor, obj, fields):
    _log_event(version, actor, 'delete', obj, old=_values(obj, fields))


def _composition_counts(version):
    from .validation import _operations_for_version

    return {
        'assemblies': version.assembly_units.count(),
        'parts': version.parts.count(),
        'components': version.purchased_components.count(),
        'operations': _operations_for_version(version.pk).count(),
        'excluded_rows': len(version.excel_import_exclusions),
    }

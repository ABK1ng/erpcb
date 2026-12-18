from django.urls import reverse

from equipment.access import EquipmentAccess, _current_employments
from equipment.models import EquipmentVersion
from equipment.permissions import DESIGNER, ROLE_MARKERS, VIEW_TEMPLATES
from notifications.services import notify, register_target


LEADERS = ROLE_MARKERS.keys() - {DESIGNER}


def version_targets(user, scope):
    access = EquipmentAccess.for_user(user)
    versions = EquipmentVersion.objects.filter(status__in=(
        EquipmentVersion.Status.APPROVED, EquipmentVersion.Status.ARCHIVED,
    ))
    if scope != 'approved-version' or not access.allows(VIEW_TEMPLATES):
        return versions.none()
    if access.is_superuser or access.roles & LEADERS:
        return versions
    return versions.filter(equipment__responsible_designer_id=user.pk) if DESIGNER in access.roles else versions.none()


def register():
    register_target(EquipmentVersion, version_targets)


def version_approved(version):
    recipients = set(_current_employments().filter(
        positions__group__permissions__content_type__app_label='equipment',
        positions__group__permissions__content_type__model='equipment',
        positions__group__permissions__codename__in=[ROLE_MARKERS[role] for role in LEADERS],
    ).values_list('user_id', flat=True))
    if version.equipment.responsible_designer_id:
        recipients.add(version.equipment.responsible_designer_id)
    notify(
        recipients=recipients, target=version, category='equipment', event_type='version-approved',
        access_scope='approved-version', event_key=f'equipment:version-approved:{version.pk}',
        title='Утверждена техническая версия', text=f'{version.equipment_name_snapshot}, версия {version.number}.',
        url=reverse('equipment:version_detail', args=[version.equipment_id, version.pk]),
    )

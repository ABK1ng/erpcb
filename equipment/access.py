from dataclasses import dataclass

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.utils import timezone

from custom_user.models import Employment

from .models import EquipmentVersion
from .permissions import (
    APPROVE, ARCHIVE, ASSIGN_DESIGNER, COPY_TEMPLATES, CREATE_TEMPLATES, DELETE_ALL, DELETE_OWN, DESIGNER,
    EDIT_ALL, EDIT_ASSIGNED, RETURN, ROLE_MARKERS, ROLE_PERMISSIONS, SUBMIT, VIEW_TEMPLATES,
)
from .services.exceptions import EquipmentServiceError


_STATUS = EquipmentVersion.Status
_VERSION_STATUSES = {
    EDIT_ASSIGNED: _STATUS.DRAFT,
    EDIT_ALL: _STATUS.DRAFT,
    SUBMIT: _STATUS.DRAFT,
    APPROVE: _STATUS.PENDING,
    RETURN: _STATUS.PENDING,
    DELETE_OWN: _STATUS.DRAFT,
    DELETE_ALL: _STATUS.DRAFT,
    ARCHIVE: _STATUS.APPROVED,
}


def _current_employments():
    return Employment.objects.filter(termination_date__isnull=True, hire_date__lte=timezone.localdate())


def eligible_designers():
    role_markers = Permission.objects.filter(
        content_type__app_label='equipment', content_type__model='equipment',
        codename__in=ROLE_MARKERS.values(),
    )
    designer_marker = role_markers.filter(codename=ROLE_MARKERS[DESIGNER])
    designer_groups = Group.objects.filter(permissions__in=designer_marker).exclude(
        permissions__in=role_markers.exclude(codename=ROLE_MARKERS[DESIGNER]),
    )
    employees = _current_employments().filter(positions__group__in=designer_groups).order_by().values('user_id')
    return get_user_model().objects.filter(is_active=True, pk__in=employees)


def validate_responsible_designer(user_id):
    if user_id is not None and not eligible_designers().filter(pk=user_id).exists():
        raise EquipmentServiceError({
            'responsible_designer': 'Выберите действующего сотрудника с должностью конструктора.',
        })


@dataclass(frozen=True)
class EquipmentAccess:
    user_id: int | None = None
    permissions: frozenset[str] = frozenset()
    roles: frozenset[str] = frozenset()

    @classmethod
    def for_user(cls, user):
        if not getattr(user, 'is_authenticated', False) or user.pk is None:
            return cls()
        account = get_user_model().objects.filter(pk=user.pk, is_active=True).values('is_superuser').first()
        if account is None:
            return cls()

        employments = Employment.objects.filter(user_id=user.pk)
        current = _current_employments().filter(user_id=user.pk)
        if account['is_superuser'] and not employments.exists():
            return cls(user.pk, frozenset().union(*ROLE_PERMISSIONS.values()))

        group_ids = current.order_by().values('positions__group_id')
        grants = Group.permissions.through.objects.filter(
            group_id__in=group_ids,
            permission__content_type__app_label='equipment',
            permission__content_type__model='equipment',
        ).values_list('group_id', 'permission__codename')
        direct_groups = {}
        for group_id, codename in grants:
            direct_groups.setdefault(group_id, set()).add(codename)
        roles, permissions = set(), set()
        for grants in direct_groups.values():
            group_roles = [role for role, marker in ROLE_MARKERS.items() if marker in grants]
            if len(group_roles) == 1:
                role, = group_roles
                roles.add(role)
                permissions.update(grants & ROLE_PERMISSIONS[role])
        if account['is_superuser'] and current.exists():
            permissions = frozenset().union(*ROLE_PERMISSIONS.values())
        return cls(user.pk, frozenset(permissions), frozenset(roles))

    def allows(self, permission):
        return permission in self.permissions

    def require(self, permission):
        if not self.allows(permission):
            raise PermissionDenied('Недостаточно прав для действия с оборудованием.')

    def can_edit_equipment(self, equipment):
        return self.allows(EDIT_ALL) or (
            self.allows(EDIT_ASSIGNED) and equipment.responsible_designer_id in (None, self.user_id)
        )

    def require_equipment_edit(self, equipment):
        if not self.can_edit_equipment(equipment):
            raise PermissionDenied('Недостаточно прав на редактирование этого шаблона.')

    def allows_version(self, action, version, *, check_status=True):
        if check_status and action in _VERSION_STATUSES and version.status != _VERSION_STATUSES[action]:
            return False
        if action == EDIT_ASSIGNED:
            return self.can_edit_equipment(version.equipment)
        if action in (DELETE_OWN, DELETE_ALL):
            return self.allows(DELETE_ALL) or (
                action == DELETE_OWN and self.allows(DELETE_OWN) and version.created_by_id == self.user_id
            )
        return self.allows(action)

    def require_version(self, action, version):
        if not self.allows_version(action, version):
            raise PermissionDenied('Действие недоступно для этой версии оборудования.')

    def can_create_version(self, version, *, check_status=True):
        return ((not check_status or version.status == _STATUS.APPROVED) and self.allows(COPY_TEMPLATES)
                and self.allows(VIEW_TEMPLATES) and self.can_edit_equipment(version.equipment))

    def require_excel_import(self, mode, version=None):
        if mode == 'create' and version is None:
            self.require(CREATE_TEMPLATES)
        elif mode == 'replace' and version is not None:
            self.require(VIEW_TEMPLATES)
            self.require_version(EDIT_ASSIGNED, version)
        elif mode == 'new-version' and version is not None and self.can_create_version(version):
            return
        else:
            raise PermissionDenied('Импорт недоступен для этой версии оборудования.')

    def initial_responsible(self, requested_id, *, default):
        if requested_id is default:
            return self.user_id if DESIGNER in self.roles else None
        if requested_id is not None and not (DESIGNER in self.roles and requested_id == self.user_id):
            self.require(ASSIGN_DESIGNER)
        return requested_id


def equipment_access(request):
    if not hasattr(request, '_equipment_access'):
        request._equipment_access = EquipmentAccess.for_user(request.user)
    return request._equipment_access

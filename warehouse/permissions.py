from functools import cached_property

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import F

from .models import Warehouse, WarehouseAccess, WarehouseOperation


class WarehousePermissions:
    def __init__(self, user):
        self.user = user

    @cached_property
    def _scopes(self):
        if not self.user.is_authenticated or not self.user.is_active:
            return {}
        if self.user.is_superuser:
            return dict.fromkeys(WarehouseOperation.values)

        # Право Django и склад должны принадлежать одной и той же группе должности.
        grants = WarehouseAccess.objects.filter(
            position__group__user=self.user,
            position__group__permissions__content_type__app_label='warehouse',
            position__group__permissions__content_type__model='warehouseaccess',
            position__group__permissions__codename=F('operation'),
        ).values_list('operation', 'warehouse_id')
        scopes = {}
        for operation, warehouse_id in grants:
            if warehouse_id is None:
                scopes[operation] = None
            elif scopes.get(operation, set()) is not None:
                scopes.setdefault(operation, set()).add(warehouse_id)
        return scopes

    @cached_property
    def capabilities(self):
        return {
            operation: True for operation in self._scopes
            if self.user.has_perm(f'warehouse.{operation}')
        }

    def allows(self, operation, warehouse_id=None):
        if operation not in self.capabilities:
            return False
        scope = self._scopes[operation]
        return warehouse_id is None or scope is None or warehouse_id in scope

    def require(self, operation, warehouse_id=None):
        if not self.allows(operation, warehouse_id):
            raise PermissionDenied

    def require_any(self, *operations):
        if not any(self.allows(operation) for operation in operations):
            raise PermissionDenied

    def require_selected_warehouse(self, value, *operations):
        try:
            warehouse_id = forms.IntegerField(required=False, min_value=1, max_value=2**63 - 1).clean(value)
        except ValidationError:
            return  # Ошибку формата показывает сама форма.
        if warehouse_id is not None and not any(self.allows(operation, warehouse_id) for operation in operations):
            raise PermissionDenied

    def warehouses(self, *operations):
        ids = set()
        for operation in operations:
            if operation in self.capabilities:
                scope = self._scopes[operation]
                if scope is None:
                    return Warehouse.objects.all()
                ids.update(scope)
        return Warehouse.objects.filter(pk__in=ids)

    def operation_scopes(self):
        # Админка показывает те же области доступа, которые проверяют рабочие операции.
        restricted_ids = set()
        for operation in self.capabilities:
            scope = self._scopes[operation]
            if scope is not None:
                restricted_ids.update(scope)
        names = dict(Warehouse.objects.filter(pk__in=restricted_ids).values_list('pk', 'name'))
        rows = []
        for operation in WarehouseOperation:
            if operation in self.capabilities:
                scope = self._scopes[operation]
                warehouses = None if scope is None else sorted(names[pk] for pk in scope if pk in names)
                rows.append((operation.label, warehouses))
        return rows


def warehouse_permissions(request):
    if not hasattr(request, '_warehouse_permissions'):
        request._warehouse_permissions = WarehousePermissions(request.user)
    return request._warehouse_permissions


def warehouse_permission_context(request):
    return {'warehouse_access': warehouse_permissions(request)}

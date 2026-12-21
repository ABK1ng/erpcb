from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import F

from equipment.access import EquipmentAccess
from equipment.permissions import CHIEF_DESIGNER, MANAGE_REFERENCES, MANAGING_DIRECTOR, PRODUCTION_HEAD, TECHNICAL_DIRECTOR
from warehouse.models import MaterialGradeMatch, MaterialGradeMatchChange
from warehouse.models.material_match import grade_key


_ROLES = {MANAGING_DIRECTOR, TECHNICAL_DIRECTOR, CHIEF_DESIGNER, PRODUCTION_HEAD}
_EDIT_FIELDS = {'source_grade', 'target_mark', 'source_type', 'comment'}


def can_manage_grade_matches(access):
    return access.allows(MANAGE_REFERENCES) and (access.is_superuser or bool(access.roles & _ROLES))


def require_grade_manager(actor):
    if not can_manage_grade_matches(EquipmentAccess.for_user(actor)):
        raise PermissionDenied('Недостаточно прав для управления соответствиями марок.')


def _snapshot(match):
    return {
        'source_grade': match.source_grade, 'target_mark': match.target_mark.name,
        'source_type': match.source_type.name if match.source_type_id else '',
        'comment': match.comment, 'is_active': match.is_active,
    }


@transaction.atomic
def save_grade_match(*, actor, pk=None, action='create', **fields):
    if action not in ('create', 'edit', 'archive', 'restore') or (action == 'create') != (pk is None):
        raise ValidationError('Неизвестное действие со справочником марок.')
    if fields.keys() - _EDIT_FIELDS or (fields and action in ('archive', 'restore')):
        raise ValidationError('Недоступные для изменения поля справочника марок.')
    queryset = (MaterialGradeMatch.objects.filter(pk=pk) if pk is not None else
                MaterialGradeMatch.objects.filter(source_key=grade_key(str(fields.get('source_grade') or ''))))
    if connection.vendor == 'sqlite':
        # Начинаем с записи, чтобы конкурирующие транзакции не повысили блокировку чтения одновременно.
        queryset.update(is_active=F('is_active'))
    require_grade_manager(actor)
    if pk is None:
        match = MaterialGradeMatch(created_by=actor, **fields)
        before = {}
    else:
        match = queryset.select_for_update().first()
        if match is None:
            raise ValidationError('Соответствие марки не найдено.')
        before = _snapshot(match)
        if action in ('archive', 'restore'):
            match.is_active = action == 'restore'
        else:
            for name, value in fields.items():
                setattr(match, name, value)
    match.full_clean()
    try:
        with transaction.atomic():
            match.save()
    except IntegrityError:
        if MaterialGradeMatch.objects.filter(source_key=match.source_key, is_active=True).exclude(pk=pk).exists():
            raise ValidationError({'source_grade': 'Для исходной марки уже есть действующее соответствие.'})
        raise
    after = _snapshot(match)
    if before != after:
        MaterialGradeMatchChange.objects.create(
            match=match, actor=actor, actor_name=actor.get_full_name() or actor.get_username(),
            action=action, before=before, after=after,
        )
    return match


def remember_grade_match(*, actor, source_grade, target_mark, source_type=None):
    require_grade_manager(actor)
    current = MaterialGradeMatch.objects.filter(source_key=grade_key(source_grade), is_active=True).first()
    if current and current.target_mark_id == target_mark.pk and current.source_type_id == getattr(source_type, 'pk', None):
        return current
    return save_grade_match(actor=actor, source_grade=source_grade, target_mark=target_mark, source_type=source_type)

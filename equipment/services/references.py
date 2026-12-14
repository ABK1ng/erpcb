from django.db import IntegrityError, connection, transaction
from django.db.models import F

from equipment.access import EquipmentAccess
from equipment.models import EquipmentCategory, ProductionArea
from equipment.permissions import MANAGE_REFERENCES

from .exceptions import EquipmentServiceError
from .validation import _locked_reference


@transaction.atomic
def save_reference(model, *, actor, pk=None, **fields):
    """Создать, изменить, архивировать или восстановить запись справочника."""
    allowed = {'name', 'description', 'is_active', 'icon'}
    if model is ProductionArea:
        allowed.add('display_order')
        if pk is None:
            allowed.add('code')
    elif model is not EquipmentCategory:
        raise ValueError('Неизвестный справочник оборудования.')
    if fields.keys() - allowed:
        raise EquipmentServiceError('Переданы недоступные для изменения поля справочника.')

    if pk is None:
        if connection.vendor == 'sqlite':
            # Захватываем блокировку записи до чтения прав и проверки уникальности.
            model.objects.filter(pk=0).update(is_active=F('is_active'))
        entry = model()
    else:
        entry = _locked_reference(model.objects.filter(pk=pk), 'is_active')
    EquipmentAccess.for_user(actor).require(MANAGE_REFERENCES)
    if entry is None:
        raise EquipmentServiceError('Запись справочника не найдена.')
    for field, value in fields.items():
        setattr(entry, field, value.strip() if isinstance(value, str) else value)
    unique_field, duplicate_error = (
        ('name', 'Категория с таким наименованием уже существует.') if model is EquipmentCategory
        else ('code', 'Участок с таким кодом уже существует.')
    )
    entry.full_clean(validate_unique=False)
    duplicate = model.objects.filter(**{unique_field: getattr(entry, unique_field)}).exclude(pk=entry.pk)
    if duplicate.exists():
        raise EquipmentServiceError({unique_field: duplicate_error})
    try:
        with transaction.atomic():
            entry.save()
    except IntegrityError as exc:
        if duplicate.exists():
            raise EquipmentServiceError({unique_field: duplicate_error}) from exc
        raise
    return entry

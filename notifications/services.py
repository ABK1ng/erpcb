from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from .models import Notification


_target_policies = {}


def register_target(model, policy):
    """policy(user, scope) возвращает QuerySet доступных объектов указанной модели."""
    _target_policies[model] = policy


def _allowed(user, content_type, scope):
    policy = _target_policies.get(content_type.model_class())
    return policy(user, scope) if policy is not None else None


def visible_notifications(user):
    owned = Notification.objects.filter(recipient_id=user.pk)
    scope_filter = Q(pk__in=[])
    for type_id, scope in owned.order_by().values_list('content_type', 'access_scope').distinct():
        content_type = ContentType.objects.get_for_id(type_id)
        targets = _allowed(user, content_type, scope)
        if targets is not None:
            scope_filter |= Q(content_type_id=type_id, access_scope=scope, object_id__in=targets.values('pk'))
    return owned.filter(scope_filter)


@transaction.atomic
def notify(*, recipients, target, category, event_type, event_key, title, url, text='', access_scope='view'):
    """Записывает событие в текущей транзакции. recipients — ID пользователей."""
    parts = urlsplit(url)
    if (not url.startswith('/') or url.startswith('//') or '\\' in url or parts.scheme or parts.netloc
            or any(ord(char) < 32 for char in url)):
        raise ValidationError('Укажите внутреннюю ссылку ERP.')
    content_type = ContentType.objects.get_for_model(target)
    if target.pk is None or type(target) not in _target_policies:
        raise ValidationError('Укажите сохранённый объект с политикой доступа.')
    prototype = Notification(content_type=content_type, object_id=target.pk, category=category,
                             event_type=event_type, event_key=event_key, title=title, text=text,
                             url=url, access_scope=access_scope)
    prototype.clean_fields(exclude=['recipient', 'created_at'])
    created = 0
    for user in get_user_model().objects.filter(pk__in=set(recipients), is_active=True).order_by('pk'):
        targets = _allowed(user, content_type, access_scope)
        if targets is not None and targets.filter(pk=target.pk).exists():
            _, added = Notification.objects.get_or_create(
                recipient=user, event_key=event_key,
                defaults={field: getattr(prototype, field) for field in (
                    'content_type', 'object_id', 'category', 'event_type', 'title', 'text', 'url', 'access_scope',
                )},
            )
            created += added
    return created

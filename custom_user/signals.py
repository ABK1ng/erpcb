from django.contrib.auth.models import Group
from django.db import transaction
from django.db.models.signals import m2m_changed, post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils import timezone

from .models import Employment, Position, User


def sync_user_employment(user_id, using, *, sync_active=True):
    with transaction.atomic(using=using):
        # Сериализуем пересчёты доступа одного пользователя.
        users = User.objects.using(using)
        user = users.select_for_update(no_key=True).filter(pk=user_id, is_superuser=False).first()
        if user is None:
            return

        employment = user.current_employment
        desired_groups = set()
        if employment:
            for position in employment.positions.all():
                desired_groups.update(
                    ancestor.group_id for ancestor in position.get_ancestors() if ancestor.group_id
                )

        # Ручные группы, которые не связаны с должностями, сохраняются.
        current_groups = set(user.groups.filter(position__isnull=False).values_list("pk", flat=True))
        if removed := current_groups - desired_groups:
            user.groups.remove(*removed)
        if added := desired_groups - current_groups:
            user.groups.add(*added)

        is_active = employment is not None
        if sync_active and user.is_active != is_active:
            users.filter(pk=user_id).update(is_active=is_active, updated_at=timezone.now())


def open_employment_user_ids(position_ids, using):
    return set(
        Employment.objects.using(using)
        .filter(positions__in=position_ids, termination_date__isnull=True)
        .values_list("user_id", flat=True)
    )


@receiver(post_save, sender=Position)
def sync_position_group(sender, instance, raw, using, **kwargs):
    if raw:
        return
    positions = sender.objects.using(using)
    position = positions.get(pk=instance.pk)
    groups = Group.objects.using(using)
    if position.group_id is None:
        # Чужая одноимённая группа не должна стать источником прав должности.
        group = groups.create(name=position.name)
        positions.filter(pk=position.pk).update(group=group)
    else:
        group = groups.get(pk=position.group_id)
        if group.name != position.name:
            group.name = position.name
            group.save(using=using, update_fields=["name"])
    instance.group = group

    # Смена родителя влияет на сотрудников всего поддерева.
    descendants = {position.pk}
    pending = descendants.copy()
    while pending:
        pending = set(positions.filter(parent_id__in=pending).values_list("pk", flat=True)) - descendants
        descendants.update(pending)
    for user_id in sorted(open_employment_user_ids(descendants, using)):
        sync_user_employment(user_id, using, sync_active=False)


@receiver(pre_delete, sender=Position)
def remember_deleted_position_users(sender, instance, using, **kwargs):
    instance._affected_users = open_employment_user_ids([instance.pk], using)


@receiver(post_delete, sender=Position)
def remove_position_group(sender, instance, using, **kwargs):
    if instance.group_id:
        Group.objects.using(using).filter(pk=instance.group_id).delete()
    for user_id in sorted(instance._affected_users):
        sync_user_employment(user_id, using, sync_active=False)


@receiver(pre_save, sender=Employment)
def remember_previous_employment_user(sender, instance, raw, using, **kwargs):
    if not raw:
        instance._previous_user_id = (
            sender.objects.using(using).select_for_update()
            .filter(pk=instance.pk).values_list("user_id", flat=True).first()
            if instance.pk is not None else None
        )


@receiver(post_save, sender=Employment)
def sync_saved_employment(sender, instance, raw, using, update_fields, **kwargs):
    if raw:
        return
    previous_user_id = instance._previous_user_id
    user_ids = {previous_user_id} if previous_user_id is not None else set()
    if update_fields is None or {"user", "user_id"} & update_fields:
        user_ids.add(instance.user_id)
    for user_id in sorted(user_ids):
        sync_user_employment(user_id, using)


@receiver(post_delete, sender=Employment)
def sync_deleted_employment(sender, instance, using, **kwargs):
    sync_user_employment(instance.user_id, using)


@receiver(m2m_changed, sender=Employment.positions.through)
def sync_employment_positions(sender, instance, action, reverse, pk_set, using, **kwargs):
    employments = Employment.objects.using(using)
    if reverse and action == "pre_clear":
        # После clear() исходные связи уже недоступны.
        instance._affected_users = set(
            employments.filter(positions=instance).values_list("user_id", flat=True)
        )
    if action not in {"post_add", "post_remove", "post_clear"}:
        return

    if not reverse:
        user_id = (
            employments.filter(pk=instance.pk)
            .values_list("user_id", flat=True).first()
        )
        user_ids = {user_id} if user_id is not None else set()
    elif action == "post_clear":
        user_ids = instance._affected_users
        del instance._affected_users
    else:
        user_ids = set(
            employments.filter(pk__in=pk_set).values_list("user_id", flat=True)
        )
    for user_id in sorted(user_ids):
        sync_user_employment(user_id, using)


@receiver(post_save, sender=User)
def sync_new_user(sender, instance, created, raw, using, **kwargs):
    if created and not raw and not instance.is_superuser:
        sync_user_employment(instance.pk, using)
        instance.refresh_from_db(using=using, fields=["is_active", "updated_at"])

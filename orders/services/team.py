"""Команда и назначения. Все изменения сериализуются по редакции заказа."""
from contextlib import nullcontext

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from equipment.models import ProductionArea
from custom_user.models import Position
from orders.models import AreaPosition, OrderMember, OrderOperation, TaskAssignment, WorkInterval, WorkTask

from .access import OrderAccess, active_employments, internal_links, internal_remaining
from .chats import sync_order_chat_members
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError


AUTO_AREAS = ('preparation', 'laser_cutting', 'tube_cutting', 'bending')


def _required(order_id):
    return OrderOperation.objects.filter(position__order_id=order_id).exclude(
        area__code='outsourcing',
    ).values('area_id')


def _skills(order_id, *, automatic=False):
    links = internal_links().filter(area_id__in=_required(order_id))
    if automatic:
        links = links.filter(area__code__in=AUTO_AREAS)
    return active_employments().filter(positions__area_links__in=links)


def employee_area_pairs(user_ids):
    return set(active_employments().filter(
        user_id__in=user_ids, positions__area_links__in=internal_links(),
    ).values_list('user_id', 'positions__area_links__area_id'))


def _current(order_id):
    return OrderMember.objects.filter(order_id=order_id, joined_at__lte=timezone.now(), left_at=None)


def team_members(*, actor, order_id):
    OrderAccess.for_user(actor).require('team', order_id)
    return _current(order_id).select_related('user')


def team_history(*, actor, order_id):
    OrderAccess.for_user(actor).require('team', order_id)
    return OrderMember.objects.filter(order_id=order_id).select_related('user')


@concurrency_errors
@transaction.atomic
def configure_area_position(*, actor, area_id, position_id, enabled):
    OrderAccess.for_user(actor).require('manage_area_positions')
    if not Position.objects.select_for_update().filter(pk=position_id).exists():
        raise OrderServiceError('Должность не найдена.')
    links = AreaPosition.objects.filter(area_id=area_id, position_id=position_id)
    if not enabled:
        links.delete()
        return
    if not ProductionArea.objects.filter(pk=area_id, is_active=True).exclude(code='outsourcing').exists():
        raise OrderServiceError('Выберите действующий внутренний участок.')
    AreaPosition.objects.get_or_create(area_id=area_id, position_id=position_id)


def member_areas(*, actor, order_id, member_id):
    member = team_members(actor=actor, order_id=order_id).filter(pk=member_id)
    skills = _skills(order_id).filter(user_id__in=member.values('user_id'))
    return ProductionArea.objects.filter(pk__in=skills.values('positions__area_links__area_id'))


def _candidates(order_id, *, automatic=False):
    skills = _skills(order_id, automatic=automatic)
    existing = OrderMember.objects.filter(order_id=order_id)
    # Не восстанавливать исключённых при повторной генерации.
    if not automatic:
        existing = existing.filter(left_at=None)
    return get_user_model().objects.filter(pk__in=skills.values('user_id')).exclude(
        pk__in=existing.values('user_id'),
    )


def available_employees(*, actor, order_id):
    OrderAccess.for_user(actor).require('manage_team', order_id)
    return _candidates(order_id)


def _ids(values):
    if isinstance(values, int):
        values = [values]
    if not isinstance(values, (list, tuple, set, frozenset)) or not values or any(
        type(pk) is not int or pk <= 0 for pk in values
    ):
        raise OrderServiceError('Укажите идентификаторы объектов.')
    return set(values)


@concurrency_errors
@transaction.atomic
def add_members(*, order_id, expected_revision, actor, user_ids):
    from .notifications import track_work

    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_team', order)
    ids = _ids(user_ids)
    if _candidates(order_id).filter(pk__in=ids).count() != len(ids):
        raise OrderServiceError('Сотрудник уже в команде или недоступен для добавления.')
    with track_work(order):
        for pk in sorted(ids):
            order.members.create(user_id=pk)
    sync_order_chat_members(order)
    event(order, actor, 'members_added', {}, {'users': sorted(ids)})
    return order


def _members(order_id, member_ids, access):
    ids = _ids(member_ids)
    access.require_related(order_id, OrderMember, *ids)
    members = list(_current(order_id).filter(pk__in=ids))
    if len(members) != len(ids):
        raise OrderServiceError('Проверьте период участия в команде.')
    return members


@concurrency_errors
@transaction.atomic
def remove_members(*, order_id, expected_revision, actor, member_ids):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_team', order)
    members = _members(order_id, member_ids, access)
    assignments = TaskAssignment.objects.filter(member__in=members)
    if WorkInterval.objects.filter(assignment__in=assignments, end=None).exists():
        raise OrderServiceError('У сотрудника есть открытый рабочий интервал.')
    if assignments.filter(enabled=True).exclude(task__status=WorkTask.Status.COMPLETED).exists():
        raise OrderServiceError('У сотрудника есть незавершённое назначение.')
    now = timezone.now()
    for member in members:
        member.left_at = now
        member.save(update_fields=['left_at'])
    sync_order_chat_members(order)
    event(order, actor, 'members_removed', {'members': [m.pk for m in members]}, {})
    return order


@concurrency_errors
@transaction.atomic
def assign_tasks(*, order_id, expected_revision, actor, task_ids, member_ids):
    """Каждый выбранный участник назначается на каждое выбранное задание."""
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_tasks', order)
    members = _members(order_id, member_ids, access)
    tasks = _assignable(order, access, task_ids)
    _assign(order, actor, tasks, members)
    return order


def _assignable(order, access, task_ids):
    ids = _ids(task_ids)
    access.require_related(order.pk, WorkTask, *ids)
    tasks = list(
        order.tasks.filter(pk__in=ids).filter(pk__in=internal_remaining().values('task_id'))
        .exclude(status=WorkTask.Status.COMPLETED)
    )
    if len(tasks) != len(ids):
        raise OrderServiceError('Выберите незавершённые внутренние задания.')
    return tasks


@concurrency_errors
@transaction.atomic
def set_task_queue(*, actor, order_id, expected_revision, task_ids, shared, member_ids=()):
    from .notifications import track_work

    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_tasks', order)
    tasks = _assignable(order, access, task_ids)
    assignments = TaskAssignment.objects.filter(task__in=tasks)
    with track_work(order) if shared else nullcontext():
        if shared:
            if member_ids or any(task.is_rework for task in tasks):
                raise OrderServiceError('Общая очередь доступна для основных заданий без списка исполнителей.')
        else:
            members = _members(order_id, member_ids, access)
            others = assignments.exclude(member__in=members)
            if WorkInterval.objects.filter(assignment__in=others, end=None).exists():
                raise OrderServiceError('Сначала остановите работу исключаемых исполнителей.')
            _assign(order, actor, tasks, members, preserve_existing=True)
            others.update(enabled=False)
        order.tasks.filter(pk__in=[task.pk for task in tasks]).update(shared_queue=shared)
    event(order, actor, 'task_queue_changed', {}, {
        'tasks': [task.pk for task in tasks], 'shared': shared, 'members': list(member_ids),
    })
    return order


def _assign(order, actor, tasks, members, *, preserve_existing=False):
    from .notifications import publish

    ids = {task.pk for task in tasks}
    existing = TaskAssignment.objects.filter(task_id__in=ids, member__in=members)
    if not preserve_existing and existing.filter(enabled=True).exists():
        raise OrderServiceError('Исполнитель уже назначен.')
    pairs = employee_area_pairs([member.user_id for member in members])
    if any((m.user_id, t.area_id) not in pairs for m in members for t in tasks):
        raise OrderServiceError('Исполнитель не работает на участке задания.')
    added = {}
    for task in tasks:
        for member in members:
            assignment, created = TaskAssignment.objects.get_or_create(task=task, member=member)
            if not created:
                if assignment.enabled:
                    continue
                assignment.enabled = True
                assignment.save(update_fields=['enabled'])
            added[member.user_id] = added.get(member.user_id, 0) + 1
    record = event(order, actor, 'tasks_assigned', {}, {'tasks': sorted(ids), 'members': [m.pk for m in members]})
    for user_id, count in added.items():
        publish(order, 'tasks-assigned', f'event:{record.pk}', [user_id], f'Новых назначений: {count}.')

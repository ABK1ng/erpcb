"""Первичное заполнение и восстановление пропусков по снимку заказа."""
from django.db import transaction

from orders.models import OrderOperation, OrderPosition, TaskItem, WorkTask

from .access import OrderAccess
from .chats import sync_order_chat_members
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .team import _candidates


def _generate(order):
    """Только внутри транзакции создания или под блокировкой заказа."""
    users = list(_candidates(order.pk, automatic=True).values_list('pk', flat=True))
    for pk in users:
        order.members.create(user_id=pk, automatic=True)

    tasks = {(t.assembly_id, t.area_id): t for t in order.tasks.filter(is_rework=False)}
    missing = OrderOperation.objects.filter(
        position__order=order, taskitem__isnull=True, external_processing__isnull=True,
    ).exclude(area__code='outsourcing').select_related('position')
    items = 0
    for operation in missing:
        position = operation.position
        assembly_id = position.pk if position.kind == OrderPosition.Kind.ASSEMBLY else position.parent_id
        key = (assembly_id, operation.area_id)
        if key not in tasks:
            tasks[key] = order.tasks.create(assembly_id=assembly_id, area_id=operation.area_id)
        task = tasks[key]
        if task.status != WorkTask.Status.PENDING or task.permission != WorkTask.Permission.BLOCKED:
            raise OrderServiceError('Нельзя дополнять уже разрешённое или начатое задание.')
        TaskItem.objects.create(task=task, operation=operation, planned_quantity=operation.planned_quantity)
        items += 1
    return users, items


@concurrency_errors
@transaction.atomic
def generate_order_work(*, actor, order_id, expected_revision):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('manage_team', order)
    access.require_locked('manage_tasks', order)
    from .notifications import track_work

    with track_work(order):
        users, items = _generate(order)
    if users:
        sync_order_chat_members(order)
    if users or items:
        event(order, actor, 'work_generated', {}, {'users': users, 'items': items})
    else:
        # Отменяем только увеличение редакции в текущем atomic.
        transaction.set_rollback(True)
        order.revision = expected_revision
    return order

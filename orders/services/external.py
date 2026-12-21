"""Передача целых операций снимка. Отсутствие записи означает собственное производство."""
from django.db import transaction
from django.utils import timezone

from orders.models import ExternalProcessing, OrderOperation, ProductionOrder, TaskItem, WorkTask

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .lifecycle import _start_production
from .results import update_task_status
from .team import _ids


Status = ExternalProcessing.Status


def external_items(order, target):
    items = TaskItem.objects.filter(
        task__order=order, task__is_rework=False, operation__position__order=order,
        operation__area__code__in=('turning', 'milling'), completed_quantity=0, results__isnull=True,
    ).exclude(task__status=WorkTask.Status.COMPLETED)
    if target == Status.PLANNED:
        # До выбора время группы нельзя приписать конкретным операциям.
        return items.filter(operation__external_processing=None, task__status=WorkTask.Status.PENDING).exclude(
            task__assignments__intervals__isnull=False,
        )
    previous = Status.PLANNED if target == Status.SENT else Status.SENT
    return items.filter(operation__external_processing__status=previous)


@concurrency_errors
@transaction.atomic
def _change(*, actor, order_id, expected_revision, operation_ids, all_eligible, target):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('external_processing', order)
    if type(all_eligible) is not bool or all_eligible != (operation_ids is None):
        raise OrderServiceError('Выберите операции или укажите передачу всех подходящих позиций.')
    items = external_items(order, target)
    if not all_eligible:
        ids = _ids(operation_ids)
        access.require_related(order_id, OrderOperation, *ids)
        items = items.filter(operation_id__in=ids)
    # lock_order сериализует выбор с таймером, сдачей и другими переходами.
    rows = list(items.select_related('task', 'operation__position', 'operation__area',
                                     'operation__external_processing').order_by('pk'))
    if not rows or (not all_eligible and len(rows) != len(ids)):
        raise OrderServiceError('Проверьте участок, состояние передачи и историю внутреннего выполнения.')
    now = timezone.now()
    if target == Status.SENT:
        _start_production(order, now, actor)
    if target == Status.RETURNED and order.status != ProductionOrder.Status.PRODUCTION:
        raise OrderServiceError('Возврат возможен только в производстве.')
    from .notifications import track_work

    with track_work(order, readiness_changes=True):
        tasks = {}
        for item in rows:
            item.check_links()
            if target == Status.PLANNED:
                processing = ExternalProcessing.objects.create(operation=item.operation)
                previous = 'internal'
            else:
                processing = item.operation.external_processing
                previous = processing.status
                processing.status = target
                if target == Status.SENT:
                    processing.sent_by, processing.sent_at = actor, now
                else:
                    processing.returned_by, processing.returned_at = actor, now
                    item.completed_quantity = item.planned_quantity
                    item.save(update_fields=['completed_quantity'])
                    tasks[item.task_id] = item.task
                processing.save()
            event(order, actor, 'external_processing', {'status': previous}, {
                'operation': item.operation_id, 'processing': processing.pk, 'status': target,
                'quantity': item.planned_quantity,
            })
        for task in tasks.values():
            update_task_status(order, actor, task)
    return order


def plan_external(*, actor, order_id, expected_revision, operation_ids=None, all_eligible=False):
    return _change(actor=actor, order_id=order_id, expected_revision=expected_revision,
                   operation_ids=operation_ids, all_eligible=all_eligible, target=Status.PLANNED)


def send_external(*, actor, order_id, expected_revision, operation_ids=None, all_eligible=False):
    return _change(actor=actor, order_id=order_id, expected_revision=expected_revision,
                   operation_ids=operation_ids, all_eligible=all_eligible, target=Status.SENT)


def return_external(*, actor, order_id, expected_revision, operation_ids=None, all_eligible=False):
    return _change(actor=actor, order_id=order_id, expected_revision=expected_revision,
                   operation_ids=operation_ids, all_eligible=all_eligible, target=Status.RETURNED)

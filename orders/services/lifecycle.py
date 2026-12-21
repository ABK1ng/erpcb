from django.core.exceptions import PermissionDenied
from django.db import models, transaction
from django.utils import timezone

from orders.models import ExternalProcessing, ProductionOrder
from .access import OrderAccess
from .common import concurrency_errors, event, lock_order, values
from .exceptions import IntegrationRequired, OrderServiceError


S = ProductionOrder.Status
TRANSITIONS = {
    S.PREPARATION: frozenset({S.RELEASED}),
    S.RELEASED: frozenset({S.PRODUCTION}),
    S.PRODUCTION: frozenset({S.INSPECTION}),
    S.INSPECTION: frozenset({S.PRODUCTION, S.ACCEPTED}),
    S.ACCEPTED: frozenset({S.STORED}),
    S.STORED: frozenset({S.SHIPPED}),
    S.SHIPPED: frozenset(),
}


def _require_integration(order, target, access):
    if target == S.PRODUCTION and order.status == S.RELEASED:
        # Публичного ручного запуска нет даже у директора.
        access.require('view', order.pk)
    else:
        action = {
            S.RELEASED: 'release', S.INSPECTION: 'submit_inspection', S.PRODUCTION: 'return_to_production',
            S.ACCEPTED: 'accept', S.STORED: 'receive', S.SHIPPED: 'ship',
        }[target]
        access.require_locked(action, order)
    if target != S.RELEASED:
        raise IntegrationRequired('Выполните специализированную команду производства, ОТК или склада.')


@concurrency_errors
@transaction.atomic
def transition_order(*, order_id, target, expected_revision, actor):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    if target not in TRANSITIONS.get(order.status, ()):
        access.require('view', order_id)
        raise OrderServiceError('Недопустимый переход состояния заказа.')
    _require_integration(order, target, access)
    from .notifications import track_work

    with track_work(order):
        return _transition_locked(order, actor, target, released_at=timezone.now(), released_by_id=actor.pk)


def _transition_locked(order, actor, target, **fields):
    """Переход после предметных проверок в команде, владеющей блокировкой заказа."""
    if target not in TRANSITIONS.get(order.status, ()):
        raise OrderServiceError('Недопустимый переход состояния заказа.')
    before = values(order, ('status', *fields))
    before['revision'] = order.revision - 1
    models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk), status=target, **fields)
    for field, value in fields.items():
        setattr(order, field, value)
    order.status = target
    event(order, actor, 'transition', before, values(order, ('status', *fields, 'revision')))
    return order


def release_order(*, order_id, expected_revision, actor):
    return transition_order(order_id=order_id, target=S.RELEASED,
                            expected_revision=expected_revision, actor=actor)


def production_started_from_task(*, order_id, task_id, expected_revision, actor):
    """Совместимая точка входа. Переход возможен только вместе со стартом."""
    from .execution import start_task

    access = OrderAccess.for_user(actor)
    if type(task_id) is not int or not access._work_candidates(order_id).filter(pk=task_id).exists():
        raise PermissionDenied('Задание недоступно.')
    return start_task(order_id=order_id, task_id=task_id, expected_revision=expected_revision, actor=actor)


def _start_production(order, started_at, actor):
    """Внутри команды старта под уже полученной блокировкой заказа."""
    if order.status == S.PRODUCTION:
        return
    if order.status != S.RELEASED or not order.released_at or not order.released_by_id:
        raise OrderServiceError('Производство заказа не разрешено.')
    _transition_locked(order, actor, S.PRODUCTION, started_at=started_at)


def production_started_from_external_processing(*, order_id, processing_id, expected_revision, actor):
    """Передача одной выбранной операции вместе с запуском производства."""
    from .external import send_external

    access = OrderAccess.for_user(actor)
    access.require('external_processing', order_id)
    access.require_related(order_id, ExternalProcessing, processing_id)
    operation_id = ExternalProcessing.objects.get(pk=processing_id).operation_id
    return send_external(actor=actor, order_id=order_id, expected_revision=expected_revision,
                         operation_ids=operation_id)

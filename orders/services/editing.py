from django.db import models, transaction

from orders.models import ProductionOrder
from .access import OrderAccess
from .common import concurrency_errors, event, lock_order, values
from .exceptions import OrderServiceError


EDITABLE_FIELDS = frozenset({'customer', 'planned_shipping', 'notes'})


def _write_details(order, actor, expected_revision, changes, action, reason=''):
    before = values(order, changes)
    before['revision'] = expected_revision
    for field, value in changes.items():
        setattr(order, field, value)
    # revision уже увеличена под блокировкой; status и исходные связи не менялись.
    order.full_clean()
    normalized = {field: getattr(order, field) for field in changes}
    models.QuerySet.update(ProductionOrder.objects.filter(pk=order.pk, revision=order.revision), **normalized)
    after = values(order, changes)
    after.update(revision=order.revision, reason=reason)
    event(order, actor, action, before, after)
    return order


@concurrency_errors
@transaction.atomic
def edit_order(*, order_id, expected_revision, actor, changes):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('edit', order)
    if not isinstance(changes, dict) or not changes or set(changes) - EDITABLE_FIELDS:
        raise OrderServiceError('Можно изменять только заказчика, план отгрузки и примечание.')
    return _write_details(order, actor, expected_revision, changes, 'details_changed')


@concurrency_errors
@transaction.atomic
def convert_to_stock(*, order_id, expected_revision, actor, reason):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('convert_to_stock', order)
    if not isinstance(reason, str) or not reason.strip():
        raise OrderServiceError('Укажите причину перевода на склад.')
    # Исходный заказчик остаётся в created и в истории последующих изменений.
    return _write_details(order, actor, expected_revision,
                          {'purpose': ProductionOrder.Purpose.STOCK, 'customer': ''},
                          'converted_to_stock', reason.strip())

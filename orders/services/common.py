from datetime import date
from decimal import Decimal
from functools import wraps

from django.db import OperationalError, models

from orders.models import OrderEvent, ProductionOrder
from .exceptions import OrderConflict, OrderServiceError


def concurrency_errors(command):
    @wraps(command)
    def wrapped(*args, **kwargs):
        try:
            return command(*args, **kwargs)
        except OperationalError as exc:
            if 'locked' in str(exc).lower() or 'deadlock' in str(exc).lower():
                raise OrderConflict('Заказ занят другим запросом. Обновите данные и повторите действие.') from exc
            raise
    return wrapped


def lock_order(order_id, expected_revision, access):
    if type(expected_revision) is not int or expected_revision < 1:
        raise OrderServiceError('Укажите положительную целочисленную редакцию заказа.')
    query = ProductionOrder.objects.filter(pk=order_id, revision=expected_revision)
    # Первая операция — условная запись: работает и при отсутствии FOR UPDATE в SQLite.
    if models.QuerySet.update(query, revision=models.F('revision') + 1) != 1:
        # Для недоступного заказа не различать устаревшую и верную редакции.
        access.require('view', order_id)
        raise OrderConflict('Заказ изменён или отсутствует. Обновите данные.')
    return ProductionOrder.objects.select_for_update().get(pk=order_id)


def values(order, fields):
    result = {field: getattr(order, field) for field in fields}
    return {key: value.isoformat() if isinstance(value, date) else
            str(value) if isinstance(value, Decimal) else value for key, value in result.items()}


def event(order, actor, action, before, after):
    from .notifications import publish_order_event

    record = OrderEvent.objects.create(order=order, author=actor, action=action, before=before, after=after)
    publish_order_event(record, order)
    return record

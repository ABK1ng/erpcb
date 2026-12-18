"""Изменение сроков заказа и его производственных этапов."""
from datetime import date

from django.db import transaction

from equipment.models import ProductionArea
from orders.models import OrderOperation, OrderPosition, PlanStage, WorkTask

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order, values
from .exceptions import OrderServiceError


PLAN_FIELDS = ('planned_start', 'planned_end')
PLAN_ACTION = 'production_plan_changed'
ORDER_TARGET = ('order', 'Производственный заказ')


def outside_order(start, end, order_start, order_end):
    return any(
        day and ((order_start and day < order_start) or (order_end and day > order_end))
        for day in (start, end)
    )


def target_options(order_id):
    """Этапы определены техническим снимком и заданиями, в том числе у старых заказов."""
    tasks = WorkTask.objects.filter(order_id=order_id)
    operations = OrderOperation.objects.filter(position__order_id=order_id)
    areas = ProductionArea.objects.filter(pk__in=tasks.values('area_id').union(operations.values('area_id')))
    assemblies = OrderPosition.objects.filter(order_id=order_id, kind=OrderPosition.Kind.ASSEMBLY)
    return [
        ORDER_TARGET,
        *((f'area:{pk}', f'Участок · {name}') for pk, name in areas.values_list('pk', 'name')),
        *((f'assembly:{pk}', f'Узел · {name}') for pk, name in assemblies.values_list('pk', 'name')),
        *((f'task:{pk}', f'Задание № {pk} · {area} · {assembly or "Оборудование"}')
          for pk, area, assembly in tasks.values_list('pk', 'area__name', 'assembly__name')),
        *((f'operation:{pk}', f'Операция № {pk} · {name} · {area}')
          for pk, name, area in operations.values_list('pk', 'position__name', 'area_name')),
    ]


@concurrency_errors
@transaction.atomic
def change_plan(*, actor, order_id, expected_revision, targets, planned_start, planned_end):
    access = OrderAccess.for_user(actor)
    access.require('view', order_id)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('plan', order)
    if any(value is not None and type(value) is not date for value in (planned_start, planned_end)):
        raise OrderServiceError('Укажите даты начала и окончания.')
    if planned_start and planned_end and planned_start > planned_end:
        raise OrderServiceError('Окончание не может быть раньше начала.')
    if not isinstance(targets, (list, tuple)) or not targets or any(type(key) is not str for key in targets):
        raise OrderServiceError('Выберите этапы планирования.')
    keys = set(targets)
    labels = dict([ORDER_TARGET] if keys == {'order'} else target_options(order.pk))
    if keys - labels.keys():
        raise OrderServiceError('Выберите этапы этого заказа.')
    changed = False
    for key in sorted(keys):
        kind, _, pk = key.partition(':')
        if kind == 'order':
            record = order
        else:
            lookup = {f'{kind}_id': int(pk)}
            record = order.stages.filter(**lookup).first() or PlanStage(order=order, **lookup)
        before = values(record, PLAN_FIELDS)
        record.planned_start, record.planned_end = planned_start, planned_end
        after = values(record, PLAN_FIELDS)
        if before == after:
            continue
        record.save(update_fields=PLAN_FIELDS if record.pk else None)
        event(order, actor, PLAN_ACTION, before, {'target': key, 'label': labels[key], **after})
        changed = True
    if not changed:
        transaction.set_rollback(True)
        order.revision = expected_revision
    return order


@concurrency_errors
@transaction.atomic
def change_orders_plan(*, actor, revisions, planned_start, planned_end):
    if not revisions:
        raise OrderServiceError('Выберите заказы.')
    for order_id, revision in sorted(revisions.items()):
        change_plan(actor=actor, order_id=order_id, expected_revision=revision, targets=['order'],
                    planned_start=planned_start, planned_end=planned_end)

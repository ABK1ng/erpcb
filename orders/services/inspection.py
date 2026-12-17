"""Финальная приёмка оборудования и проверка устранения замечаний."""
from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from orders.models import (
    ChecklistItem, Inspection, InspectionResolution, InspectionResult, OrderPosition,
    ProductionOrder, WorkInterval, WorkTask,
)

from .access import OrderAccess
from .common import concurrency_errors, event, lock_order
from .exceptions import OrderServiceError
from .lifecycle import _transition_locked
from .readiness import _load_readiness
from .team import _ids


Status = ProductionOrder.Status
Decision = Inspection.Status
Verdict = InspectionResult.Verdict


def inspection_checklist(*, actor):
    access = OrderAccess.for_user(actor)
    if not access.allows('manage_checklist'):
        access.require('inspection')
    return ChecklistItem.objects.order_by('display_order', 'pk')


@concurrency_errors
@transaction.atomic
def save_checklist_item(*, actor, text, display_order=0, required=True, active=True, item_id=None):
    OrderAccess.for_user(actor).require('manage_checklist')
    if (not isinstance(text, str) or not text.strip() or type(display_order) is not int
            or not 0 <= display_order <= 2147483647 or type(required) is not bool or type(active) is not bool):
        raise OrderServiceError('Укажите текст, порядок, обязательность и активность пункта проверки.')
    fields = dict(text=text.strip(), display_order=display_order, required=required, active=active)
    if item_id is None:
        return ChecklistItem.objects.create(**fields)
    if type(item_id) is not int or not ChecklistItem.objects.filter(pk=item_id).update(**fields):
        raise OrderServiceError('Пункт проверки не найден.')
    return ChecklistItem.objects.get(pk=item_id)


def order_inspections(*, actor, order_id):
    OrderAccess.for_user(actor).require('inspection', order_id)
    return Inspection.objects.filter(order_id=order_id).prefetch_related('results', 'resolutions').order_by('number')


def _unfinished_work(order):
    return (order.tasks.exclude(status=WorkTask.Status.COMPLETED).exists()
            or WorkInterval.objects.filter(assignment__task__order=order, end=None).exists())


def _inspection_reasons(order, confirmed_ids):
    readiness = _load_readiness(order.pk, confirmed_unlinked=frozenset(confirmed_ids))
    return readiness_blockers(readiness.equipment)


def readiness_blockers(equipment):
    return equipment.reasons - {'material_norm_unknown', 'material_unlinked'}


def inspection_blockers(*, actor, order_id):
    access = OrderAccess.for_user(actor)
    access.require('submit_inspection', order_id)
    order = ProductionOrder.objects.get(pk=order_id)
    reasons = set(_inspection_reasons(order, ()))
    if _unfinished_work(order):
        reasons.add('unfinished_work')
    return reasons


def _check_readiness(order, confirmed_ids):
    if _unfinished_work(order):
        raise OrderServiceError('Завершите производственные задания и доработки.')
    if _inspection_reasons(order, confirmed_ids):
        raise OrderServiceError('Проверьте обязательные операции, возврат сторонней обработки, узлы и комплектацию.')


@concurrency_errors
@transaction.atomic
def submit_inspection(*, actor, order_id, expected_revision, confirmed_component_ids=None, confirmation_comment=''):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('submit_inspection', order)
    confirmation = {}
    if not isinstance(confirmation_comment, str):
        raise OrderServiceError('Укажите текст подтверждения комплектации.')
    if confirmed_component_ids is not None:
        ids = _ids(confirmed_component_ids)
        access.require_related(order_id, OrderPosition, *ids)
        unlinked = order.positions.filter(pk__in=ids, kind=OrderPosition.Kind.COMPONENT, requirement__goods=None)
        if unlinked.count() != len(ids) or not confirmation_comment.strip():
            raise OrderServiceError('Подтвердите наличие только непривязанных комплектующих и укажите основание.')
        confirmation = {'positions': sorted(ids), 'comment': confirmation_comment.strip()}
    elif confirmation_comment.strip():
        raise OrderServiceError('Укажите позиции, наличие которых подтверждаете.')
    _check_readiness(order, confirmation.get('positions', ()))
    if order.inspections.filter(status=Decision.PENDING).exists():
        raise OrderServiceError('У заказа уже есть открытая попытка приёмки.')
    number = (order.inspections.aggregate(last=Max('number'))['last'] or 0) + 1
    inspection = order.inspections.create(
        number=number, submitted_by=actor, submitted_at=timezone.now(), component_confirmation=confirmation,
    )
    event(order, actor, 'inspection_submitted', {}, {'inspection': inspection.pk, **confirmation})
    return _transition_locked(order, actor, Status.INSPECTION)


def _pending(order, access, inspection_id, *, started=True):
    access.require_related(order.pk, Inspection, inspection_id)
    inspection = order.inspections.get(pk=inspection_id)
    if inspection.status != Decision.PENDING or (started and inspection.started_at is None):
        raise OrderServiceError('Откройте текущую незавершённую приёмку.')
    return inspection


@concurrency_errors
@transaction.atomic
def start_inspection(*, actor, order_id, expected_revision, inspection_id):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('accept', order)
    inspection = _pending(order, access, inspection_id, started=False)
    if inspection.started_at:
        raise OrderServiceError('Приёмка уже начата.')
    snapshot = list(ChecklistItem.objects.filter(active=True).order_by('display_order', 'pk').values(
        'id', 'text', 'display_order', 'required',
    ))
    if not snapshot:
        raise OrderServiceError('Добавьте действующие пункты листа проверки.')
    inspection.checklist_snapshot = snapshot
    inspection.started_at, inspection.started_by = timezone.now(), actor
    inspection.save(update_fields=['checklist_snapshot', 'started_at', 'started_by'])
    event(order, actor, 'inspection_started', {}, {'inspection': inspection.pk})
    return order


@concurrency_errors
@transaction.atomic
def record_inspection_result(*, actor, order_id, expected_revision, inspection_id, item_id, verdict, comment=''):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('accept', order)
    inspection = _pending(order, access, inspection_id)
    if type(item_id) is not int or all(row['id'] != item_id for row in inspection.checklist_snapshot):
        raise OrderServiceError('Пункт отсутствует в снимке листа проверки.')
    if verdict not in Verdict.values or not isinstance(comment, str) or (verdict == Verdict.FAILED and not comment.strip()):
        raise OrderServiceError('Укажите результат и поясните отрицательный результат.')
    inspection.draft_results[str(item_id)] = {'verdict': verdict, 'remark': comment.strip()}
    inspection.save(update_fields=['draft_results'])
    return order


@concurrency_errors
@transaction.atomic
def add_inspection_remark(*, actor, order_id, expected_revision, inspection_id, comment):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('accept', order)
    inspection = _pending(order, access, inspection_id)
    if not isinstance(comment, str) or not comment.strip():
        raise OrderServiceError('Опишите обнаруженный недостаток.')
    remark = inspection.results.create(text='Дополнительное замечание', verdict=Verdict.FAILED, remark=comment.strip())
    event(order, actor, 'inspection_remark', {}, {'inspection': inspection.pk, 'remark': remark.pk})
    return order


def _open_remarks(order):
    return InspectionResult.objects.filter(
        inspection__order=order, verdict=Verdict.FAILED, resolution__isnull=True,
    )


@concurrency_errors
@transaction.atomic
def confirm_inspection_remark(*, actor, order_id, expected_revision, inspection_id, remark_id, comment=''):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    access.require_locked('accept', order)
    inspection = _pending(order, access, inspection_id)
    access.require_related(order_id, InspectionResult, remark_id)
    remark = _open_remarks(order).filter(
        pk=remark_id, inspection__number__lt=inspection.number, inspection__status=Decision.RETURNED,
    ).first()
    if not remark or not isinstance(comment, str):
        raise OrderServiceError('Выберите открытое замечание предыдущей проверки.')
    if remark.reworks.exclude(task__status=WorkTask.Status.COMPLETED).exists():
        raise OrderServiceError('Сначала завершите все доработки по замечанию.')
    resolution = InspectionResolution.objects.create(
        inspection=inspection, remark=remark, confirmed_by=actor, confirmed_at=timezone.now(), comment=comment.strip(),
    )
    event(order, actor, 'inspection_remark_confirmed', {}, {'inspection': inspection.pk, 'resolution': resolution.pk})
    return order


@concurrency_errors
@transaction.atomic
def finish_inspection(*, actor, order_id, expected_revision, inspection_id, decision):
    access = OrderAccess.for_user(actor)
    order = lock_order(order_id, expected_revision, access)
    if decision not in (Decision.ACCEPTED, Decision.RETURNED):
        raise OrderServiceError('Укажите решение ОТК.')
    access.require_locked('accept' if decision == Decision.ACCEPTED else 'return_to_production', order)
    inspection = _pending(order, access, inspection_id)
    for item in inspection.checklist_snapshot:
        result = inspection.draft_results.get(str(item['id']))
        if result is None:
            raise OrderServiceError('Заполните весь лист проверки.')
        inspection.results.create(item_id=item['id'], text=item['text'], **result)
    has_remarks = _open_remarks(order).exists()
    if decision == Decision.ACCEPTED:
        if has_remarks:
            raise OrderServiceError('Закройте замечания и устраните отрицательные результаты проверки.')
        _check_readiness(order, inspection.component_confirmation.get('positions', ()))
        target = Status.ACCEPTED
    else:
        if not has_remarks:
            raise OrderServiceError('Для возврата в производство укажите замечание.')
        target = Status.PRODUCTION
    inspection.status, inspection.inspector, inspection.decided_at = decision, actor, timezone.now()
    inspection.draft_results = {}
    inspection.save(update_fields=['status', 'inspector', 'decided_at', 'draft_results'])
    event(order, actor, 'inspection_decided', {}, {'inspection': inspection.pk, 'decision': decision})
    if target == Status.PRODUCTION:
        from .notifications import track_work

        with track_work(order):
            return _transition_locked(order, actor, target)
    return _transition_locked(order, actor, target)

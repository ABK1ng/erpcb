"""Факт этапов по рабочим интервалам, выпуску, передаче на сторону и ОТК."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from django.db.models import F, Max, Min, Sum

from orders.models import (
    ExternalProcessing, Inspection, OrderEvent, OrderOperation, OrderPosition, ProductionOrder, ResultCorrection,
    TaskItem, WorkInterval, WorkResult, WorkTask,
)

from .readiness import _operation_rows, _percent
from .schedule import local


def local_date(value):
    return local(value).date() if value else None


def operation_movements(order_ids, area_id=None):
    operations = OrderOperation.objects.filter(position__order_id__in=order_ids)
    if area_id:
        operations = operations.filter(area_id=area_id)
    internal = operations.filter(external_processing__isnull=True).exclude(area__code='outsourcing')
    return (
        (WorkResult.objects.filter(item__operation__in=internal), 'reported_at', 'item__operation_id', F('quantity')),
        (ResultCorrection.objects.filter(result__item__operation__in=internal),
         'created_at', 'result__item__operation_id', F('quantity') - F('previous_quantity')),
        (ExternalProcessing.objects.filter(operation__in=operations, status=ExternalProcessing.Status.RETURNED),
         'returned_at', 'operation_id', F('operation__planned_quantity')),
    )


@dataclass(frozen=True)
class OperationDates:
    planned: int
    completed: int
    start: date | None = None
    end: date | None = None


def aggregate_operations(operations):
    rows = list(operations)
    start = min((row.start for row in rows if row.start), default=None)
    end = max(row.end for row in rows) if rows and all(row.end for row in rows) else None
    return start, end, _percent(sum(row.completed for row in rows), sum(row.planned for row in rows))


class ProductionDates:
    def __init__(self, order_ids):
        self.operations = {}
        self.areas = defaultdict(list)
        self.assemblies = defaultdict(list)
        self.orders = defaultdict(list)
        self.by_task = defaultdict(list)
        parent = dict(OrderPosition.objects.filter(order_id__in=order_ids).values_list('pk', 'parent_id'))
        operations = _operation_rows(order_ids)
        changes = defaultdict(list)
        for index, (query, stamp_field, operation, expression) in enumerate(operation_movements(order_ids)[:2]):
            for pk, stamp, delta in query.annotate(delta=expression).values_list(operation, stamp_field, 'delta'):
                changes[pk].append((stamp, index, delta))
        for pk, order, position, area, task, plan, completed, status, sent, returned in operations.values_list(
            'pk', 'position__order_id', 'position_id', 'area_id', 'taskitem__task_id', 'planned_quantity',
            'completed', 'external_processing__status', 'external_processing__sent_at', 'external_processing__returned_at',
        ):
            start, end = sent, returned if status == ExternalProcessing.Status.RETURNED else None
            if status is None and changes[pk]:
                total = 0
                for stamp, _, delta in sorted(changes[pk]):
                    if delta > 0 and start is None:
                        start = stamp
                    if total < plan <= total + delta:
                        end = stamp
                    total += delta
                if total != completed or total < plan:
                    end = None
            row = self.operations[pk] = OperationDates(plan, completed, local_date(start), local_date(end))
            self.areas[order, area].append(row)
            self.orders[order].append(row)
            if task:
                self.by_task[task].append(row)
            node = position
            while node is not None:
                self.assemblies[node].append(row)
                node = parent.get(node)

        self.task_starts = dict(WorkInterval.objects.filter(
            assignment__task__order_id__in=order_ids,
        ).order_by().values('assignment__task_id').annotate(first=Min('start')).values_list('assignment__task_id', 'first'))
        self.area_starts, self.assembly_starts = {}, {}
        for pk, order, area, assembly in WorkTask.objects.filter(order_id__in=order_ids).values_list(
            'pk', 'order_id', 'area_id', 'assembly_id',
        ):
            stamp = local_date(self.task_starts.get(pk))
            if stamp is None:
                continue
            key = (order, area)
            self.area_starts[key] = min(self.area_starts.get(key, stamp), stamp)
            while assembly is not None:
                self.assembly_starts[assembly] = min(self.assembly_starts.get(assembly, stamp), stamp)
                assembly = parent.get(assembly)
        self.task_ends = dict(OrderEvent.objects.filter(
            order_id__in=order_ids, action='task_status', after__status=WorkTask.Status.COMPLETED,
        ).order_by().values('after__task').annotate(last=Max('occurred_at')).values_list('after__task', 'last'))
        self.inspections = dict(Inspection.objects.filter(order_id__in=order_ids).order_by().values(
            'order_id',
        ).annotate(last=Max('submitted_at')).values_list('order_id', 'last'))
        for task, planned, completed in TaskItem.objects.filter(
            task__order_id__in=order_ids, task__is_rework=True,
        ).order_by().values('task_id').annotate(
            planned=Sum('planned_quantity'), completed=Sum('completed_quantity'),
        ).values_list('task_id', 'planned', 'completed'):
            self.by_task[task].append(OperationDates(planned, completed))

    def order(self, order):
        start, end = local_date(order.started_at), None
        if order.status in (
            ProductionOrder.Status.INSPECTION, ProductionOrder.Status.ACCEPTED,
            ProductionOrder.Status.STORED, ProductionOrder.Status.SHIPPED,
        ):
            end = local_date(self.inspections.get(order.pk))
        return start, end, aggregate_operations(self.orders[order.pk])[2]

    def stage(self, stage):
        if stage.task_id:
            start, end, percent = self.task(stage.task)
        elif stage.area_id:
            key = (stage.order_id, stage.area_id)
            start, end, percent = aggregate_operations(self.areas[key])
            started = self.area_starts.get(key)
            start = min(filter(None, (start, started)), default=None)
        elif stage.assembly_id:
            start, end, percent = aggregate_operations(self.assemblies[stage.assembly_id])
            started = self.assembly_starts.get(stage.assembly_id)
            start = min(filter(None, (start, started)), default=None)
        else:
            start, end, percent = aggregate_operations(
                [self.operations[stage.operation_id]] if stage.operation_id in self.operations else [],
            )
        return start or stage.actual_start, end or stage.actual_end, percent

    def task(self, task):
        start, end, percent = aggregate_operations(self.by_task[task.pk])
        recorded_start = local_date(self.task_starts.get(task.pk))
        recorded_end = None
        if task.status == WorkTask.Status.COMPLETED:
            recorded_end = local_date(self.task_ends.get(task.pk)) or end
        return recorded_start or start, recorded_end, percent

"""Выгрузка текущих данных производственного заказа."""
import re
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from io import BytesIO

from django.db.models import Prefetch, Q
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.formatting.rule import CellIsRule
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from orders.management_queries import employee_name, order_assignments, position_name
from orders.models import OrderOperation, OrderPosition, ProductionOrder, TaskItem, TimeKind
from orders.presentation import ASSEMBLIES, COMPONENTS, ISSUES

from .access import OrderAccess, active_employments
from .exceptions import OrderConflict
from .inspection import readiness_blockers
from .materials import order_materials
from .production_dates import ProductionDates, aggregate_operations
from .readiness import order_readiness
from .schedule import local
from .work_time import measured_intervals


ZERO = timedelta()
DURATION = '[h]:mm:ss'
PERCENT = '0.00%'
FILL = PatternFill('solid', fgColor='216645')
TOTAL_FILL = PatternFill('solid', fgColor='DDEFE5')
WARNING_FILL = PatternFill('solid', fgColor='FCE3D7')


def _percent(value):
    return value / 100 if value is not None else None


def _stamp(value):
    return local(value).replace(tzinfo=None) if value else None


def _append(sheet, index, values):
    sheet.append([ILLEGAL_CHARACTERS_RE.sub('', value) if isinstance(value, str) else value for value in values])
    for cell in next(sheet.iter_rows(min_row=index, max_row=index, max_col=len(values))):
        value = cell.value
        if isinstance(value, str):
            cell.data_type = 's'
            cell.alignment = Alignment(vertical='top', wrap_text=True)
        elif isinstance(value, timedelta):
            cell.number_format = DURATION
        elif isinstance(value, datetime):
            cell.number_format = 'dd.mm.yyyy hh:mm:ss'
        elif isinstance(value, date):
            cell.number_format = 'dd.mm.yyyy'
        elif cell.data_type == 'n' and value is not None:
            cell.number_format = '#,##0.###' if not isinstance(value, int) else '#,##0'


def _sheet(book, title, headers, rows, *, total=None, percent_columns=()):
    sheet = book.create_sheet(title)
    _append(sheet, 1, headers)
    for cell in sheet[1]:
        cell.fill = FILL
        cell.font = Font(color='FFFFFF', bold=True)
    last_data = 1
    for last_data, row in enumerate(rows, start=2):
        _append(sheet, last_data, row)
    if total is not None:
        _append(sheet, last_data + 1, total)
        for cell in sheet[last_data + 1]:
            cell.fill = TOTAL_FILL
            cell.font = Font(bold=True)
    sheet.freeze_panes = 'A2'
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(headers))}{last_data}'
    sheet.sheet_view.showGridLines = False
    for column in sheet.columns:
        index = column[0].column
        if index in percent_columns:
            for cell in column[1:]:
                cell.number_format = PERCENT
        width = max(len(str(cell.value)) for cell in column if cell.value is not None)
        sheet.column_dimensions[get_column_letter(index)].width = min(55, max(14, width + 4))
    return sheet


class Labor:
    def __init__(self):
        self.main = self.rework = self.approximate = ZERO
        self.kinds = dict.fromkeys(TimeKind.values, ZERO)

    def add(self, interval, elapsed):
        if interval.assignment.task.is_rework:
            self.rework += elapsed
        else:
            self.main += elapsed
        self.kinds[interval.kind] += elapsed
        if interval.approximate:
            self.approximate += elapsed

    @property
    def total(self):
        return self.main + self.rework

    def split(self):
        return self.main, self.rework, *self.kinds.values(), self.total


def _summary(book, order, now, readiness, dates, labor):
    equipment = readiness.equipment
    start, end, _ = dates.order(order)
    inspection = order.inspections.order_by('-number').first()
    sheet = _sheet(book, 'Общая сводка', ('Показатель', 'Значение'), (
        ('Номер заказа', order.warehouse_order.number),
        ('Оборудование', order.equipment_name),
        ('Техническая версия', order.version_number),
        ('Заказчик', order.customer or '—'),
        ('Статус', order.get_status_display()),
        ('Отчёт сформирован (МСК)', _stamp(now)),
        ('Создан', _stamp(order.created_at)),
        ('Разрешён в производство', _stamp(order.released_at)),
        ('Плановое начало производства', order.planned_start),
        ('Плановое окончание производства', order.planned_end),
        ('Фактическое начало производства', start),
        ('Фактическое окончание производства', end),
        ('Принят на склад', _stamp(order.stored_at)),
        ('Плановая дата отгрузки', order.planned_shipping),
        ('Фактическая дата отгрузки', _stamp(order.shipped_at)),
        ('Готовность оборудования', ASSEMBLIES.get(equipment.assembly_state)),
        ('План основных операций', equipment.planned_operations),
        ('Выполнено основных операций', equipment.completed_operations),
        ('Выполнение основных операций', _percent(equipment.operation_percent)),
        ('Комплектация', COMPONENTS[equipment.component_state]),
        ('Открытые доработки', equipment.open_reworks),
        ('ОТК', inspection.get_status_display() if inspection else 'Не передан'),
        ('Последняя передача в ОТК', _stamp(inspection.submitted_at) if inspection else None),
        ('Дата решения ОТК', _stamp(inspection.decided_at) if inspection else None),
        ('Препятствия по готовности для ОТК',
         ', '.join(ISSUES[key] for key in sorted(readiness_blockers(equipment))) or 'Нет'),
        ('Основные работы', labor.main),
        ('Доработки', labor.rework),
        ('В том числе приблизительно', labor.approximate),
    ), total=('Общие трудозатраты', labor.total))
    for label, value in sheet.iter_rows(min_row=2, max_col=2):
        if label.value == 'Выполнение основных операций':
            value.number_format = PERCENT


def _employees(book, names, employees, areas, total):
    positions = defaultdict(list)
    for user, name in active_employments().filter(
        user_id__in=names, positions__isnull=False,
    ).values_list('user_id', 'positions__name').order_by('user_id', 'positions__name'):
        positions[user].append(name)
    rows = (
        (names[user], ', '.join(dict.fromkeys(positions[user])) or 'Не указана', areas[area], *labor.split())
        for (user, area), labor in sorted(employees.items(), key=lambda row: (
            names[row[0][0]], areas[row[0][1]], row[0],
        ))
    )
    _sheet(book, 'Трудозатраты по сотрудникам', (
        'Сотрудник', 'Должность', 'Участок', 'Основные работы', 'Доработки',
        'Основное рабочее время', 'Переработки', 'Выходные', 'Всего человеко-часов',
    ), rows, total=('Итого', None, None, *total.split()))


def _nodes(book, order, readiness, node_time, total):
    children = defaultdict(list)
    for node in order.positions.filter(kind=OrderPosition.Kind.ASSEMBLY).order_by('display_order', 'pk'):
        children[node.parent_id].append(node)

    tree = []
    stack = [(node, None, 1) for node in reversed(children[None])]
    while stack:
        node, parent, depth = stack.pop()
        tree.append((node, parent, depth))
        stack.extend((child, node, depth + 1) for child in reversed(children[node.pk]))

    subtree_time = defaultdict(lambda: ZERO, {pk: labor.total for pk, labor in node_time.items()})
    for node, parent, _ in reversed(tree):
        if parent:
            subtree_time[parent.pk] += subtree_time[node.pk]
    rows = [
        (node.drawing_number, node.name, position_name(parent) if parent else None, depth,
         node_time[node.pk].total, subtree_time[node.pk], _percent(readiness.positions[node.pk].operation_percent),
         ASSEMBLIES.get(readiness.positions[node.pk].assembly_state), node_time[node.pk].rework,
         readiness.positions[node.pk].open_reworks)
        for node, parent, depth in tree
    ]
    if None in node_time:
        labor = node_time[None]
        rows.append((None, 'Без узла', None, None, labor.total, labor.total, None, None, labor.rework, None))
    _sheet(book, 'Трудозатраты по узлам', (
        'Обозначение', 'Узел', 'Родительский узел', 'Уровень', 'Собственное время', 'Время с дочерними узлами',
        'Выполнение операций', 'Состояние узла', 'Собственное время доработок', 'Открытые доработки в ветви',
    ), rows, total=('Итого', None, None, None, total.total, None, None, None, total.rework,
                   readiness.equipment.open_reworks), percent_columns=(7,))


def _areas(book, order, dates, areas, area_time, total):
    rows = []
    for pk in sorted(areas, key=lambda key: (areas[key], key)):
        operations = dates.areas[order.pk, pk]
        labor = area_time[pk]
        rows.append((areas[pk], sum(row.planned for row in operations), sum(row.completed for row in operations),
                     _percent(aggregate_operations(operations)[2]), labor.main, labor.rework, labor.total))
    operations = dates.orders[order.pk]
    _sheet(book, 'Производственные участки', (
        'Участок', 'План основных операций', 'Выполнено основных операций', 'Выполнение',
        'Основные работы', 'Доработки', 'Фактические трудозатраты',
    ), rows, total=('Итого', sum(row.planned for row in operations), sum(row.completed for row in operations),
                   _percent(aggregate_operations(operations)[2]), total.main, total.rework, total.total),
        percent_columns=(4,))


def _tasks(book, tasks, assignments, intervals, readiness, total, now):
    def rows():
        for task in tasks:
            prefix = (position_name(task.assembly), task.pk, task.area.name)
            yield (*prefix, 'Задание', None, None, None, None, _assigned_names(assignments[task.pk]))
            for item in task.items.all():
                operation = item.operation
                if operation:
                    result = readiness.operations[operation.pk]
                    yield (*prefix, 'Позиция', position_name(operation.position),
                           operation.description or operation.area_name, result.planned, result.displayed_completed)
                else:
                    yield (*prefix, 'Доработка', None, item.description, item.planned_quantity, item.completed_quantity)
            for interval, elapsed in intervals[task.pk]:
                end = min(now, interval.end or now, interval.limit or now)
                yield (*prefix, 'Интервал', None, None, None, None, employee_name(interval.user),
                       _stamp(interval.start), _stamp(end), elapsed, interval.get_kind_display(),
                       'Ручной' if interval.manual else 'Автоматический', 'Да' if interval.approximate else None)

    _sheet(book, 'Детализация заданий', (
        'Узел', 'Задание', 'Участок', 'Тип строки', 'Позиция технического состава', 'Операция',
        'План', 'Выполнено', 'Исполнитель', 'Начало интервала', 'Учтено до', 'Продолжительность',
        'Категория времени', 'Учёт времени', 'Приблизительно',
    ), rows(), total=('Итого время', *([None] * 10), total.total))


def _assigned_names(users):
    return ', '.join(users.values())


def _reworks(book, tasks, assignments, task_time, total):
    rows = []
    for task in tasks:
        if not task.is_rework:
            continue
        detail = getattr(task, 'rework', None)
        remark = detail.remark if detail else None
        labor = task_time[task.pk]
        rows.append((
            task.pk, detail.get_reason_display() if detail else None, detail.explanation if detail else None,
            detail.description if detail else None, position_name(task.assembly),
            position_name(detail.part) if detail and detail.part_id else None,
            detail.original_id if detail else None, _assigned_names(assignments[task.pk]), task.get_status_display(),
            labor.total, labor.approximate,
            f'Проверка № {remark.inspection.number}, замечание № {remark.pk}: {remark.remark}' if remark else None,
        ))
    _sheet(book, 'Доработки', (
        'Задание', 'Причина', 'Пояснение', 'Описание', 'Узел', 'Деталь', 'Исходное задание',
        'Исполнители', 'Состояние', 'Фактические трудозатраты', 'Приблизительное время', 'Замечание ОТК',
    ), rows, total=('Итого', *([None] * 8), total.rework, sum((row[10] for row in rows), ZERO)))


def _materials(book, materials):
    sheet = _sheet(book, 'Материалы и комплектующие', (
        'Номенклатура', 'Позиции состава', 'Ед. изм.', 'Нормативная потребность', 'Фактический расход',
        'Оставшаяся потребность', 'Актуальный остаток', 'Дефицит', 'Перерасход', 'Примечания',
    ), (
        (row.nomenclature, ', '.join(f'{drawing} {name}'.strip() for name, drawing in row.names), row.unit,
         row.required, row.actual, row.remaining, row.stock, row.deficit, row.overrun,
         ', '.join(ISSUES[key] for key in sorted(row.issues)))
        for row in materials
    ), total=('Строк в ведомости', len(materials)))
    if materials:
        sheet.conditional_formatting.add(
            f'H2:I{len(materials) + 1}', CellIsRule(operator='greaterThan', formula=['0'], fill=WARNING_FILL),
        )


def _external(book, order):
    rows = []
    operations = OrderOperation.objects.filter(position__order=order).filter(
        Q(external_processing__isnull=False) | Q(area__code='outsourcing'),
    ).select_related(
        'position__parent',
        'external_processing__sent_by', 'external_processing__returned_by',
    ).order_by('pk')
    for operation in operations:
        row = getattr(operation, 'external_processing', None)
        position = operation.position
        node = position if position.kind == OrderPosition.Kind.ASSEMBLY else position.parent
        rows.append((position_name(node), position.drawing_number, position.name,
                     operation.description or operation.area_name, operation.planned_quantity,
                     row.get_status_display() if row else 'Состояние неизвестно',
                     _stamp(row.sent_at) if row else None, _stamp(row.returned_at) if row else None,
                     employee_name(row.sent_by) if row and row.sent_by else None,
                     employee_name(row.returned_by) if row and row.returned_by else None))
    _sheet(book, 'Сторонняя обработка', (
        'Узел', 'Обозначение чертежа', 'Наименование', 'Операция', 'Количество', 'Состояние',
        'Дата передачи', 'Дата возврата', 'Передал', 'Принял',
    ), rows, total=('Итого', None, None, None, sum(row[4] for row in rows)))


def build_order_report(*, actor, order_id):
    """Вернуть XLSX в памяти и имя файла после проверки полномочий и редакции."""
    access = OrderAccess.for_user(actor)
    access.require('export', order_id)
    order = ProductionOrder.objects.select_related('warehouse_order').get(pk=order_id)
    now = timezone.now()
    readiness = order_readiness(actor=actor, order_id=order_id)
    dates = ProductionDates([order_id])
    operations = OrderOperation.objects.filter(position__order=order)
    areas = dict(operations.order_by().values_list('area_id', 'area__name').distinct())
    tasks = list(order.tasks.select_related(
        'area', 'assembly', 'rework__part', 'rework__remark__inspection',
    ).prefetch_related(Prefetch('items', queryset=TaskItem.objects.select_related(
        'operation__position',
    ).order_by('pk'))).order_by('pk'))
    areas.update((task.area_id, task.area.name) for task in tasks)
    assignments = defaultdict(dict)
    names = {}
    for assignment in order_assignments(order):
        user = assignment.member.user
        names[user.pk] = assignments[assignment.task_id][user.pk] = employee_name(user)

    employees, node_time, area_time, task_time = (defaultdict(Labor) for _ in range(4))
    intervals = defaultdict(list)
    total = Labor()
    query = access.filter_intervals(order_id).exclude(assignment__task__area__code='outsourcing').select_related(
        'user', 'assignment__task',
    ).order_by('assignment__task_id', 'start', 'pk')
    for interval, elapsed in measured_intervals(query, datetime.min.replace(tzinfo=UTC), now):
        task = interval.assignment.task
        intervals[task.pk].append((interval, elapsed))
        for bucket in (total, employees[interval.user_id, task.area_id], node_time[task.assembly_id],
                       area_time[task.area_id], task_time[task.pk]):
            bucket.add(interval, elapsed)

    book = Workbook()
    book.remove(book.active)
    _summary(book, order, now, readiness, dates, total)
    _employees(book, names, employees, areas, total)
    _nodes(book, order, readiness, node_time, total)
    _areas(book, order, dates, areas, area_time, total)
    _tasks(book, tasks, assignments, intervals, readiness, total, now)
    _reworks(book, tasks, assignments, task_time, total)
    _materials(book, order_materials(actor=actor, order_id=order_id))
    _external(book, order)
    if not ProductionOrder.objects.filter(pk=order_id, revision=order.revision).exists():
        raise OrderConflict('Заказ изменился во время формирования отчёта. Повторите выгрузку.')

    output = BytesIO()
    book.save(output)
    output.seek(0)
    number, equipment = (
        re.sub(r'[^\w .-]+', '_', value).strip(' ._')[:80] or fallback
        for value, fallback in ((order.warehouse_order.number, str(order.pk)), (order.equipment_name, 'оборудование'))
    )
    return output, f'Заказ {number} - {equipment} - {local(now).date().isoformat()}.xlsx'

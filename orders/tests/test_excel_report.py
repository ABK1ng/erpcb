from datetime import time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from urllib.parse import unquote
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from equipment.models import Part
from equipment.permissions import DEPUTY_PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position
from orders.models import ChecklistItem, Inspection, InspectionResult, TimeKind
from orders.services import (
    add_members, assign_tasks, assign_weekend, authorize_tasks, create_order, create_rework, order_materials,
    order_readiness, plan_external, record_result, record_rework_time, resume_task, return_external,
    send_external, start_overtime, start_task, time_totals,
)
from orders.services.excel_report import build_order_report
from orders.services.exceptions import OrderConflict
from warehouse.models import GoodsMovement, GoodsPiece, Warehouse

from .test_access import employee, marked_position
from .test_execution import ExecutionFixture


MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'


class ExcelReportTests(ExecutionFixture, TestCase):
    def url(self, route='export_excel'):
        return reverse(f'orders:{route}', args=[self.order.pk])

    def download(self, actor=None):
        self.client.force_login(actor or self.head)
        response = self.client.get(self.url())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], MIME)
        return load_workbook(BytesIO(b''.join(response.streaming_content)))

    def assertDuration(self, value, expected):
        self.assertIsInstance(value, timedelta)
        self.assertAlmostEqual(value.total_seconds(), expected.total_seconds(), delta=0.001)

    def test_permissions_unfinished_order_and_literal_user_text(self):
        self.order = create_order(
            actor=self.director, number='ТЕСТ-Excel', equipment_id=self.equipment.pk,
            purpose='customer', customer='=HYPERLINK("https://example.com","Заказчик")',
            planned_shipping=self.now.date(),
        )
        self.call(add_members, self.head, user_ids=[self.one.pk])
        deputy = employee('deputy-excel', create_position(DEPUTY_PRODUCTION_HEAD))
        keeper = employee('keeper-excel', marked_position('Склад Excel', 'order_role_storekeeper'))
        inspector = employee('inspector-excel', marked_position('ОТК Excel', 'order_role_inspector'))
        self.assertEqual(self.client.get(self.url()).status_code, 302)
        for user in (self.director, self.technical, self.head, deputy):
            with self.subTest(user=user):
                book = self.download(user)
                self.assertContains(self.client.get(self.url('detail')), 'Экспорт в Excel')
        for user in (self.one, keeper, inspector):
            with self.subTest(user=user):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url()).status_code, 403)
                with self.assertRaises(PermissionDenied):
                    build_order_report(actor=user, order_id=self.order.pk)
                self.assertNotContains(self.client.get(self.url('detail')), 'Экспорт в Excel')
        self.client.force_login(self.head)
        response = self.client.get(self.url())
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn('Заказ ТЕСТ-Excel - Модель', unquote(response['Content-Disposition']))
        self.assertIn(f'{self.now.date().isoformat()}.xlsx', response['Content-Disposition'])
        self.assertTrue(b''.join(response.streaming_content).startswith(b'PK'))

        self.assertEqual(book.sheetnames, [
            'Общая сводка', 'Трудозатраты по сотрудникам', 'Трудозатраты по узлам',
            'Производственные участки', 'Детализация заданий', 'Доработки',
            'Материалы и комплектующие', 'Сторонняя обработка',
        ])
        for sheet in book:
            self.assertEqual(sheet.freeze_panes, 'A2')
            self.assertTrue(sheet.auto_filter.ref)
        summary = {label.value: value for label, value in book.worksheets[0].iter_rows(min_row=2)}
        self.assertEqual(summary['Заказчик'].value, self.order.customer)
        self.assertEqual(summary['Заказчик'].data_type, 's')
        self.assertEqual(summary['Статус'].value, self.order.get_status_display())
        self.assertEqual(summary['Плановая дата отгрузки'].value.date(), self.now.date())
        self.assertIsNone(summary['Фактическое окончание производства'].value)
        self.assertEqual(summary['Выполнение основных операций'].number_format, '0.00%')
        self.assertEqual(summary['Общие трудозатраты'].value, timedelta())

    def test_joint_group_intervals_time_kinds_and_tree_totals(self):
        self.clock.side_effect = lambda: self.now
        self.allow()
        saturday = self.now.date() + timedelta(days=5)
        self.call(assign_tasks, self.head, task_ids=self.group.pk,
                  member_ids=list(self.order.members.values_list('pk', flat=True)))
        self.call(assign_weekend, self.head, day=saturday, start=time(8), end=time(11),
                  user_ids=[self.one.pk], task_ids=[self.group.pk])
        for user in (self.one, self.two):
            self.call(start_task, user, task_id=self.group.pk)
        item = self.group.items.order_by('pk').first()
        self.now += timedelta(minutes=15)
        self.call(record_result, task_id=self.group.pk, item_id=item.pk, quantity=1, joint_id=uuid4())
        self.now = self.now.replace(hour=16, minute=0)
        start_overtime(actor=self.one, end=time(18))
        self.call(resume_task, task_id=self.group.pk)
        self.now = (self.now + timedelta(days=1)).replace(hour=7)
        for user in (self.one, self.two):
            self.call(resume_task, user, task_id=self.group.pk)
        self.now = (self.now + timedelta(days=4)).replace(hour=8)
        self.call(resume_task, task_id=self.group.pk)
        self.now = self.now.replace(hour=9)

        book = self.download()
        summary, employees, nodes, areas, tasks = book.worksheets[:5]
        expected = time_totals(actor=self.head, order_id=self.order.pk)
        total = sum(expected.values(), timedelta())
        self.assertGreater(total, timedelta(hours=24))
        self.assertGreater(expected[TimeKind.OVERTIME], timedelta())
        self.assertGreater(expected[TimeKind.WEEKEND], timedelta())
        self.assertDuration(summary.cell(summary.max_row, 2).value, total)
        self.assertDuration(employees.cell(employees.max_row, 9).value, total)
        for column, kind in enumerate(TimeKind.values, start=6):
            self.assertDuration(employees.cell(employees.max_row, column).value, expected[kind])
        self.assertDuration(nodes['E2'].value, timedelta())
        self.assertDuration(nodes['F2'].value, total)
        self.assertDuration(nodes['E3'].value, total)
        self.assertDuration(nodes.cell(nodes.max_row, 5).value, total)
        self.assertIsNone(nodes.cell(nodes.max_row, 6).value)
        self.assertDuration(areas.cell(areas.max_row, 7).value, total)
        self.assertDuration(tasks.cell(tasks.max_row, 12).value, total)
        self.assertEqual(tasks.cell(tasks.max_row, 12).number_format, '[h]:mm:ss')
        rows = list(tasks.values)[1:-1]
        group_rows = [row for row in rows if row[1] == self.group.pk]
        positions = [row for row in group_rows if row[3] == 'Позиция']
        self.assertEqual(len(positions), 2)
        self.assertEqual(sum(row[7] for row in positions), 1)
        self.assertTrue(all(row[11] is None for row in positions))
        intervals = [row for row in group_rows if row[3] == 'Интервал']
        self.assertEqual({row[8] for row in intervals}, {'one', 'two'})
        self.assertTrue(all(row[4] is None for row in intervals))
        self.assertDuration(sum((row[11] for row in intervals), timedelta()), total)
        readiness = order_readiness(actor=self.head, order_id=self.order.pk).equipment
        self.assertEqual(areas.cell(areas.max_row, 2).value, readiness.planned_operations)
        self.assertEqual(areas.cell(areas.max_row, 3).value, readiness.completed_operations)
        self.assertAlmostEqual(areas.cell(areas.max_row, 4).value, float(readiness.operation_percent) / 100)

    def test_rework_inspection_external_and_materials(self):
        Part.objects.create(
            version=self.version, name='Несопоставимая', goods_nomenclature=self.goods, quantity=1,
            material_consumption=Decimal('2'), consumption_unit='kg',
        )
        self.prepare('Склад и ОТК')
        self.allow()
        warehouse = Warehouse.objects.create(name='Склад Excel', code='excel', kind='mixed')
        GoodsPiece.objects.create(nomenclature=self.goods, warehouse=warehouse, length_mm=3000)
        GoodsMovement.objects.create(
            type='write_off', nomenclature=self.goods, warehouse=warehouse, order=self.order.warehouse_order,
            length_mm=1500, user_ref=self.head,
        )
        operation = self.item.operation_id
        self.call(plan_external, self.technical, operation_ids=[operation])
        self.call(send_external, self.technical, operation_ids=[operation])
        self.now += timedelta(minutes=10)
        self.call(return_external, self.technical, operation_ids=[operation])
        inspection = Inspection.objects.create(order=self.order, submitted_by=self.head, number=1)
        remark = InspectionResult.objects.create(
            inspection=inspection, item=ChecklistItem.objects.create(text='Размер'),
            text='Размер', verdict='failed', remark='Проверить размер',
        )
        inspection.status, inspection.inspector, inspection.decided_at = 'returned', self.head, self.now
        inspection.save()
        self.call(create_rework, self.head, area_id=self.area.pk, original_id=self.group.pk,
                  member_ids=self.order.members.get(user=self.one).pk, description='@Правка',
                  reason='inspection', remark_id=remark.pk)
        rework = self.order.tasks.get(is_rework=True)
        self.call(authorize_tasks, self.head, task_ids=rework.pk, permission='allowed')
        start = self.now
        self.now += timedelta(minutes=20)
        self.call(record_rework_time, self.head, assignment_id=rework.assignments.get().pk, start=start,
                  end=self.now, reason='Ручной учёт', approximate=True)

        book = self.download()
        tasks, reworks, materials, external = book.worksheets[4:]
        row = list(reworks.values)[1]
        self.assertEqual(row[3], '@Правка')
        self.assertEqual(row[6], self.group.pk)
        self.assertEqual(row[9:11], (timedelta(minutes=20),) * 2)
        self.assertIn(remark.remark, row[11])
        interval = next(row for row in tasks.values if row[3] == 'Интервал')
        self.assertEqual(interval[13:15], ('Ручной', 'Да'))
        self.assertEqual(tasks.cell(tasks.max_row, 12).value, timedelta(minutes=20))
        processing = list(external.values)[1]
        self.assertEqual(processing[4:6], (self.item.planned_quantity, 'Возвращено'))
        self.assertEqual(processing[8:10], ('technical', 'technical'))
        self.assertLess(processing[6], processing[7])

        material = next(row for row in order_materials(actor=self.head, order_id=self.order.pk)
                        if row.nomenclature_id == self.goods.pk and row.unit == 'm')
        rows = list(materials.values)[1:-1]
        actual = next(row for row in rows if row[2] == 'm' and row[4] is not None)
        self.assertEqual(actual[3:9], tuple(float(value) if value is not None else None for value in (
            material.required, material.actual, material.remaining, material.stock, material.deficit, material.overrun,
        )))
        self.assertTrue(any(row[3] is None and 'Норма неизвестна' in row[9] for row in rows))
        self.assertTrue(any(row[4] is None and 'Единицы измерения не совпадают' in row[9] for row in rows))
        self.assertTrue(materials.conditional_formatting)

    def test_conflict_has_readable_error(self):
        self.client.force_login(self.head)
        with patch('orders.views.build_order_report', side_effect=OrderConflict('Повторите выгрузку.')):
            response = self.client.get(self.url())
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {'error': 'Повторите выгрузку.'})

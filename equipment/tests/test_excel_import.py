from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from xml.etree import ElementTree as XML
from zipfile import ZIP_DEFLATED, ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from custom_user.models import Employment
from equipment.models import Equipment, EquipmentCategory, EquipmentVersion, ProductionArea
from equipment.permissions import CHIEF_DESIGNER, CREATE_TEMPLATES, DESIGNER
from equipment.services.calculations import component_report, material_requirements, production_area_summary
from equipment.services.copying import copy_equipment
from equipment.services.excel_import import (
    PositionCorrection, PositionType, analyze_excel, create_draft_from_excel, reanalyze_excel,
)
from equipment.services.excel_import.importer import _save_imported_position
from equipment.services.excel_import.parser import WorkbookError, read_workbook
from equipment.services.exceptions import EquipmentServiceError
from equipment.services.lifecycle import approval_readiness, approve_version, submit_for_approval
from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MaterialMark, MaterialType, MetalKind,
    MetalMovement, MetalNomenclature, MetalPiece, Warehouse,
)

from .access_fixtures import create_position, hire


HEADERS = ('N', 'Обозначение', 'Наименование', 'Характер работы', 'Материал',
           'Длина заготовки (мм)', 'Количество на узел', 'Ед. изм.', 'Примечания')
ROWS = (
    ('1', 'Д-00 СБ', 'Рама', '', '', '', 2),
    ('1.1', 'Д-01 СБ', 'Опора', 'Сварка', '', '', 3),
    ('1.1.1', 'Д-01.001', 'Шток', 'Токарные работы, фрезеровка',
     'Круг$d20 ГОСТ 2590-2006;Тестовая марка ГОСТ 1234$', 350, 4),
    ('1.1.2', 'К-10', 'Тестовый клапан', 'Покупная позиция', '', '', 2, 'шт'),
    ('1.10', 'Д-00.002', 'Пластина', 'Лазер, гибка', 'Неизвестный материал', '', 2, '', 'Контроль'),
    ('2', 'К-20', 'Тестовый разъём', 'Покупные изделия', '', '', '2,5', 'уп.', 'Комплект'),
)


def workbook(rows=ROWS, *, headers=HEADERS, extension='xlsx', merge='', title=False):
    """Искусственная книга OOXML с сохранёнными значениями, без внешних библиотек."""
    sheet = XML.Element('worksheet', xmlns='http://schemas.openxmlformats.org/spreadsheetml/2006/main')
    data = XML.SubElement(sheet, 'sheetData')
    table = (('Учебный отчёт',), (), headers, *rows) if title else (headers, *rows)
    for number, values in enumerate(table, start=1):
        row = XML.SubElement(data, 'row', r=str(number))
        for column, value in enumerate(values):
            if value == '' or value is None:
                continue
            cell = XML.SubElement(row, 'c', r=f'{chr(65 + column)}{number}')
            if isinstance(value, tuple):
                expression, cache = value
                XML.SubElement(cell, 'f').text = expression
                if cache is not None:
                    XML.SubElement(cell, 'v').text = str(cache)
            elif isinstance(value, (int, float)):
                XML.SubElement(cell, 'v').text = str(value)
            else:
                cell.set('t', 'inlineStr')
                XML.SubElement(XML.SubElement(cell, 'is'), 't').text = value
    if merge:
        XML.SubElement(XML.SubElement(sheet, 'mergeCells'), 'mergeCell', ref=merge)

    content_type = ('application/vnd.ms-excel.sheet.macroEnabled.main+xml' if extension == 'xlsm'
                    else 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml')
    result = BytesIO()
    with ZipFile(result, 'w', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', f'''
          <Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
            <Override PartName="/xl/workbook.xml" ContentType="{content_type}"/>
          </Types>''')
        archive.writestr('xl/workbook.xml', '''
          <workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
                    xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
            <sheets><sheet name="Данные" sheetId="1" r:id="rId1"/></sheets>
          </workbook>''')
        archive.writestr('xl/_rels/workbook.xml.rels', '''
          <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
            <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet"
                          Target="worksheets/sheet1.xml"/>
            <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/externalLink"
                          TargetMode="External" Target="https://example.invalid/test"/>
            <Relationship Id="rId3" Type="http://schemas.microsoft.com/office/2006/relationships/vbaProject"
                          Target="vbaProject.bin"/>
          </Relationships>''')
        archive.writestr('xl/worksheets/sheet1.xml', XML.tostring(sheet, encoding='utf-8'))
        if extension == 'xlsm':
            archive.writestr('xl/vbaProject.bin', b'ignored macro fixture')
    result.seek(0)
    return result


class WorkbookReaderTests(SimpleTestCase):
    def test_xlsx_headers_after_title_and_current_spelling(self):
        result = read_workbook(workbook(title=True, merge='A1:G1'), filename='report.XLSX')
        self.assertEqual((result.sheet, result.header_row), ('Данные', 3))
        self.assertEqual((result.length_unit, result.quantity_basis), ('мм', 'per_parent'))
        self.assertEqual([row.number for row in result.rows], [row[0] for row in ROWS])

    def test_xlsm_ignores_macros_external_links_and_reads_only_formula_cache(self):
        rows = (('1', '', 'Деталь', 'Лазер', '', '', ('1+1', 7)),
                ('2', '', 'Деталь', 'Лазер', '', '', ('1+1', None)))
        original = ZipFile.read

        def read(archive, name, *args, **kwargs):
            self.assertNotIn(name, ('xl/vbaProject.bin', 'https://example.invalid/test'))
            return original(archive, name, *args, **kwargs)

        with patch.object(ZipFile, 'read', read):
            result = read_workbook(workbook(rows, extension='xlsm'), filename='report.xlsm')
        self.assertEqual(result.rows[0].quantity, '7')
        self.assertEqual(result.warnings[0].code, 'cached_formula')
        self.assertEqual((result.errors[0].code, result.errors[0].row), ('missing_formula_cache', 3))

    def test_corrupted_and_unsupported_files(self):
        for file, name in ((BytesIO(b'not Excel'), 'a.xlsx'), (workbook(), 'a.xls'),
                           (workbook(), 'a.xlsm'), (workbook(headers=('Название',)), 'a.xlsx')):
            with self.subTest(name=name):
                with self.assertRaises(WorkbookError):
                    read_workbook(file, filename=name)

    def test_file_row_and_expanded_size_limits(self):
        for limit, value in (('MAX_FILE_BYTES', 100), ('MAX_ROWS', 2), ('MAX_EXPANDED_BYTES', 100)):
            with self.subTest(limit=limit):
                with patch(f'equipment.services.excel_import.parser.{limit}', value):
                    with self.assertRaises(WorkbookError):
                        read_workbook(workbook(), filename='a.xlsx')

    def test_blank_rows_and_merged_data(self):
        result = read_workbook(workbook((ROWS[0], (), ROWS[1]), merge='C2:C3'), filename='a.xlsx')
        self.assertEqual(result.blank_rows, 1)
        self.assertEqual(result.errors[0].code, 'merged_data')


class ExcelImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username='importer')
        cls.position = create_position(DESIGNER, name='Учебный конструктор')
        hire(cls.actor, cls.position)
        cls.category = EquipmentCategory.objects.create(name='Учебное оборудование')
        cls.goods = GoodsNomenclature.objects.create(
            kind=GoodsKind.objects.get(name='Крепёж'), name='Тестовый клапан',
        )
        material_type = MaterialType.objects.create(name='Тестовый сплав')
        mark = MaterialMark.objects.create(name='Тестовая марка', material_type=material_type)
        cls.metal = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Круг'), type=material_type, mark=mark, diameter_mm=20,
        )

    def analyze(self, rows=ROWS, *, headers=HEADERS, **options):
        return analyze_excel(workbook(rows, headers=headers), actor=self.actor, filename='report.xlsx', **options)

    def create(self, analysis, *, actor=None):
        return create_draft_from_excel(
            analysis=analysis, name='Учебный шаблон', category_id=self.category.pk,
            responsible_designer_id=self.actor.pk, actor=actor or self.actor,
        )

    def test_import_rejects_responsible_without_direct_designer_role(self):
        chief = get_user_model().objects.create_user(username='import-chief')
        hire(chief, create_position(CHIEF_DESIGNER))
        analysis = analyze_excel(workbook(), actor=chief, filename='report.xlsx')
        self.assertTrue(analysis.can_import)
        with self.assertRaisesMessage(EquipmentServiceError, 'должностью конструктора'):
            create_draft_from_excel(analysis=analysis, name='Импорт', category_id=self.category.pk,
                                    actor=chief, responsible_designer_id=chief.pk)
        self.assertFalse(Equipment.objects.exists())

    def test_read_only_preview_structure_classification_operations_and_material(self):
        with CaptureQueriesContext(connection) as queries:
            result = self.analyze((*ROWS, ('', '', 'Итого', '', '', '', 12)))
        self.assertTrue(all(query['sql'].startswith('SELECT') for query in queries.captured_queries))
        self.assertFalse(Equipment.objects.exists())
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual(result.statistics, {
            'source_rows': 7, 'assemblies': 2, 'subassemblies': 1, 'parts': 2, 'purchased': 2,
            'operations': 5, 'max_depth': 3, 'matched_materials': 1, 'unlinked_materials': 1,
            'unlinked_components': 1, 'service_rows': 1, 'deletion_rows': 0, 'purchased_descendants': 0,
            'manual': 0, 'excluded_rows': 0,
        })
        by_number = {position.number: position for position in result.positions}
        self.assertEqual(by_number['1.1.1'].parent, '1.1')
        self.assertEqual(by_number['1.10'].parent, '1')
        self.assertNotEqual(by_number['1.10'].kind, by_number['1.1'].kind)
        self.assertEqual({name for _, name in by_number['1.1.1'].operations},
                         {'Токарные работы', 'фрезеровка'})
        self.assertEqual(by_number['1.1.1'].nomenclature_id, self.metal.pk)
        self.assertEqual(by_number['1.1.1'].consumption, Decimal('0.350'))

    def test_creates_draft_keeps_unlinked_rows_preserves_warehouse_and_supports_copy(self):
        warehouse = Warehouse.objects.get(code='main')
        GoodsPiece.objects.create(warehouse=warehouse, nomenclature=self.goods, quantity=6)
        MetalPiece.objects.create(warehouse=warehouse, nomenclature=self.metal, length_mm=1000)
        warehouse_tables = (GoodsNomenclature, MetalNomenclature, GoodsPiece, MetalPiece, GoodsMovement, MetalMovement)
        before = [list(model.objects.order_by('pk').values()) for model in warehouse_tables]
        analysis = self.analyze()
        version = self.create(analysis)
        self.assertEqual((version.number, version.status, version.revision), ('1.0', EquipmentVersion.Status.DRAFT, 1))
        self.assertCountEqual(version.change_log.values_list('action', flat=True), ['create_equipment', 'import_excel'])
        self.assertEqual(version.change_log.get(action='import_excel').new_values['parts'], version.parts.count())
        self.assertEqual(version.equipment.responsible_designer_id, self.actor.pk)
        self.assertEqual(version.assembly_units.get(name='Опора').parent.name, 'Рама')
        self.assertEqual(version.parts.get(name='Пластина').excel_source['material'], 'Неизвестный материал')
        self.assertEqual(version.parts.get(name='Шток').operations.filter(display_order__isnull=True).count(), 2)
        report = component_report(actor=self.actor, version_id=version.pk)
        self.assertFalse(report.is_complete)
        self.assertEqual(report.requirements[0].quantity, Decimal('12'))
        item, = report.unlinked_components
        self.assertEqual((str(item), item.quantity, item.unit, item.notes),
                         ('Тестовый разъём', Decimal('2.5'), '', 'Комплект'))
        self.assertEqual(item.excel_source['drawing'], 'К-20')
        self.assertEqual(item.excel_source['number'], '2')
        self.assertEqual(item.excel_source['unit'], 'уп.')
        materials = material_requirements(actor=self.actor, version_id=version.pk)
        self.assertEqual(materials.requirements[0].quantity, Decimal('8.400'))
        self.assertFalse(materials.is_complete)
        clone = copy_equipment(source_version_id=version.pk, name='Учебная копия', actor=self.actor)
        self.assertEqual(component_report(actor=self.actor, version_id=clone.pk).unlinked_components[0].excel_source, item.excel_source)
        self.assertEqual(before, [list(model.objects.order_by('pk').values()) for model in warehouse_tables])

    def test_import_with_nonblocking_warnings_can_be_approved_and_snapshots_metal(self):
        version = self.create(self.analyze())
        request = {'version_id': version.pk, 'expected_revision': version.revision, 'actor': self.actor}
        readiness = approval_readiness(**request)
        self.assertTrue(readiness.is_ready, readiness.errors)
        self.assertIn('unlinked_component', {issue.code for issue in readiness.warnings})
        submitted = submit_for_approval(**request)
        head = get_user_model().objects.create_user(username='import-approver')
        hire(head, create_position(CHIEF_DESIGNER))
        approved = approve_version(version_id=version.pk, expected_revision=submitted.revision, actor=head)
        snapshot = approved.parts.get(name='Шток').material_snapshot
        self.assertEqual((snapshot['kind'], snapshot['mark'], snapshot['unit']), ('Круг', 'Тестовая марка', 'm'))
        self.assertEqual(Decimal(snapshot['geometry']['diameter_mm']), Decimal('20'))
        self.assertEqual(approved.purchased_components.get(goods_nomenclature=None).nomenclature_snapshot,
                         {'name': 'Тестовый разъём', 'unit': ''})

    def test_ambiguous_material_and_component_are_never_bound(self):
        MetalNomenclature.objects.create(
            kind=self.metal.kind, type=self.metal.type, mark=self.metal.mark, diameter_mm=20,
        )
        GoodsNomenclature.objects.create(kind=self.goods.kind, name=self.goods.name)
        result = self.analyze()
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual({issue.code for issue in result.ambiguous_positions},
                         {'ambiguous_material', 'ambiguous_component'})
        version = self.create(result)
        self.assertIsNone(version.parts.get(name='Шток').metal_nomenclature_id)
        self.assertEqual(len(component_report(actor=self.actor, version_id=version.pk).unlinked_components), 2)

    def test_matches_goods_material_and_recognizes_explicit_length_unit_in_cell(self):
        goods = GoodsNomenclature.objects.create(kind=GoodsKind.objects.get(name='Шланг'), name='Полиуретан')
        rows = (('1', '', 'Отрезок', 'На стороне', 'Полиуретан', '350 мм', 1),)
        result = self.analyze(rows, headers=(*HEADERS[:5], 'Длинна заготовки', *HEADERS[6:]))
        position, = result.positions
        self.assertEqual((position.nomenclature_type, position.nomenclature_id, position.consumption),
                         ('goods', goods.pk, Decimal('0.35')))

    def test_defaults_length_to_mm_and_preserves_unknown_operation_source(self):
        headers = (*HEADERS[:5], 'Длинна заготовки', *HEADERS[6:])
        rows = ((*ROWS[2][:3], 'Токарные работы, Неизвестно', *ROWS[2][4:]),)
        result = self.analyze((ROWS[0], ROWS[1], *rows), headers=headers)
        self.assertTrue(result.can_import)
        self.assertEqual(result.unrecognized_operations[0].row, 4)
        part = self.create(result).parts.get()
        self.assertEqual(part.material_consumption, Decimal('0.350'))
        self.assertEqual(part.excel_source['length'], '350')
        self.assertIn('Неизвестно', part.excel_source['work'])

    def test_missing_parent_duplicate_and_numeric_position(self):
        rows = (ROWS[2], ROWS[2], (1.1, 'X', 'Деталь', 'Лазер', '', '', 1),
                ('5.1', 'Y', 'Деталь', 'Лазер', '', '', 1))
        result = self.analyze(rows)
        self.assertFalse(result.can_import)
        self.assertTrue({'missing_parent', 'duplicate_number', 'numeric_number'}
                        .issubset(issue.code for issue in result.errors))
        with self.assertRaises(EquipmentServiceError):
            self.create(result)

    def test_purchased_branch_is_excluded_without_double_counting_and_retains_rows_in_preview(self):
        rows = (
            ('1', 'Д-00 СБ', 'Рама', '', '', '', 3),
            ('1.1', '', self.goods.name, 'Покупная позиция', '', '', 2),
            ('1.1.1', '', 'Внутренняя часть', '', '', '', 20),
            ('1.1.1.1', '', self.goods.name, 'Покупная позиция', '', '', 2),
            ('1.1.2', '', 'Штифт', 'УДАЛИТЬ', '', '', 1),
            ('1.10', '', self.goods.name, 'Покупная позиция', '', '', 1),
        )
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual([item.number for item in result.deletion_rows], ['1.1.2'])
        self.assertEqual([(item.source.number, item.purchased_number) for item in result.purchased_descendants],
                         [('1.1.1', '1.1'), ('1.1.2', '1.1'), ('1.1.1.1', '1.1')])
        version = self.create(result)
        self.assertEqual(version.purchased_components.count(), 2)
        self.assertFalse(version.parts.exists())
        report = component_report(actor=self.actor, version_id=version.pk)
        self.assertTrue(report.is_complete)
        self.assertEqual((report.requirements[0].quantity, report.requirements[0].unit), (Decimal('9'), 'pcs'))

    def test_purchased_work_requires_review_and_does_not_discard_children(self):
        for work, child_work in (('Покупная позиция, Доработка', ''), ('Покупная позиция', 'Слесарные работы')):
            with self.subTest(work=work, child_work=child_work):
                rows = (('1', '', 'Устройство', work, '', '', 1),
                        ('1.1', '', 'Кронштейн', child_work, '', '', 1))
                result = self.analyze(rows)
                self.assertFalse(result.can_import)
                self.assertFalse(result.purchased_descendants)
                self.assertEqual([item.source.number for item in result.positions], ['1', '1.1'])
                warning, = [issue for issue in result.warnings if issue.code == 'purchase_requires_review']
                self.assertEqual((warning.row, warning.number), (2, '1'))
                self.assertIn(f'строке {3 if child_work else 2}', warning.message)
                self.assertEqual(result.positions[1].source.work, child_work)

    def test_marked_leaf_is_removed_but_active_child_of_deleted_node_blocks_import(self):
        root = ('1', 'Д-00 СБ', 'Заменить', 'УДАЛИТЬ', '', '', '')
        deleted = ('1.1', '', 'Штифт', 'УДАЛИТЬ', '', '', '')
        position = ('2', '', 'Кронштейн', 'Лазер', '', '', 1)
        result = self.analyze((root, deleted, position))
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual([row.number for row in result.deletion_rows], ['1', '1.1'])
        blocked = self.analyze((root, deleted, ('1.1.1', *position[1:]), position))
        self.assertFalse(blocked.can_import)
        issue, = blocked.errors
        self.assertEqual((issue.code, issue.row, issue.number), ('deleted_parent', 4, '1.1.1'))
        with self.assertRaises(EquipmentServiceError):
            self.create(blocked)

    def test_unspecified_quantities_are_per_parent_and_conflicting_header_is_rejected(self):
        unspecified = (*HEADERS[:6], 'Количество', *HEADERS[7:])
        result = self.analyze(ROWS[:3], headers=unspecified)
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual([item.quantity for item in result.positions], [2, 3, 4])
        version = self.create(result)
        material = material_requirements(actor=self.actor, version_id=version.pk).requirements[0]
        self.assertEqual(material.quantity, Decimal('8.400'))
        conflicting = (*HEADERS[:6], 'Количество на оборудование', *HEADERS[7:])
        self.assertIn('conflicting_header', {issue.code for issue in self.analyze(headers=conflicting).errors})

    def test_zero_blank_and_dash_are_null_and_positive_length_is_kept_without_material_link(self):
        values = (0, '0,0', '', '-', '0 мм', '75')
        rows = tuple((str(number), '', f'Деталь {number}', 'Лазер', '', length, 1)
                     for number, length in enumerate(values, start=1))
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual({item.code for item in result.warnings}, {'unlinked_material'})
        version = self.create(result)
        self.assertEqual(list(version.parts.values_list('material_consumption', flat=True)),
                         [None] * 5 + [Decimal('0.075')])

    def test_purchase_units_default_to_pieces_support_m_and_kg_and_report_conflict(self):
        metre_goods = GoodsNomenclature.objects.create(kind=GoodsKind.objects.get(name='Шланг'), name='Кабель')
        kg_kind = GoodsKind.objects.create(name='Весовые позиции', unit='kg')
        kg_goods = GoodsNomenclature.objects.create(kind=kg_kind, name='Порошок')
        rows = (
            ('1', '', metre_goods.name, 'Покупная позиция', '', '', 3),
            ('2', '', metre_goods.name, 'Покупная позиция', '', '', '2,5', 'м'),
            ('3', '', kg_goods.name, 'Покупная позиция', '', '', '1,25', 'кг'),
        )
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        issue, = result.warnings
        self.assertEqual((issue.code, issue.number), ('component_unit', '1'))
        version = self.create(result)
        report = component_report(actor=self.actor, version_id=version.pk)
        self.assertEqual({item.unit: item.quantity for item in report.requirements},
                         {'m': Decimal('2.5'), 'kg': Decimal('1.25')})
        self.assertEqual(report.unlinked_components[0].unit, 'pcs')
        fractional = (*rows[0][:6], '1,5')
        self.assertEqual(self.analyze((fractional,)).errors[0].code, 'fractional_count')

    def test_pneumatics_uses_existing_fitting_area_and_fixed_description(self):
        rows = (ROWS[0], ('1.1', '', 'Распределитель', 'Пневматика', '', '', 3))
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        self.assertFalse(result.unrecognized_operations)
        areas = ProductionArea.objects.count()
        version = self.create(result)
        summary, = production_area_summary(actor=self.actor, version_id=version.pk)
        self.assertEqual(summary.area_id, ProductionArea.objects.get(code='fitting').pk)
        self.assertEqual(summary.parts[0].operations[0].description, 'Сборка пневматики')
        self.assertEqual(summary.total_operation_executions, 6)
        self.assertEqual(ProductionArea.objects.count(), areas)

    def test_unbounded_hierarchy_is_ordered_parent_first(self):
        rows = tuple(
            ('.'.join(['1'] * depth), 'И-00 СБ', f'Узел {depth}', '', '', '', 1)
            for depth in range(24, 0, -1)
        )
        result = self.analyze(rows)
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual(result.statistics['max_depth'], 24)
        self.assertEqual(self.create(result).assembly_units.get(name='Узел 24').parent.name, 'Узел 23')

    def test_reanalyzes_corrected_type_quantity_parent_area_and_material_without_changing_source(self):
        rows = (
            ('1', '', 'Группа', '', '', '', 2),
            ('1.1', '', 'Вставка', 'Неизвестная работа', 'Исходный материал', 350, ''),
            ('2', '', 'Корпус в сборе', '', '', '', 3),
        )
        original = self.analyze(rows)
        self.assertFalse(original.can_import)
        fitting = ProductionArea.objects.get(code='fitting')
        corrections = (
            PositionCorrection(2, kind=PositionType.ASSEMBLY),
            PositionCorrection(3, kind=PositionType.PART, parent_row=4, quantity=Decimal('4'),
                               unit='шт', area_id=fitting.pk, metal_nomenclature_id=self.metal.pk),
        )
        with CaptureQueriesContext(connection) as queries:
            result = reanalyze_excel(original, actor=self.actor, corrections=corrections)
        self.assertTrue(all(query['sql'].startswith('SELECT') for query in queries.captured_queries))
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual(result.workbook, original.workbook)
        self.assertFalse(result.unrecognized_operations)
        self.assertEqual(result.corrections, corrections)
        version = self.create(result)
        part = version.parts.get()
        self.assertEqual((part.quantity, part.assembly_unit.name, part.metal_nomenclature_id),
                         (4, 'Корпус в сборе', self.metal.pk))
        self.assertEqual((part.excel_source['quantity'], part.excel_source['unit']), ('', ''))
        self.assertEqual(part.excel_source['material'], 'Исходный материал')
        self.assertEqual(part.excel_source['corrections'], corrections[1].as_data())
        self.assertEqual(part.operations.get().area_id, fitting.pk)
        self.assertEqual(material_requirements(actor=self.actor, version_id=version.pk).requirements[0].quantity, Decimal('4.2'))

    def test_rework_keeps_child_branch_and_procures_one_item_per_assembly(self):
        rows = (
            ('1', 'Д-00 СБ', 'Рама', '', '', '', 2),
            ('1.1', '', self.goods.name, 'Покупная позиция', '', '', 3),
            ('1.1.1', '', 'Накладка', 'Лазер', '', '', 2),
        )
        fitting = ProductionArea.objects.get(code='fitting')
        corrections = (PositionCorrection(3, kind=PositionType.PURCHASED, requires_rework=True,
                                          area_id=fitting.pk, goods_nomenclature_id=self.goods.pk),)
        result = self.analyze(rows, corrections=corrections)
        self.assertTrue(result.can_import, result.errors)
        self.assertFalse(result.purchased_descendants)
        self.assertEqual((result.statistics['assemblies'], result.statistics['purchased']), (2, 1))
        version = self.create(result)
        component = version.purchased_components.get()
        wrapper = component.assembly_unit
        self.assertEqual((component.quantity, wrapper.quantity, wrapper.parent.quantity), (1, 3, 2))
        self.assertEqual(version.parts.get().assembly_unit_id, wrapper.pk)
        self.assertEqual(component_report(actor=self.actor, version_id=version.pk).requirements[0].quantity, Decimal('6'))
        areas = {item.area_id: item for item in production_area_summary(actor=self.actor, version_id=version.pk)}
        self.assertEqual(areas[fitting.pk].total_operation_executions, 6)
        self.assertEqual(areas[fitting.pk].assemblies[0].operations[0].description, 'Доработка покупного изделия')

    def test_declaring_whole_purchase_requires_a_decision_and_checks_edited_children(self):
        rows = (
            ('1', '', 'Изделие с составом', '', '', '', 2),
            ('1.1', '', 'Накладка', 'Лазер', '', '', 2),
            ('1.2', '', 'Крепление', '', '', '', 1),
        )
        purchase = PositionCorrection(2, kind=PositionType.PURCHASED)
        self.assertFalse(self.analyze(rows, corrections=(purchase,)).can_import)
        whole = PositionCorrection(2, kind=PositionType.PURCHASED, requires_rework=False)
        child_edit = PositionCorrection(3, quantity=5)
        conflict = self.analyze(rows, corrections=(whole, child_edit))
        self.assertIn('suppressed_correction', {issue.code for issue in conflict.errors})
        moved = PositionCorrection(3, quantity=5, parent_row=0)
        result = self.analyze(rows, corrections=(whole, moved))
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual([(entry.source.row, entry.purchased_row) for entry in result.purchased_descendants], [(4, 2)])
        version = self.create(result)
        self.assertIsNone(version.parts.get().assembly_unit_id)
        self.assertEqual(version.purchased_components.count(), 1)
        excluded, = version.excel_import_exclusions
        self.assertEqual((excluded['source']['number'], excluded['reasons'], excluded['purchased_row']),
                         ('1.2', ['purchased'], 2))

    def test_excluding_parent_requires_resolving_children_and_preserves_exclusion_in_draft(self):
        rows = (
            ('1', 'Д-00 СБ', 'Рама', '', '', '', 1),
            ('1.1', '', 'Накладка', 'Лазер', '', '', 2),
            ('2', '', 'Деталь', 'УДАЛИТЬ', '', '', 1),
        )
        excluded = PositionCorrection(2, excluded=True)
        bad = self.analyze(rows, corrections=(excluded,))
        self.assertEqual([issue.code for issue in bad.errors], ['deleted_parent'])
        corrections = (excluded, PositionCorrection(3, parent_row=0),
                       PositionCorrection(4, excluded=False, kind=PositionType.PART))
        fixed = reanalyze_excel(bad, actor=self.actor, corrections=corrections)
        self.assertTrue(fixed.can_import, fixed.errors)
        version = self.create(fixed)
        self.assertFalse(version.assembly_units.exists())
        self.assertEqual(version.parts.count(), 2)
        entry, = version.excel_import_exclusions
        self.assertEqual(entry['source']['number'], '1')
        self.assertEqual(entry['corrections'], {'excluded': True})
        self.assertEqual(version.parts.get(name='Деталь').excel_source['work'], 'УДАЛИТЬ')
        copy = copy_equipment(source_version_id=version.pk, name='Копия с исключением', actor=self.actor)
        self.assertEqual(copy.excel_import_exclusions, version.excel_import_exclusions)

    def test_reparenting_rejects_cycles_missing_rows_and_a_part_as_parent(self):
        rows = ROWS[:3]
        cases = (
            ((PositionCorrection(2, parent_row=3),), 'parent_cycle'),
            ((PositionCorrection(3, parent_row=99),), 'missing_parent'),
            ((PositionCorrection(3, kind=PositionType.PART),), 'nonassembly_parent'),
        )
        for corrections, code in cases:
            with self.subTest(code=code):
                result = self.analyze(rows, corrections=corrections)
                self.assertFalse(result.can_import)
                self.assertIn(code, {issue.code for issue in result.errors})

    def test_manual_quantity_repairs_missing_formula_cache_and_keeps_raw_value(self):
        rows = (('1', '', 'Деталь', 'Лазер', '', '', ('1+1', None)),)
        original = self.analyze(rows)
        self.assertIn('missing_formula_cache', {issue.code for issue in original.errors})
        result = reanalyze_excel(original, actor=self.actor, corrections=(PositionCorrection(2, quantity=2),))
        self.assertTrue(result.can_import, result.errors)
        self.assertEqual((result.positions[0].source.quantity, result.positions[0].quantity), ('', Decimal('2')))

    def test_manual_units_and_lookups_are_validated_and_rechecked_before_writing(self):
        rows = (('1', '', 'Покупной материал', 'Покупная позиция', '', '', 1),)
        fitting = ProductionArea.objects.get(code='fitting')
        corrections = (PositionCorrection(2, requires_rework=True, area_id=fitting.pk,
                                          goods_nomenclature_id=self.goods.pk),)
        result = self.analyze(rows, corrections=corrections)
        self.assertTrue(result.can_import, result.errors)
        ProductionArea.objects.filter(pk=fitting.pk).update(is_active=False)
        with self.assertRaises(EquipmentServiceError):
            self.create(result)
        self.assertFalse(Equipment.objects.exists())
        for correction, code in (
            (PositionCorrection(2, goods_nomenclature_id=99999), 'invalid_nomenclature'),
            (PositionCorrection(2, unit='м', requires_rework=True), 'invalid_rework_unit'),
            (PositionCorrection(2, unit='ящик'), 'invalid_correction_unit'),
            (PositionCorrection(2, requires_rework=True), 'missing_rework_operation'),
        ):
            with self.subTest(code=code):
                analysis = self.analyze(rows, corrections=(correction,))
                self.assertIn(code, {issue.code for issue in analysis.errors})
        mismatch = self.analyze(rows, corrections=(PositionCorrection(2, unit='м',
                                                                      goods_nomenclature_id=self.goods.pk),))
        self.assertTrue(mismatch.can_import, mismatch.errors)
        self.assertIn('component_unit', {issue.code for issue in mismatch.warnings})
        self.assertIsNone(self.create(mismatch).purchased_components.get().goods_nomenclature_id)

    def test_no_creation_permission(self):
        user = get_user_model().objects.create_user(username='reader')
        Employment.objects.create(user=user, hire_date=date(2026, 1, 1))
        user.refresh_from_db()
        self.assertTrue(user.is_active)
        with self.assertRaises(PermissionDenied):
            self.create(self.analyze(), actor=user)
        with self.assertRaises(PermissionDenied):
            analyze_excel(workbook(), filename='report.xlsx', actor=user)
        with self.assertRaises(PermissionDenied):
            reanalyze_excel(self.analyze(), corrections=(), actor=user)
        self.assertFalse(Equipment.objects.exists())

    def test_preview_is_bound_to_its_author_and_revocation_is_immediate(self):
        other = get_user_model().objects.create_user(username='other-importer')
        hire(other, self.position)
        analysis = self.analyze()
        with self.assertRaises(PermissionDenied):
            reanalyze_excel(analysis, corrections=(PositionCorrection(2, quantity=1),), actor=other)
        with self.assertRaises(PermissionDenied):
            self.create(analysis, actor=other)
        self.assertTrue(self.actor.has_perm(f'equipment.{CREATE_TEMPLATES}'))
        self.position.group.permissions.remove(Permission.objects.get(
            content_type__app_label='equipment', codename=CREATE_TEMPLATES,
        ))
        self.assertTrue(self.actor.has_perm(f'equipment.{CREATE_TEMPLATES}'))
        with self.assertRaises(PermissionDenied):
            self.create(analysis)
        with self.assertRaises(PermissionDenied):
            reanalyze_excel(analysis, corrections=(), actor=self.actor)
        self.assertFalse(Equipment.objects.exists())
        self.assertFalse(EquipmentVersion.objects.exists())

    def test_import_cannot_assign_another_employee(self):
        other = get_user_model().objects.create_user(username='other-designer')
        hire(other, self.position)
        analysis = self.analyze()
        with self.assertRaises(PermissionDenied):
            create_draft_from_excel(
                analysis=analysis, name='Модель', category_id=self.category.pk,
                actor=self.actor, responsible_designer_id=other.pk,
            )
        self.assertFalse(Equipment.objects.exists())
        self.assertFalse(analyze_excel(BytesIO(b'broken'), filename='bad.xlsx', actor=self.actor).can_import)

    def test_rolls_back_all_objects_on_late_failure(self):
        result = self.analyze()

        def save(version, position, parent_id, analysis):
            if position.number == '1.1.2':
                self.assertTrue(version.assembly_units.exists())
                self.assertTrue(version.parts.exists())
                raise EquipmentServiceError('Поздняя ошибка')
            return _save_imported_position(version, position, parent_id, analysis)

        with patch('equipment.services.excel_import.importer._save_imported_position', side_effect=save):
            with self.assertRaisesMessage(EquipmentServiceError, 'Поздняя ошибка'):
                self.create(result)
        self.assertFalse(Equipment.objects.exists())
        self.assertFalse(EquipmentVersion.objects.exists())

    def test_stale_preview_and_duplicate_equipment_do_not_modify_data(self):
        result = self.analyze()
        area = ProductionArea.objects.get(code='turning')
        ProductionArea.objects.filter(pk=area.pk).update(is_active=False)
        with self.assertRaises(EquipmentServiceError):
            self.create(result)
        self.assertFalse(Equipment.objects.exists())
        current = self.analyze()
        first = self.create(current)
        with self.assertRaises(ValidationError):
            self.create(current)
        self.assertEqual(list(EquipmentVersion.objects.values_list('pk', flat=True)), [first.pk])

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from equipment.models import Equipment, EquipmentCategory, EquipmentChangeLog, EquipmentVersion
from equipment.models import ExcelImportSession, ProductionArea
from equipment.permissions import CHIEF_DESIGNER, DESIGNER
from equipment.services.calculations import component_report, material_requirements, production_area_summary
from equipment.services.excel_import.preview import preview_reports
from equipment.services.excel_import.session import decode_analysis, reference_objects
from warehouse.models import GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, MetalMovement, MetalPiece
from warehouse.models import MaterialMark, MaterialType, MetalKind, MetalNomenclature

from .access_fixtures import create_position, hire
from .test_excel_import import ROWS, workbook


START = reverse('equipment:excel_import')


def create_importer(role=DESIGNER, username='excel-interface'):
    user = get_user_model().objects.create_user(username=username)
    position = create_position(role, name='Должность ' + username)
    hire(user, position)
    return user, position


def start(client, category, *, designer=None, rows=ROWS, extension='xlsx', file=None, name='Учебный станок'):
    if file is None:
        file = workbook(rows, extension=extension).getvalue()
    return client.post(START, {
        'name': name, 'category': category.pk, 'responsible_designer': designer.pk if designer else '',
        'icon': 'settings', 'description': 'Описание', 'notes': 'Примечание',
        'workbook': SimpleUploadedFile('Отчёт.' + extension, file),
    })


def action(client, data, operation, **fields):
    return client.post(data['url'] + 'action/', {'action': operation, 'revision': data['revision'], **fields})


class ImportPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor, cls.position = create_importer()
        cls.category = EquipmentCategory.objects.create(name='Учебное оборудование')
        cls.goods = GoodsNomenclature.objects.create(
            name='Тестовый клапан', kind=GoodsKind.objects.get(name='Крепёж'),
        )
        material_type = MaterialType.objects.create(name='Тестовый сплав')
        mark = MaterialMark.objects.create(name='Тестовая марка', material_type=material_type)
        cls.metal = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Круг'), type=material_type, mark=mark, diameter_mm=20,
        )

    def setUp(self):
        self.client.force_login(self.actor)

    def upload(self, **kwargs):
        response = start(self.client, self.category, designer=self.actor, **kwargs)
        self.assertEqual(response.status_code, 201, response.content[:500])
        return response.json()

    def test_access_catalog_csrf_revocation_and_session_ownership(self):
        page = self.client.get(START)
        self.assertContains(page, 'Производственный отчёт')
        self.assertContains(self.client.get(reverse('equipment:catalog')), START)
        self.assertNotContains(page, 'equipment-category-toggle')
        data = self.upload()
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.actor)
        self.assertEqual(action(strict, data, 'confirm').status_code, 403)
        outsider, _ = create_importer(username='other')
        self.client.force_login(outsider)
        for suffix in ('', 'summary/', 'nomenclature/'):
            self.assertEqual(self.client.get(data['url'] + suffix).status_code, 404)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 404)
        self.assertNotContains(self.client.get(START), data['url'])
        self.client.force_login(self.actor)
        self.position.group.permissions.clear()
        self.assertEqual(self.client.get(START).status_code, 403)
        self.assertEqual(self.client.get(data['url']).status_code, 403)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 403)
        self.assertFalse(Equipment.objects.exists())

    def test_category_component_and_assignment_choices(self):
        chief, _ = create_importer(CHIEF_DESIGNER, 'chief')
        self.client.force_login(chief)
        self.assertContains(self.client.get(START), 'equipment-category-toggle')
        self.assertEqual(self.client.post(reverse('equipment:create_category'), {
            'name': 'Добавленная категория', 'icon': 'settings',
        }).status_code, 201)
        self.assertEqual(start(self.client, self.category, designer=chief).status_code, 400)
        self.assertEqual(start(self.client, self.category, designer=self.actor).status_code, 201)

    def test_upload_and_resume_both_formats_without_catalog_or_warehouse_writes(self):
        for extension in ('xlsx', 'xlsm'):
            with self.subTest(extension=extension):
                contents = workbook(extension=extension).getvalue()
                data = self.upload(extension=extension, file=contents)
                session = ExcelImportSession.objects.get(filename='Отчёт.' + extension)
                self.assertEqual(bytes(session.workbook), contents)
                self.assertEqual(self.client.get(data['url']).status_code, 200)
                self.assertContains(self.client.get(data['url']), 'import-initial-state')
                self.assertContains(self.client.get(START), data['url'])
                self.assertEqual(data['rows'][2]['depth'], 2)
                self.assertEqual(data['stats']['norms'][1], 1)
                self.assertEqual(data['stats']['source_positions'][1], len(ROWS))
                self.assertTrue(data['warnings'])
                self.assertFalse(Equipment.objects.exists())

    def test_unsupported_corrupted_unrecognized_and_oversized_workbooks(self):
        for extension, content, message in (
            ('xls', b'unsupported', 'Поддерживаются'),
            ('xlsx', b'broken', 'повреждён'),
            ('xlsx', workbook(headers=('Неизвестный заголовок',)).getvalue(), 'Заголовки'),
        ):
            with self.subTest(extension=extension, message=message):
                response = start(self.client, self.category, extension=extension, file=content)
                self.assertEqual(response.status_code, 400)
                self.assertIn(message, response.json()['message'])
        with patch('equipment.import_views.MAX_FILE_BYTES', 10):
            self.assertIn('предел', start(self.client, self.category).json()['message'])
        self.assertFalse(ExcelImportSession.objects.exists())

    def test_critical_positions_branch_changes_stale_revision_and_reset(self):
        data = self.upload(rows=(
            ('1', '', 'Неоднозначный узел', '', 'Материал без операций', '', 1),
            ('1.1', '', 'Дочерняя деталь', 'Лазер', '', '', 2),
        ))
        self.assertFalse(data['canImport'])
        self.assertEqual(data['stats']['manual'][1], 1)
        self.assertEqual(data['stats']['errors'][1], 2)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 409)
        corrected = action(self.client, data, 'correct', row=2, kind='assembly').json()
        self.assertTrue(corrected['canImport'])
        self.assertEqual(corrected['rows'][1]['parent'], 2)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 409)
        moved = action(self.client, corrected, 'correct', row=3, parent_row=0, quantity='3').json()
        self.assertIsNone(moved['rows'][1]['parent'])
        self.assertEqual(moved['rows'][1]['quantity'], '3')
        cyclic = action(self.client, moved, 'correct', row=2, kind='assembly', parent_row=2).json()
        self.assertIn('parent_cycle', {issue['code'] for issue in cyclic['errors']})
        self.assertEqual(len(cyclic['rows']), 2)
        reset = action(self.client, cyclic, 'reset', row=2).json()
        self.assertEqual(reset['rows'][0]['edit'], {})
        self.assertFalse(reset['canImport'])

    def test_exclusion_requires_resolving_children_and_keeps_source(self):
        data = self.upload(rows=ROWS[:3])
        excluded = action(self.client, data, 'correct', row=3, excluded='true').json()
        self.assertFalse(excluded['canImport'])
        self.assertEqual(excluded['stats']['excluded'][1], 1)
        self.assertIn('deleted_parent', {item['code'] for item in excluded['errors']})
        moved = action(self.client, excluded, 'correct', row=4, parent_row=2).json()
        self.assertTrue(moved['canImport'])
        self.assertEqual(action(self.client, moved, 'confirm').status_code, 200)
        version = EquipmentVersion.objects.get()
        self.assertEqual(version.excel_import_exclusions[0]['reasons'], ['manual'])
        self.assertEqual(version.parts.get().excel_source['corrections'], {'parent_row': 2})

    def test_material_suggestions_search_manual_link_and_explicit_unlink(self):
        data = self.upload()
        search_url = data['url'] + 'nomenclature/'
        suggestions = self.client.get(search_url, {'revision': 1, 'row': 4}).json()['items']
        self.assertEqual(suggestions[0][:2], ['metal', self.metal.pk])
        search = self.client.get(search_url, {'revision': 1, 'q': '20 тестовая марка'}).json()['items']
        self.assertEqual(search, suggestions)
        linked = action(self.client, data, 'correct', row=6, metal_nomenclature_id=self.metal.pk).json()
        self.assertEqual(linked['stats']['unlinked_materials'][1], 0)
        unlinked = action(self.client, linked, 'correct', row=4, unlinked='true').json()
        self.assertTrue(unlinked['canImport'])
        self.assertEqual(unlinked['stats']['unlinked_materials'][1], 1)
        self.assertEqual(action(self.client, unlinked, 'confirm').status_code, 200)
        part = EquipmentVersion.objects.get().parts.get(name='Шток')
        self.assertIsNone(part.metal_nomenclature_id)
        self.assertTrue(part.excel_source['corrections']['unlinked'])
        self.assertIn('Круг', part.excel_source['material'])

    def test_preview_matches_draft_with_nested_parts_and_purchase_rework(self):
        rows = (*ROWS[:3], ('1.1.2', '', self.goods.name, 'Покупная позиция, Пневматика', '', '', 2))
        data = self.upload(rows=rows)
        fixed = action(self.client, data, 'correct', row=5, kind='purchased', requires_rework='true').json()
        self.assertTrue(fixed['canImport'])
        self.assertEqual(fixed['stats']['assemblies'][1], 3)
        response = self.client.get(fixed['url'] + 'summary/', {'revision': fixed['revision']})
        self.assertEqual(response.status_code, 200)
        self.assertIn('Предварительн', self.client.get(fixed['url']).content.decode())
        self.assertIn(self.goods.name, response.json()['html'])
        session = ExcelImportSession.objects.get()
        analysis = decode_analysis(session.analysis, self.actor.pk)
        preview = preview_reports(analysis, reference_objects(analysis))
        self.assertEqual(preview['materials'][0].quantity, Decimal('8.4'))
        self.assertEqual(preview['purchases'][0].quantity, 12)

        warehouse_models = (GoodsNomenclature, MetalNomenclature, GoodsMovement, MetalMovement, GoodsPiece, MetalPiece)
        warehouse_before = [list(model.objects.values()) for model in warehouse_models]
        result = action(self.client, fixed, 'confirm')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(action(self.client, fixed, 'confirm').json(), result.json())
        self.assertRedirects(self.client.get(fixed['url']), result.json()['redirect'])
        version = EquipmentVersion.objects.get()
        self.assertEqual((version.number, version.status), ('1.0', EquipmentVersion.Status.DRAFT))
        self.assertEqual((version.description, version.notes, version.equipment.icon), ('Описание', 'Примечание', 'settings'))
        material = material_requirements(version_id=version.pk, actor=self.actor).requirements
        purchases = component_report(version_id=version.pk, actor=self.actor).requirements
        production = production_area_summary(version_id=version.pk, actor=self.actor)
        self.assertEqual([group.quantity for group in preview['materials']], [group.quantity for group in material])
        self.assertEqual([group.quantity for group in preview['purchases']], [group.quantity for group in purchases])
        self.assertEqual([(group.area_id, group.total_operation_executions) for group in preview['production']],
                         [(group.area_id, group.total_operation_executions) for group in production])
        self.assertEqual(warehouse_before, [list(model.objects.values()) for model in warehouse_models])
        logged = EquipmentChangeLog.objects.get(action='import_excel')
        self.assertEqual(logged.actor, self.actor)
        self.assertEqual(logged.new_values['filename'], 'Отчёт.xlsx')
        self.assertEqual(logged.new_values['corrected_rows'], 1)
        self.assertIsNone(ExcelImportSession.objects.get().workbook)

    def test_catalog_changes_require_reconfirmation_and_archived_category_can_be_replaced(self):
        data = self.upload()
        ProductionArea.objects.filter(code='turning').update(name='Переименованный участок')
        changed = action(self.client, data, 'confirm')
        self.assertEqual(changed.status_code, 409)
        self.assertIn('Производственные участки', ' '.join(changed.json()['changes']))
        refreshed = changed.json()['state']
        GoodsNomenclature.objects.filter(pk=self.goods.pk).update(name='Другое комплектующее')
        changed = action(self.client, refreshed, 'confirm')
        self.assertEqual(changed.status_code, 409)
        self.assertGreater(changed.json()['state']['stats']['unlinked_components'][1], 1)
        refreshed = changed.json()['state']
        EquipmentCategory.objects.filter(pk=self.category.pk).update(is_active=False)
        self.assertEqual(action(self.client, refreshed, 'confirm').status_code, 409)
        self.assertFalse(Equipment.objects.exists())
        category = EquipmentCategory.objects.create(name='Действующая категория')
        replacement = action(self.client, refreshed, 'details', name='Исправленный шаблон', category=category.pk,
                             responsible_designer=self.actor.pk).json()
        self.assertEqual(action(self.client, replacement, 'confirm').status_code, 200)

    def test_confirmation_is_atomic_and_name_is_checked_again(self):
        data = self.upload()
        with patch('equipment.services.excel_import.importer._save_imported_position',
                   side_effect=ValidationError('Сбой записи позиции')):
            self.assertEqual(action(self.client, data, 'confirm').status_code, 409)
        self.assertFalse(Equipment.objects.exists())
        self.assertFalse(EquipmentChangeLog.objects.exists())
        self.assertFalse(ExcelImportSession.objects.get().completed)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 200)
        duplicate = start(self.client, self.category, designer=self.actor)
        self.assertEqual(duplicate.status_code, 400)
        self.assertIn('name', duplicate.json()['fields'])

    def test_cancel_expiration_and_cleanup_remove_workbook(self):
        data = self.upload()
        self.assertEqual(action(self.client, data, 'cancel').status_code, 200)
        self.assertFalse(ExcelImportSession.objects.exists())
        data = self.upload()
        ExcelImportSession.objects.update(touched_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(self.client.get(data['url']).status_code, 404)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 404)
        self.upload(name='Действующая сессия')
        call_command('cleanup_excel_imports', stdout=StringIO())
        session = ExcelImportSession.objects.get()
        self.assertEqual(session.details['name'], 'Действующая сессия')
        self.assertTrue(session.workbook)

    def test_large_report_analysis_and_correction_have_bounded_queries(self):
        with CaptureQueriesContext(connection) as small:
            data = self.upload(name='Небольшой отчёт')
        rows = (ROWS[0], *(('1.' + str(pk), '', 'Деталь', 'Лазер', '', '', 2) for pk in range(1, 1501)))
        with CaptureQueriesContext(connection) as large:
            data = self.upload(rows=rows, name='Большой отчёт')
        self.assertEqual(len(data['rows']), 1501)
        self.assertLessEqual(len(large), len(small) + 2)
        with CaptureQueriesContext(connection) as queries:
            edited = action(self.client, data, 'correct', row=1502, quantity='3')
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()['rows'][-1]['quantity'], '3')
        self.assertLess(len(queries), 30)


class ConcurrentImportTests(TransactionTestCase):
    def test_two_confirmations_create_one_draft(self):
        actor, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Конкурентный импорт')
        self.client.force_login(actor)
        data = start(self.client, category, designer=actor, rows=ROWS[:3]).json()
        ready = Barrier(2, timeout=10)

        def confirm():
            close_old_connections()
            try:
                client = Client()
                client.cookies = self.client.cookies.copy()
                ready.wait()
                response = action(client, data, 'confirm')
                return response.status_code, response.json()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            concurrent = [pool.submit(confirm) for _ in range(2)]
            responses = [job.result(timeout=30) for job in concurrent]
        # SQLite с общей БД в памяти может сразу вернуть SQLITE_LOCKED.
        completed = []
        for status, result in responses:
            if status == 409:
                self.assertIn('База завершает другую запись', result['message'])
                retry = action(self.client, data, 'confirm')
                status, result = retry.status_code, retry.json()
            completed.append((status, result))
        first, second = completed
        self.assertEqual(first[0], 200)
        self.assertEqual(first, second)
        self.assertEqual(EquipmentVersion.objects.count(), 1)
        self.assertEqual(EquipmentChangeLog.objects.filter(action='import_excel').count(), 1)

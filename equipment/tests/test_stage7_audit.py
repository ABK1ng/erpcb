from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils.html import escape
from PIL import Image

from custom_user.models import Position
from equipment.models import EquipmentCategory, EquipmentVersion, ExcelImportSession
from equipment.permissions import CHIEF_DESIGNER
from equipment.services.calculations import component_report, material_requirements
from equipment.services.equipment import create_equipment, update_equipment
from equipment.services.exceptions import RevisionConflict
from equipment.services.excel_import import analyze_excel, create_draft_from_excel
from equipment.services.lifecycle import submit_for_approval
from equipment.services.parts import add_part, delete_part
from equipment.urls import urlpatterns
from warehouse.models import MaterialGradeMatch, MaterialMark, MaterialType
from warehouse.services.material_matches import save_grade_match

from .access_fixtures import hire
from .test_excel_import import workbook
from .test_import_views import action, create_importer, start
from .test_repeat_excel_import import published, reviewed, seed, upload


class CompositionAuditTests(TestCase):
    def test_all_equipment_and_grade_routes_require_admission(self):
        foreign = get_user_model().objects.create_user(username='audit-unassigned')
        hire(foreign, Position.objects.create(name='Оператор контрольного стенда'))
        denied = Client()
        denied.force_login(foreign)
        session_id = '00000000-0000-4000-8000-000000000001'
        routes = {
            'catalog': (), 'catalog_results': (), 'deleted_draft_histories': (), 'excel_import': (),
            'excel_import_session': (session_id,), 'excel_import_action': (session_id,),
            'excel_import_summary': (session_id,), 'excel_import_nomenclature': (session_id,),
            'references': (), 'create_category': (), 'reference_create': ('categories', 'add'),
            'reference_change': ('categories', 1, 'edit'), 'detail': (1,), 'assign_designer': (1,),
            'update_icon': (1,), 'photo': (1, 'full'), 'history': (1,), 'history_results': (1,),
            'history_entry': (1, 1), 'version_detail': (1, 1), 'structure': (1, 1),
            'excel_import_version': (1, 1, 'replace'), 'version_action': (1, 1, 'approve'),
            'report_detail': (1, 1, 'purchase', 'source-1'), 'nomenclature': (1, 1),
            'model_editor': (1, 1, 'edit'), 'position_add': (1, 1, 'part', 'add'),
            'position_editor': (1, 1, 'part', 1, 'edit'),
        }
        self.assertEqual(set(routes), {pattern.name for pattern in urlpatterns})
        only_post = {'excel_import_action', 'create_category', 'assign_designer', 'update_icon'}
        urls = [
            (reverse('equipment:' + name, args=args), 'post' if name in only_post else 'get',
             404 if name.startswith('excel_import_') and name != 'excel_import_version' else 403)
            for name, args in routes.items()
        ]
        urls.extend((reverse('warehouse:' + name, args=args), 'get', 403) for name, args in (
            ('grade_matches', ()), ('grade_match_create', ()), ('grade_match_edit', (1,)),
        ))
        for url, method, expected in urls:
            with self.subTest(url=url):
                self.assertEqual(getattr(self.client, method)(url).status_code, 302)
                self.assertEqual(getattr(denied, method)(url).status_code, expected)

    def test_purchase_with_article_only_from_preview_to_published_report(self):
        designer, _ = create_importer()
        chief, _ = create_importer(CHIEF_DESIGNER, 'purchase-audit-chief')
        category = EquipmentCategory.objects.create(name='Закупка по артикулу')
        self.client.force_login(designer)
        rows = (('1', 'A-TEST-42', '', '', '', '', '2,125', 'м'),)
        response = start(self.client, category, designer=designer, rows=rows)
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertContains(self.client.get(data['url'] + 'summary/', {'revision': data['revision']}), 'A-TEST-42')
        response = action(self.client, data, 'confirm')
        self.assertEqual(response.status_code, 200, response.content)
        version = EquipmentVersion.objects.get()
        purchase = version.purchased_components.get()
        self.assertEqual((purchase.excel_source['name'], purchase.excel_source['drawing']), ('', 'A-TEST-42'))
        approved = published(version, chief)
        purchase.refresh_from_db()
        self.assertEqual(purchase.nomenclature_snapshot['name'], 'A-TEST-42')
        report = component_report(version_id=approved.pk, actor=chief)
        self.assertEqual(report.unlinked_components[0].quantity, Decimal('2.125'))
        detail = self.client.get(reverse('equipment:report_detail', args=[
            approved.equipment_id, approved.pk, 'purchase', f'source-{purchase.pk}',
        ]))
        self.assertEqual(detail.json()['title'], 'A-TEST-42')

    def test_fragment_escapes_position_names_in_html(self):
        designer, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Проверка отображения')
        draft = create_equipment(name='Модель отображения', category_id=category.pk, actor=designer)
        name = 'Деталь <А> & "Б"'
        add_part(version_id=draft.pk, expected_revision=1, actor=designer, name=name)
        self.client.force_login(designer)
        response = self.client.get(reverse('equipment:structure', args=[draft.equipment_id, draft.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn(escape(name), response.json()['overview'])
        self.assertNotIn(name, response.json()['overview'])

    def test_deep_import_keeps_exact_multiplier_without_ancestor_queries(self):
        actor, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Глубокая структура')
        depth = 1050
        rows = [
            ('.'.join(['1'] * level), f'СБ-{level} СБ', f'Узел {level}', '', '', '', 2)
            for level in range(1, depth + 1)
        ]
        rows.append(('.'.join(['1'] * (depth + 1)), 'Д-1', 'Деталь', 'Лазер', 'Круг 30 08Х18Н10', 125, 3))
        analysis = analyze_excel(workbook(rows), filename='audit.xlsx', actor=actor)
        self.assertTrue(analysis.can_import, analysis.errors[:5])
        with CaptureQueriesContext(connection) as queries:
            version = create_draft_from_excel(
                analysis=analysis, name='Многоуровневая модель', category_id=category.pk, actor=actor,
            )
        self.assertLess(len(queries), depth + 120)
        self.assertEqual(version.assembly_units.count(), depth)
        report = material_requirements(version_id=version.pk, actor=actor)
        expected = Decimal(f'{3 * 2 ** (depth - 3)}')
        self.assertEqual(report.unlinked_requirements[0][2], expected)


class ConcurrentAuditTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor == 'sqlite' and connection.creation.is_in_memory_db(connection.settings_dict['NAME']):
            self.skipTest('Для одновременных записей нужна файловая SQLite.')

    def run_concurrently(self, *operations):
        ready = Barrier(len(operations), timeout=10)

        def run(operation):
            try:
                ready.wait()
                return operation()
            except RevisionConflict:
                return 'conflict'
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(operations)) as pool:
            jobs = [pool.submit(run, operation) for operation in operations]
            return [job.result(timeout=30) for job in jobs]

    def test_independent_replacement_sessions_cannot_both_write_one_revision(self):
        designer, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Два отчёта')
        draft = seed(self.client, designer, category)
        jobs = []
        for _ in range(2):
            response = upload(self.client, draft)
            self.assertEqual(response.status_code, 201)
            data = response.json()
            jobs.append((data, reviewed(self.client, data)['comparison']))

        def confirm(job):
            client = Client()
            client.cookies = self.client.cookies.copy()
            data, digest = job
            return action(client, data, 'confirm', comparison=digest, replace_confirmed='yes').status_code

        self.assertCountEqual(self.run_concurrently(*(lambda job=job: confirm(job) for job in jobs)), [200, 409])
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 2)
        self.assertEqual(ExcelImportSession.objects.filter(completed=True, mode='replace').count(), 1)
        self.assertEqual(draft.change_log.filter(action='replace_draft_excel').count(), 1)

    def test_submission_and_repeat_import_cannot_write_the_same_revision(self):
        designer, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Согласование и импорт')
        draft = seed(self.client, designer, category)
        response = upload(self.client, draft)
        self.assertEqual(response.status_code, 201)
        data = response.json()
        digest = reviewed(self.client, data)['comparison']

        def confirm():
            client = Client()
            client.cookies = self.client.cookies.copy()
            return action(client, data, 'confirm', comparison=digest, replace_confirmed='yes').status_code

        def submit():
            submit_for_approval(version_id=draft.pk, expected_revision=draft.revision, actor=designer)
            return 'submitted'

        result = self.run_concurrently(confirm, submit)
        self.assertIn(result, ([200, 'conflict'], [403, 'submitted'], [409, 'submitted']))
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 2)
        imported = result[0] == 200
        self.assertEqual(draft.status, 'draft' if imported else 'pending')
        self.assertEqual(draft.change_log.filter(action='replace_draft_excel').exists(), imported)

    def test_concurrent_deletion_records_one_complete_history_entry(self):
        designer, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Два удаления')
        draft = create_equipment(name='Модель удаления', category_id=category.pk, actor=designer)
        part = add_part(version_id=draft.pk, expected_revision=1, actor=designer, name='Деталь для удаления')

        def delete():
            delete_part(version_id=draft.pk, part_id=part.pk, expected_revision=2, actor=designer)
            return 'deleted'

        self.assertCountEqual(self.run_concurrently(delete, delete), ['deleted', 'conflict'])
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 3)
        self.assertFalse(draft.parts.exists())
        event = draft.change_log.get(action='delete', object_id=part.pk)
        self.assertEqual(event.old_values['name'], part.name)

    def test_concurrent_photo_replacement_keeps_only_the_committed_files(self):
        designer, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Две фотографии')

        def photo(color):
            with BytesIO() as data:
                Image.new('RGB', (32, 24), color).save(data, format='PNG')
                return SimpleUploadedFile('audit.png', data.getvalue())

        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            draft = create_equipment(name='Модель фотографии', category_id=category.pk,
                                     actor=designer, photo=photo('black'))
            timestamp = draft.equipment.updated_at

            def replace(color):
                update_equipment(equipment_id=draft.equipment_id, version_id=draft.pk, expected_revision=1,
                                 expected_equipment_updated_at=timestamp, actor=designer, photo=photo(color))
                return 'replaced'

            self.assertCountEqual(self.run_concurrently(lambda: replace('red'), lambda: replace('blue')),
                                  ['replaced', 'conflict'])
            draft.refresh_from_db()
            self.assertEqual(draft.revision, 2)
            files = {path.relative_to(media).as_posix() for path in Path(media).rglob('*.webp')}
            self.assertEqual(files, {draft.equipment.photo.name, draft.equipment.photo_thumbnail.name})
            self.assertEqual(draft.change_log.filter(action='update_photo').count(), 2)

    def test_concurrent_grade_creation_keeps_one_mapping_and_one_event(self):
        chief, _ = create_importer(CHIEF_DESIGNER, 'grade-audit-chief')
        material_type = MaterialType.objects.create(name='Учебный сплав')
        target = MaterialMark.objects.create(name='Учебная складская марка', material_type=material_type)

        def create(grade):
            try:
                save_grade_match(actor=chief, source_grade=grade, target_mark=target)
            except ValidationError as exc:
                self.assertIn('source_grade', exc.message_dict)
                return 'duplicate'
            return 'created'

        self.assertCountEqual(self.run_concurrently(lambda: create('АУДИТ 42'), lambda: create('AУДИТ42')),
                              ['created', 'duplicate'])
        match = MaterialGradeMatch.objects.get(source_key='AYДИT42')
        self.assertEqual(match.changes.count(), 1)

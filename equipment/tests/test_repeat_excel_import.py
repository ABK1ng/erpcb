import json
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from equipment.models import EquipmentCategory, EquipmentChangeLog, EquipmentVersion, ExcelImportSession
from equipment.permissions import CHIEF_DESIGNER, CREATE_TEMPLATES
from equipment.services.equipment import create_equipment, delete_draft
from equipment.services.exceptions import EquipmentServiceError
from equipment.services.lifecycle import approve_version, return_for_revision, submit_for_approval
from equipment.services.parts import add_part
from warehouse.models import MaterialGradeMatch, MaterialMark

from .test_excel_import import ROWS, workbook
from .test_import_views import action, create_importer, start


ORIGINAL = (*ROWS[:4], ('2', 'К-90', 'Старая покупка', '', '', '', 1))
UPDATED = (ROWS[0], ROWS[1], (*ROWS[2][:2], 'Новый шток', *ROWS[2][3:6], 5), ROWS[3],
           ('3', 'К-91', 'Новая покупка', '', '', '', 3))


def version_url(version, mode='replace', *, equipment_id=None):
    return reverse('equipment:excel_import_version',
                   args=[equipment_id or version.equipment_id, version.pk, mode])


def upload(client, version, rows=UPDATED, mode='replace', **fields):
    return client.post(version_url(version, mode), {
        'workbook': SimpleUploadedFile('Новый состав.xlsx', workbook(rows).getvalue()), **fields,
    })


def summary(client, data):
    return client.get(data['url'] + 'summary/', {'revision': data['revision']})


def reviewed(client, data):
    response = summary(client, data)
    if response.status_code != 200:
        raise AssertionError(response.content[:1000])
    return response.json()


def positions(html):
    payload = re.search(r'<script id="comparison-positions" type="application/json">(.*?)</script>', html, re.S)
    return json.loads(payload.group(1))


def confirm(client, data, *, checked=True):
    return action(client, data, 'confirm', comparison=reviewed(client, data)['comparison'],
                  replace_confirmed='yes' if checked else '')


def published(version, actor):
    submit_for_approval(version_id=version.pk, expected_revision=version.revision, actor=actor)
    version.refresh_from_db()
    return approve_version(version_id=version.pk, expected_revision=version.revision, actor=actor)


def seed(client, actor, category):
    client.force_login(actor)
    response = start(client, category, designer=actor, rows=ORIGINAL)
    if response.status_code != 201:
        raise AssertionError(response.content[:1000])
    result = action(client, response.json(), 'confirm')
    if result.status_code != 200:
        raise AssertionError(result.content[:1000])
    return EquipmentVersion.objects.get()


class RepeatExcelImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor, cls.position = create_importer()
        cls.chief, _ = create_importer(CHIEF_DESIGNER, 'stage66-chief')
        cls.other, _ = create_importer(username='stage66-other')
        cls.category = EquipmentCategory.objects.create(name='Модели повторного импорта')
        cls.version = seed(Client(), cls.actor, cls.category)

    def setUp(self):
        self.client.force_login(self.actor)

    def open(self, rows=UPDATED, mode='replace', **fields):
        response = upload(self.client, self.version, rows, mode, **fields)
        self.assertEqual(response.status_code, 201, response.content[:1000])
        return response.json()

    def test_replace_retains_version_metadata_and_history_via_same_session(self):
        equipment = self.version.equipment
        equipment.photo, equipment.photo_thumbnail = 'existing/full.webp', 'existing/thumbnail.webp'
        equipment.save(update_fields=['photo', 'photo_thumbnail'])
        previous = self.version.parts.get()
        initial_pks = list(self.version.assembly_units.values_list('pk', flat=True))
        old_events = list(self.version.change_log.values_list('pk', flat=True))
        page = self.client.get(version_url(self.version))
        self.assertContains(page, 'Обновление состава черновика')
        self.assertNotContains(page, 'name="category"')
        data = self.open(name='Подмена', category='999', icon='trash', description='Подмена')
        self.assertContains(self.client.get(data['url']), 'Подтверждаю полную замену')
        self.assertEqual(action(self.client, data, 'confirm').status_code, 409)
        self.assertEqual(confirm(self.client, data, checked=False).status_code, 400)
        self.assertEqual(self.version.parts.get().pk, previous.pk)
        result = confirm(self.client, data)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['redirect'], reverse('equipment:version_detail',
                                                           args=[equipment.pk, self.version.pk]))
        version = EquipmentVersion.objects.get()
        self.assertEqual((version.pk, version.number, version.status, version.revision),
                         (self.version.pk, '1.0', 'draft', self.version.revision + 1))
        self.assertEqual((version.description, version.notes), ('Описание', 'Примечание'))
        self.assertEqual((version.equipment.name, version.equipment.category_id, version.equipment.responsible_designer_id,
                          version.equipment.photo.name, version.equipment.photo_thumbnail.name, version.equipment.icon),
                         (equipment.name, self.category.pk, self.actor.pk, 'existing/full.webp',
                          'existing/thumbnail.webp', 'settings'))
        self.assertFalse(version.assembly_units.filter(pk__in=initial_pks).exists())
        self.assertNotEqual(version.parts.get().pk, previous.pk)
        self.assertEqual(version.parts.get().excel_source['name'], 'Новый шток')
        self.assertEqual(version.parts.get().operations.count(), 2)
        self.assertTrue(version.change_log.filter(pk__in=old_events).exists())
        self.assertEqual(version.change_log.filter(action='replace_draft_excel').count(), 1)
        self.assertEqual(action(self.client, data, 'confirm').json(), result.json())
        self.assertIsNone(ExcelImportSession.objects.get(mode='replace').workbook)
        data = self.open(ORIGINAL)
        self.assertEqual(confirm(self.client, data).status_code, 200)
        version.refresh_from_db()
        self.assertEqual(version.revision, self.version.revision + 2)

    def test_replace_returned_draft_and_clear_previous_exclusions(self):
        self.version.excel_import_exclusions = [{'source': {'name': 'Прежнее исключение'}}]
        self.version.save(update_fields=['excel_import_exclusions'])
        pending = submit_for_approval(version_id=self.version.pk, expected_revision=self.version.revision, actor=self.actor)
        return_for_revision(version_id=pending.pk, expected_revision=pending.revision, actor=self.chief, reason='Уточнить допуск')
        self.assertEqual(confirm(self.client, self.open()).status_code, 200)
        self.version.refresh_from_db()
        self.assertEqual(self.version.return_reason, 'Уточнить допуск')
        self.assertEqual(self.version.returned_by_id, self.chief.pk)
        self.assertIsNotNone(self.version.submitted_at)
        self.assertTrue(self.version.change_log.filter(action='return').exists())
        self.assertEqual(self.version.excel_import_exclusions, [])

    def test_approved_source_imports_independent_version_and_preserves_number_sequence(self):
        source = published(self.version, self.chief)
        page = self.client.get(reverse('equipment:version_action', args=[source.equipment_id, source.pk, 'new-version']))
        self.assertContains(page, 'На основании утверждённой версии')
        self.assertContains(page, version_url(source, 'new-version'))
        data = self.open(mode='new-version')
        result = confirm(self.client, data, checked=False)
        self.assertEqual(result.status_code, 200, result.content)
        target = source.equipment.versions.get(number='1.1')
        self.assertEqual(result.json()['redirect'], reverse('equipment:version_detail', args=[target.equipment_id, target.pk]))
        self.assertEqual((target.status, target.description, target.parts.get().name), ('draft', source.description, 'Новый шток'))
        source.refresh_from_db()
        self.assertEqual((source.status, source.parts.get().name), ('approved', 'Шток'))
        self.assertEqual(target.change_log.get(action='create_version_excel').new_values['source_number'], '1.0')
        delete_draft(version_id=target.pk, expected_revision=target.revision, actor=self.actor)
        self.assertEqual(confirm(self.client, self.open(mode='new-version')).status_code, 200)
        self.assertTrue(source.equipment.versions.filter(number='1.2', status='draft').exists())

    def test_compares_positions_fields_reports_and_manual_provenance(self):
        manual = add_part(version_id=self.version.pk, expected_revision=self.version.revision,
                          actor=self.actor, name='Ручная деталь', drawing_number='РУЧ-01', quantity=1)
        data = self.open()
        report = reviewed(self.client, data)
        self.assertIn('Сравнение сводных ведомостей', report['html'])
        self.assertIn('подтверждённые журналом правки', report['html'])
        self.assertIn('Неполные данные', report['html'])
        entries = positions(report['html'])
        changed = next(item for item in entries if item['status'] == 'changed')
        self.assertEqual(changed['changed'], ['name', 'quantity'])
        self.assertEqual((changed['before']['quantity'], changed['after']['quantity']), ('4', '5'))
        self.assertTrue(any(item['manual'] and item['name'] == manual.name for item in entries))
        result = action(self.client, data, 'confirm', comparison=report['comparison'], replace_confirmed='yes')
        self.assertEqual(result.status_code, 200, result.content)
        event = self.version.change_log.get(action='replace_draft_excel')
        comparison = event.new_values['comparison']
        self.assertEqual(comparison['counts'], {'added': 1, 'removed': 2, 'changed': 1, 'unchanged': 3, 'ambiguous': 0})
        self.assertEqual(comparison['field_count'], 2)
        materials, purchases, work = comparison['reports']
        self.assertEqual((materials['rows'][0]['before'], materials['rows'][0]['after'], materials['rows'][0]['delta']),
                         ('8.4', '10.5', None))
        self.assertEqual(materials['unknown_before'], 1)
        self.assertTrue(any(row['before'] == '12' and row['after'] == '12' for row in purchases['rows']))
        self.assertTrue(any(row['delta'] == '6' for row in work['rows']))
        self.assertFalse(self.version.parts.filter(pk=manual.pk).exists())
        self.assertTrue(self.version.change_log.filter(action='add', object_id=manual.pk).exists())
        history = self.client.get(reverse('equipment:history_entry', args=[self.version.equipment_id, event.pk]))
        self.assertContains(history, 'Сравнение технического состава')
        self.assertContains(history, 'Новый состав.xlsx')

    def test_comparable_material_quantities_include_difference(self):
        self.assertEqual(confirm(self.client, self.open()).status_code, 200)
        report = self.version.change_log.get(action='replace_draft_excel').new_values['comparison']['reports'][0]
        self.assertEqual((report['rows'][0]['before'], report['rows'][0]['after'], report['rows'][0]['delta']),
                         ('8.4', '10.5', '2.1'))

    def test_equivalent_material_format_and_confirmed_grade_keep_composition_unchanged(self):
        MaterialGradeMatch.objects.create(source_grade='Тестовая марка',
                                          target_mark=MaterialMark.objects.get(name='AISI 304'))
        rows = list(ORIGINAL)
        row = rows[2]
        rows[2] = (*row[:4], 'Круг 20,00 AISI 304', *row[5:])
        previous = self.version.parts.get()
        data = self.open(rows)
        html = reviewed(self.client, data)['html']
        self.assertIn('Круг 20 AISI 304', html)
        self.assertTrue(all(entry['status'] == 'unchanged' for entry in positions(html)))
        self.assertEqual(confirm(self.client, data).status_code, 200)
        comparison = self.version.change_log.get(action='replace_draft_excel').new_values['comparison']
        self.assertEqual(comparison['reports'][0]['rows'][0]['delta'], '0')
        self.assertIn('ГОСТ', previous.excel_source['material'])

        self.version.refresh_from_db()
        approved = published(self.version, self.chief)
        historical = approved.parts.get().excel_source
        data = self.open(ORIGINAL, mode='new-version')
        self.assertTrue(all(entry['status'] == 'unchanged' for entry in positions(reviewed(self.client, data)['html'])))
        self.assertEqual(confirm(self.client, data, checked=False).status_code, 200)
        self.assertEqual(approved.parts.get().excel_source, historical)
        self.assertEqual(approved.equipment.versions.get(number='1.1').parts.get().excel_source['material'],
                         previous.excel_source['material'])

    def test_row_order_is_ignored_and_duplicate_drawings_are_not_paired(self):
        report = reviewed(self.client, self.open(tuple(reversed(ORIGINAL))))['html']
        self.assertIn('Без изменений · 5', report)
        self.assertIn('Изменённых полей: 0', report)
        report = reviewed(self.client, self.open((*ORIGINAL, ('3', 'К-90', 'Повтор чертежа', '', '', '', 1))))['html']
        self.assertIn('Неоднозначные · 3', report)
        self.assertEqual({item['reason'] for item in positions(report) if item['status'] == 'ambiguous'},
                         {'Обозначение повторяется в одной ветви.'})

    def test_unique_purchase_transfer_compares_branch_and_unit(self):
        moved = (*ORIGINAL[:3], ('1.2', *ROWS[3][1:6], 2, 'м'), ORIGINAL[4])
        report = reviewed(self.client, self.open(moved))['html']
        entry = next(item for item in positions(report) if item['drawing'] == 'К-10')
        self.assertEqual(entry['status'], 'changed')
        self.assertEqual(entry['changed'], ['unit', 'parent'])
        self.assertIn('Опора', entry['before']['parent'])
        self.assertNotIn('Опора', entry['after']['parent'])
        self.assertEqual(confirm(self.client, self.open(moved)).status_code, 200)
        purchases = self.version.change_log.get(action='replace_draft_excel').new_values['comparison']['reports'][1]
        changed_units = [row for row in purchases['rows'] if row['name'] == 'Тестовый клапан']
        self.assertEqual({row['unit'] for row in changed_units}, {'шт', 'м'})
        self.assertTrue(all(row['delta'] is None for row in changed_units))

    def test_changed_revision_requires_reanalysis_and_new_review(self):
        data = self.open()
        digest = reviewed(self.client, data)['comparison']
        add_part(version_id=self.version.pk, expected_revision=self.version.revision, actor=self.actor,
                 name='Конкурентное изменение', drawing_number='КН-01', quantity=1)
        self.assertEqual(summary(self.client, data).status_code, 409)
        blocked = action(self.client, data, 'confirm', comparison=digest, replace_confirmed='yes')
        self.assertEqual(blocked.status_code, 409)
        self.assertIn('Повторите анализ', blocked.json()['message'])
        fresh = action(self.client, data, 'reanalyze').json()
        self.assertNotEqual(fresh['revision'], data['revision'])
        self.assertNotEqual(reviewed(self.client, fresh)['comparison'], digest)
        self.assertEqual(confirm(self.client, fresh).status_code, 200)

    def test_pending_status_permissions_and_url_scope(self):
        data = self.open()
        digest = reviewed(self.client, data)['comparison']
        other_model = create_equipment(name='Чужая модель', category_id=self.category.pk, actor=self.other)
        self.assertEqual(self.client.get(version_url(self.version, equipment_id=other_model.equipment_id)).status_code, 404)
        self.assertEqual(self.client.get(version_url(self.version, 'new-version')).status_code, 403)
        self.client.force_login(self.other)
        self.assertEqual(upload(self.client, self.version).status_code, 403)
        self.assertEqual(self.client.get(data['url']).status_code, 404)
        self.assertEqual(action(self.client, data, 'confirm', comparison=digest).status_code, 404)
        self.client.force_login(self.actor)
        submit_for_approval(version_id=self.version.pk, expected_revision=self.version.revision, actor=self.actor)
        self.assertEqual(action(self.client, data, 'confirm', comparison=digest, replace_confirmed='yes').status_code, 403)
        self.assertEqual(self.client.get(version_url(self.version)).status_code, 403)
        self.assertEqual(self.version.parts.get().name, 'Шток')

    def test_edit_permissions_allow_repeat_import_without_primary_creation_permission(self):
        self.position.group.permissions.remove(
            Permission.objects.get(content_type__app_label='equipment', codename=CREATE_TEMPLATES),
        )
        self.assertEqual(self.client.get(reverse('equipment:excel_import')).status_code, 403)
        data = self.open()
        self.assertEqual(self.client.get(data['url'] + 'nomenclature/', {'q': 'клапан', 'revision': data['revision']}).status_code, 200)
        self.assertEqual(confirm(self.client, data).status_code, 200)

    def test_full_replacement_rolls_back_after_writing_new_composition(self):
        data = self.open()
        token = reviewed(self.client, data)['comparison']
        old = self.version.parts.get()
        nodes = list(self.version.assembly_units.values_list('pk', flat=True))
        operations = list(old.operations.values_list('pk', flat=True))
        with patch('equipment.services.excel_import.importer._log_event', side_effect=EquipmentServiceError('Сбой журнала')):
            failed = action(self.client, data, 'confirm', comparison=token, replace_confirmed='yes')
        self.assertEqual(failed.status_code, 409)
        self.assertIn('Сбой журнала', failed.json()['message'])
        draft = EquipmentVersion.objects.get()
        self.assertEqual(draft.revision, self.version.revision)
        self.assertEqual(draft.parts.get().pk, old.pk)
        self.assertEqual(list(draft.parts.get().operations.values_list('pk', flat=True)), operations)
        self.assertEqual(list(draft.assembly_units.values_list('pk', flat=True)), nodes)
        self.assertFalse(ExcelImportSession.objects.get(mode='replace').completed)
        self.assertEqual(confirm(self.client, data).status_code, 200)

    def test_reference_changes_and_critical_errors_block_confirm(self):
        invalid = self.open((('1', 'А-01', 'Нет количества', '', '', '', ''),))
        self.assertFalse(invalid['canImport'])
        self.assertEqual(action(self.client, invalid, 'confirm', replace_confirmed='yes').status_code, 409)
        data = self.open()
        token = reviewed(self.client, data)['comparison']
        area = self.version.parts.get().operations.first().area
        area.name = 'Переименованный участок'
        area.save(update_fields=['name'])
        result = action(self.client, data, 'confirm', comparison=token, replace_confirmed='yes')
        self.assertEqual(result.status_code, 409)
        self.assertIn('Производственные участки', ' '.join(result.json()['changes']))
        self.assertEqual(self.version.parts.get().name, 'Шток')
        self.assertEqual(confirm(self.client, result.json()['state']).status_code, 200)


class ConcurrentRepeatImportTests(TransactionTestCase):
    def concurrent_confirm(self, jobs):
        ready = Barrier(len(jobs), timeout=10)

        def finish(data, digest):
            close_old_connections()
            try:
                client = Client()
                client.cookies = self.client.cookies.copy()
                ready.wait()
                response = action(client, data, 'confirm', comparison=digest, replace_confirmed='yes')
                return response.status_code, response.json()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            requests = [pool.submit(finish, *job) for job in jobs]
            return [job.result(timeout=30) for job in requests]

    def test_concurrent_confirmation_of_same_repeat_session_writes_once(self):
        actor, _ = create_importer()
        category = EquipmentCategory.objects.create(name='Параллельная замена')
        draft = seed(self.client, actor, category)
        data = upload(self.client, draft).json()
        job = (data, reviewed(self.client, data)['comparison'])
        responses = self.concurrent_confirm([job, job])
        self.assertIn(200, [status for status, _ in responses])
        for status, payload in responses:
            if status == 409:
                self.assertIn('База завершает другую запись', payload['message'])
            else:
                self.assertEqual(status, 200)
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 2)
        self.assertEqual(EquipmentChangeLog.objects.filter(action='replace_draft_excel').count(), 1)
        self.assertEqual(action(self.client, data, 'confirm').status_code, 200)

    def test_concurrent_excel_new_versions_have_distinct_numbers(self):
        actor, _ = create_importer(CHIEF_DESIGNER, 'stage66-approval')
        designer, _ = create_importer(username='stage66-design')
        category = EquipmentCategory.objects.create(name='Параллельные версии Excel')
        source = published(seed(self.client, designer, category), actor)
        jobs = []
        for _ in range(2):
            data = upload(self.client, source, mode='new-version').json()
            jobs.append((data, reviewed(self.client, data)['comparison']))
        responses = self.concurrent_confirm(jobs)
        for (data, digest), (status, payload) in zip(jobs, responses):
            if status == 409:
                self.assertIn('База завершает другую запись', payload['message'])
                self.assertEqual(action(self.client, data, 'confirm', comparison=digest).status_code, 200)
            else:
                self.assertEqual(status, 200, payload)
        self.assertEqual(set(source.equipment.versions.values_list('number', 'status')),
                         {('1.0', 'approved'), ('1.1', 'draft'), ('1.2', 'draft')})

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from equipment.models import EquipmentCategory, EquipmentChangeLog, EquipmentVersion
from equipment.permissions import DESIGNER, PRODUCTION_HEAD, VIEW_HISTORY
from equipment.services.equipment import create_equipment
from equipment.services.parts import add_part

from .access_fixtures import create_position, hire


class VersionInterfaceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.designer = users.create_user(username='stage65-designer', first_name='Анна', last_name='Иванова')
        cls.head = users.create_user(username='stage65-head', first_name='Павел', last_name='Петров')
        cls.outsider = users.create_user(username='stage65-other')
        cls.designer_position = create_position(DESIGNER)
        hire(cls.designer, cls.designer_position)
        hire(cls.outsider, cls.designer_position)
        hire(cls.head, create_position(PRODUCTION_HEAD))
        cls.category = EquipmentCategory.objects.create(name='Сборочные системы')
        cls.draft = create_equipment(name='Модель согласования', category_id=cls.category.pk, actor=cls.designer)

    def setUp(self):
        self.client.force_login(self.designer)

    def url(self, action, version=None, *, equipment_id=None):
        version = version or self.draft
        return reverse('equipment:version_action', args=[equipment_id or version.equipment_id, version.pk, action])

    def history_url(self, name='history', *args):
        return reverse(f'equipment:{name}', args=[self.draft.equipment_id, *args])

    def post(self, action, version=None, **fields):
        version = version or self.draft
        version.refresh_from_db()
        return self.client.post(self.url(action, version), {'revision': version.revision, **fields})

    def add_part(self, version=None):
        version = version or self.draft
        version.refresh_from_db()
        return add_part(version_id=version.pk, expected_revision=version.revision, actor=self.designer,
                        name='Пластина испытаний', quantity=2)

    def approve(self, version=None, previous=None):
        version = version or self.draft
        self.assertEqual(self.post('submit', version).status_code, 200)
        self.client.force_login(self.head)
        return self.post('approve', version, confirm='yes', active_version=previous.pk if previous else '')

    def new_version(self):
        response = self.post('new-version')
        self.assertEqual(response.status_code, 200, response.content)
        return EquipmentVersion.objects.get(pk=response.json()['version_id'])

    def test_submit_with_warnings_replaces_actions_and_revision(self):
        part = self.add_part()
        readiness = self.client.get(self.url('submit'))
        self.assertContains(readiness, 'Предупреждения (3)')
        self.assertContains(readiness, str(self.designer))
        self.assertContains(readiness, reverse('equipment:position_editor',
                                              args=[self.draft.equipment_id, self.draft.pk, 'part', part.pk, 'edit']))
        self.assertNotContains(readiness, 'data-submit-blocked')
        fragment = self.post('submit').json()
        self.assertIn('На согласовании', fragment['overview'])
        self.assertNotIn(self.url('submit'), fragment['overview'])
        self.assertNotIn(self.url('delete-draft'), fragment['overview'])
        self.assertNotIn(self.url('approve'), fragment['overview'])
        self.assertEqual(fragment['revision'], 3)
        self.assertEqual(fragment['version_id'], self.draft.pk)
        self.assertTrue(self.draft.change_log.filter(action='submit').exists())

    def test_empty_composition_blocks_preview_and_post(self):
        response = self.client.get(self.url('submit'))
        self.assertContains(response, 'Критические ошибки')
        self.assertContains(response, 'data-submit-blocked')
        self.assertContains(response, reverse('equipment:position_add',
                                              args=[self.draft.equipment_id, self.draft.pk, 'assembly', 'add']))
        result = self.post('submit')
        self.assertEqual(result.status_code, 400)
        self.assertIn('Добавьте технический состав.', result.json()['errors'])
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.status, self.draft.revision), ('draft', 1))

    def test_assigned_designer_without_edit_right_only_sees_diagnostics(self):
        self.add_part()
        self.client.force_login(self.outsider)
        self.assertNotContains(self.client.get(self.url('submit')), 'Исправить')
        self.assertEqual(self.client.get(self.url('delete-draft')).status_code, 403)

    def test_return_requires_nonblank_reason_and_refreshes_draft(self):
        self.add_part()
        self.assertEqual(self.post('submit').status_code, 200)
        self.client.force_login(self.head)
        self.assertContains(self.client.get(self.url('return')), 'name="reason"')
        invalid = self.post('return', reason=' \n ')
        self.assertEqual(invalid.status_code, 400)
        self.assertIn('Укажите причину возврата на доработку.', invalid.json()['errors'])
        response = self.post('return', reason='  Уточнить раскрой  ')
        self.assertEqual(response.status_code, 200, response.content)
        fragment = response.json()
        self.assertIn('Уточнить раскрой', fragment['overview'])
        self.assertIn(self.url('submit'), fragment['overview'])
        self.assertEqual(self.draft.change_log.get(action='return').comment, 'Уточнить раскрой')

    def test_approval_archives_previous_and_refreshes_version_switcher(self):
        self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        draft = self.new_version()
        self.assertEqual(self.post('submit', draft).status_code, 200)
        preview = self.client.get(self.url('approve', draft))
        self.assertContains(preview, 'Действующая версия 1.0 будет автоматически архивирована.')
        self.assertEqual(self.post('approve', draft, active_version=self.draft.pk).status_code, 400)
        response = self.post('approve', draft, confirm='yes', active_version=self.draft.pk)
        self.assertEqual(response.status_code, 200, response.content)
        fragment = response.json()
        self.assertIn('Действующая', fragment['overview'])
        self.assertIn('Архивный', fragment['overview'])
        self.assertIn(self.url('new-version', draft), fragment['overview'])
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.status, 'archived')
        self.assertIn('Утверждена версия 1.1', self.draft.change_log.get(action='archive').comment)

    def test_approval_confirmation_conflicts_if_active_version_changed(self):
        self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        draft = self.new_version()
        self.assertEqual(self.post('submit', draft).status_code, 200)
        self.assertEqual(self.post('archive', confirm='yes').status_code, 200)
        response = self.post('approve', draft, confirm='yes', active_version=self.draft.pk)
        self.assertEqual(response.status_code, 409)
        self.assertIn('Действующая версия изменилась', response.json()['errors'][0])
        draft.refresh_from_db()
        self.assertEqual(draft.status, 'pending')

    def test_new_versions_are_independent_with_switchable_content(self):
        source_part = self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        draft1, draft2 = self.new_version(), self.new_version()
        self.assertEqual((draft1.number, draft2.number), ('1.1', '1.2'))
        self.assertEqual(draft1.equipment_id, self.draft.equipment_id)
        draft_part = draft1.parts.get()
        self.assertNotEqual(draft_part.pk, source_part.pk)
        draft1.parts.update(name='Изменена только в 1.1')
        structure = reverse('equipment:structure', args=[draft1.equipment_id, draft1.pk])
        first = self.client.get(structure).json()
        self.assertIn('Изменена только в 1.1', first['overview'])
        self.assertRegex(first['overview'], rf'data-version-url="{structure}"\s+aria-current="page"')
        self.assertIn('1.2', first['overview'])
        self.assertIn('Действующая', first['overview'])
        self.assertIncludesVersionRoutes(first, draft1)
        self.assertEqual(draft2.parts.get().name, source_part.name)
        self.assertEqual(self.draft.equipment.approved_version.pk, self.draft.pk)

    def assertIncludesVersionRoutes(self, fragment, version):
        args = [version.equipment_id, version.pk]
        self.assertEqual(fragment['url'], reverse('equipment:version_detail', args=args))
        self.assertEqual(fragment['structure_url'], reverse('equipment:structure', args=args))
        self.assertEqual(fragment['nomenclature_url'], reverse('equipment:nomenclature', args=args))

    def test_archive_preview_and_published_versions_cannot_be_deleted(self):
        self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        self.assertContains(self.client.get(self.url('archive')), 'не останется действующей версии')
        self.assertEqual(self.post('delete-draft', confirm='yes').status_code, 403)
        self.assertEqual(self.post('archive').status_code, 400)
        response = self.post('archive', confirm='yes')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('Архивный', response.json()['overview'])
        self.assertNotIn(self.url('archive'), response.json()['overview'])
        self.assertIn(self.history_url(), response.json()['overview'])
        self.assertEqual(self.post('delete-draft', confirm='yes').status_code, 403)
        self.assertIsNone(self.draft.equipment.approved_version)

    def test_delete_last_draft_preserves_version_number_and_object_history(self):
        part = self.add_part()
        index = reverse('equipment:deleted_draft_histories')
        self.assertNotContains(self.client.get(index), self.history_url())
        self.assertContains(self.client.get(self.url('delete-draft')), 'Версия 1.0')
        self.assertEqual(self.post('delete-draft').status_code, 400)
        response = self.post('delete-draft', confirm='yes')
        self.assertEqual(response.json(), {'url': self.history_url()})
        self.assertFalse(EquipmentVersion.objects.filter(pk=self.draft.pk).exists())
        self.assertFalse(type(part).objects.filter(pk=part.pk).exists())
        self.assertContains(self.client.get(reverse('equipment:catalog')), index)
        self.assertContains(self.client.get(index, {'q': 'МОДЕЛЬ'}, HTTP_X_REQUESTED_WITH='XMLHttpRequest'),
                            self.history_url())
        query = {'version': '1.0', 'action': 'delete', 'q': 'ПЛАСТИНА'}
        self.assertContains(self.client.get(self.history_url('history_results'), query), part.name)
        entry = EquipmentChangeLog.objects.get(equipment_id=self.draft.equipment_id, action='delete', object_id=part.pk)
        self.assertIsNone(entry.version_id)
        detail = self.client.get(self.history_url('history_entry', entry.pk), HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertContains(detail, 'Предыдущее значение')
        self.assertContains(detail, 'Количество')
        self.assertContains(detail, part.name)
        self.assertNotContains(detail, 'assembly_unit_id')
        self.assertContains(self.client.get(self.history_url(), {'version': '1.0'}), 'Удаление черновика')

    def test_delete_nonlast_draft_returns_another_card_fragment(self):
        self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        draft = self.new_version()
        response = self.post('delete-draft', draft, confirm='yes')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIncludesVersionRoutes(response.json(), self.draft)
        self.assertEqual(self.new_version().number, '1.2')

    def test_history_combines_filters_retains_employee_snapshot_and_localizes_values(self):
        self.add_part()
        self.assertEqual(self.approve().status_code, 200)
        submit = self.draft.change_log.get(action='submit')
        self.designer_position.name = 'Другая должность'
        self.designer_position.save(update_fields=['name'])
        query = {'version': '1.0', 'actor': f'id:{self.designer.pk}', 'action': 'submit',
                 'date_from': timezone.localdate().isoformat(), 'date_to': timezone.localdate().isoformat(),
                 'q': 'МОДЕЛЬ согласования'}
        results = self.client.get(self.history_url('history_results'), query)
        self.assertContains(results, 'Отправка на согласование')
        self.assertContains(results, 'Конструктор')
        self.assertContains(results, str(self.designer))
        self.assertNotContains(results, 'Другая должность')
        self.assertNotContains(results, 'Утверждение')
        self.assertContains(self.client.get(self.history_url('history_results'), {**query, 'date_from': '2000-01-02',
                                                                                 'date_to': '2000-01-01'}),
                            'Дата начала периода')
        details = self.client.get(self.history_url('history_entry', submit.pk))
        self.assertContains(details, 'Черновик')
        self.assertContains(details, 'На согласовании')
        self.assertNotContains(details, 'submitted_by_id')

    def test_history_results_paginate_with_filters(self):
        event = self.draft.change_log.get(action='create_equipment')
        EquipmentChangeLog.objects.bulk_create([
            EquipmentChangeLog(equipment_id=self.draft.equipment_id, version_number='1.0',
                               actor_full_name='Сотрудник', action='add', object_type='part',
                               object_id=index, object_name=f'Позиция {index}')
            for index in range(1, 28)
        ])
        response = self.client.get(self.history_url('history_results'), {'action': 'add', 'page': 2})
        self.assertContains(response, 'Страница 2 из 2')
        self.assertContains(response, 'action=add&amp;page=1')
        self.assertNotContains(response, event.object_name)
        self.assertEqual(response.content.count(b'data-history-entry'), 2)

    def test_history_uses_linked_version_for_legacy_entries(self):
        event = self.draft.change_log.get(action='create_equipment')
        EquipmentChangeLog.objects.filter(pk=event.pk).update(version_number='')
        results = self.client.get(self.history_url('history_results'), {'version': self.draft.number})
        self.assertContains(results, 'Создание оборудования')
        self.assertContains(results, '<td>1.0</td>', html=True)

    def test_wrong_role_status_object_ids_and_readonly_history(self):
        part = self.add_part()
        self.assertEqual(self.post('submit').status_code, 200)
        for action in ['approve', 'return', 'archive', 'new-version', 'delete-draft', 'submit']:
            with self.subTest(action=action):
                self.assertEqual(self.client.get(self.url(action)).status_code, 403)
                self.assertEqual(self.post(action, confirm='yes', reason='a').status_code, 403)
        foreign = create_equipment(name='Другая модель', category_id=self.category.pk, actor=self.outsider)
        self.assertEqual(self.client.get(self.url('submit', foreign, equipment_id=self.draft.equipment_id)).status_code, 404)
        self.assertEqual(self.client.post(self.url('delete-draft', foreign, equipment_id=self.draft.equipment_id),
                                          {'revision': foreign.revision, 'confirm': 'yes'}).status_code, 404)
        foreign_event = foreign.change_log.get()
        self.assertEqual(self.client.get(self.history_url('history_entry', foreign_event.pk)).status_code, 404)
        self.assertEqual(self.client.post(self.history_url()).status_code, 405)
        self.assertEqual(self.client.post(self.history_url('history_entry', foreign_event.pk)).status_code, 405)
        self.assertTrue(type(part).objects.filter(pk=part.pk).exists())

    def test_history_permission_is_enforced_separately_and_csrf_is_required(self):
        self.designer_position.group.permissions.remove(
            Permission.objects.get(content_type__app_label='equipment', codename=VIEW_HISTORY),
        )
        self.assertEqual(self.client.get(self.history_url()).status_code, 403)
        self.assertEqual(self.client.get(self.history_url('history_results')).status_code, 403)
        self.assertEqual(self.client.get(reverse('equipment:deleted_draft_histories')).status_code, 403)
        entry = self.draft.change_log.get()
        self.assertEqual(self.client.get(self.history_url('history_entry', entry.pk)).status_code, 403)
        page = self.client.get(reverse('equipment:detail', args=[self.draft.equipment_id]))
        self.assertNotContains(page, self.history_url())
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.designer)
        self.assertEqual(client.post(self.url('delete-draft'), {'revision': 1, 'confirm': 'yes'}).status_code, 403)

    def test_stale_revision_on_submit_and_return_cannot_write(self):
        self.add_part()
        response = self.client.post(self.url('submit'), {'revision': 1})
        self.assertEqual(response.status_code, 409)
        self.assertIn('изменён другим сотрудником', response.json()['errors'][0])
        self.assertEqual(self.post('submit').status_code, 200)
        self.client.force_login(self.head)
        response = self.client.post(self.url('return'), {'revision': 2, 'reason': 'Сохранить текст'})
        self.assertEqual(response.status_code, 409)
        self.draft.refresh_from_db()
        self.assertEqual((self.draft.status, self.draft.return_reason), ('pending', ''))
        self.assertEqual(self.post('return', reason='Другая причина').status_code, 200)
        stale = self.client.post(self.url('return'), {'revision': 3, 'reason': 'Сохранить текст'})
        self.assertEqual(stale.status_code, 409)
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.return_reason, 'Другая причина')

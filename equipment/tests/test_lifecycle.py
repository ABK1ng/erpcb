from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from equipment.models import EquipmentCategory, EquipmentChangeLog, EquipmentVersion, ProductionArea
from equipment.permissions import CHIEF_DESIGNER, DESIGNER, DEPUTY_PRODUCTION_HEAD, ROLE_NAMES
from equipment.services import assembly, calculations, copying, lifecycle, operations, parts
from equipment.services.equipment import create_equipment, delete_draft, update_equipment
from equipment.services.exceptions import DraftRequired, EquipmentServiceError, RevisionConflict
from equipment.services.history import equipment_history
from warehouse.models import GoodsKind, GoodsNomenclature

from .access_fixtures import create_position, hire


def _write(service, version, actor, **kwargs):
    version.refresh_from_db()
    return service(version_id=version.pk, expected_revision=version.revision, actor=actor, **kwargs)


def _next_version(source, actor):
    source.refresh_from_db()
    return copying.create_new_version(source_version_id=source.pk, expected_revision=source.revision, actor=actor)


class EquipmentLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users = {}
        for role in ROLE_NAMES:
            user = get_user_model().objects.create_user(username=role, first_name='Иван', last_name='Иванов')
            hire(user, create_position(role))
            cls.users[role] = user
        cls.designer = cls.users[DESIGNER]
        cls.head = cls.users[CHIEF_DESIGNER]
        cls.category = EquipmentCategory.objects.create(name='Шаблоны')
        cls.goods = GoodsNomenclature.objects.create(kind=GoodsKind.objects.get(name='Крепёж'), name='Болт')
        cls.area = ProductionArea.objects.get(code='fitting')

    def draft(self, name='Модель', actor=None):
        draft = create_equipment(name=name, category_id=self.category.pk, actor=actor or self.designer)
        if actor is not None:
            update_equipment(equipment_id=draft.equipment_id, actor=self.head, responsible_designer_id=self.designer.pk)
        _write(parts.add_part, draft, actor or self.designer, name='Деталь')
        return draft

    def publish(self, draft):
        _write(lifecycle.submit_for_approval, draft, self.designer)
        return _write(lifecycle.approve_version, draft, self.head)

    def test_approved_version_notifies_leaders_and_current_designer(self):
        from django.contrib.contenttypes.models import ContentType

        from notifications.models import Notification
        from notifications.services import visible_notifications

        version = self.publish(self.draft())
        rows = Notification.objects.filter(content_type=ContentType.objects.get_for_model(version),
                                           object_id=version.pk, event_type='version-approved')
        self.assertSetEqual(set(rows.values_list('recipient_id', flat=True)),
                            {user.pk for user in self.users.values()})
        self.assertTrue(visible_notifications(self.designer).filter(pk__in=rows.values('pk')).exists())
        self.designer.employments.get().positions.clear()
        self.assertFalse(visible_notifications(self.designer).filter(pk__in=rows.values('pk')).exists())

    def test_readiness_separates_warnings_and_critical_errors_and_locks_submitted_composition(self):
        draft = self.draft()
        draft.purchased_components.create(quantity=1, unit='pcs', excel_source={'name': 'Без привязки'})
        update_equipment(equipment_id=draft.equipment_id, actor=self.head, responsible_designer_id=None)
        readiness = _write(lifecycle.approval_readiness, draft, self.designer)
        self.assertEqual({issue.code for issue in readiness.errors}, {'missing_designer'})
        self.assertEqual({issue.code for issue in readiness.warnings}, {
            'missing_material', 'missing_consumption', 'missing_operations', 'unlinked_component',
        })
        with self.assertRaises(EquipmentServiceError):
            _write(lifecycle.submit_for_approval, draft, self.designer)
        self.assertFalse(draft.change_log.filter(action='submit').exists())
        update_equipment(equipment_id=draft.equipment_id, actor=self.head, responsible_designer_id=self.designer.pk)
        pending = _write(lifecycle.submit_for_approval, draft, self.designer)
        self.assertEqual((pending.status, pending.submitted_by_id, pending.revision), ('pending', self.designer.pk, 3))
        self.assertIsNotNone(pending.submitted_at)
        self.assertEqual(pending.change_log.get(action='submit').new_values['revision'], 3)
        with self.assertRaises(DraftRequired):
            _write(parts.add_part, draft, self.head, name='Лишняя деталь')

    def test_readiness_detects_empty_and_cyclic_composition(self):
        draft = create_equipment(name='Пустой', category_id=self.category.pk, actor=self.designer)
        self.assertEqual(_write(lifecycle.approval_readiness, draft, self.designer).errors[0].code, 'empty_composition')
        root = _write(assembly.add_assembly, draft, self.designer, name='Рама')
        child = _write(assembly.add_assembly, draft, self.designer, name='Ребро', parent_id=root.pk)
        draft.assembly_units.filter(pk=root.pk).update(parent_id=child.pk)
        self.assertEqual(_write(lifecycle.approval_readiness, draft, self.designer).errors[0].code, 'invalid_structure')

    def test_return_requires_reason_and_keeps_previous_return_history(self):
        draft = self.draft()
        _write(lifecycle.submit_for_approval, draft, self.designer)
        with self.assertRaises(EquipmentServiceError):
            _write(lifecycle.return_for_revision, draft, self.head, reason=' ')
        with self.assertRaises(PermissionDenied):
            _write(lifecycle.return_for_revision, draft, self.designer, reason='Исправить')
        for reason in ('Уточнить материал', 'Добавить операцию'):
            returned = _write(lifecycle.return_for_revision, draft, self.head, reason=reason)
            self.assertEqual((returned.status, returned.return_reason, returned.returned_by_id),
                             ('draft', reason, self.head.pk))
            self.assertIsNotNone(returned.returned_at)
            _write(lifecycle.submit_for_approval, draft, self.designer)
        self.assertEqual(list(draft.change_log.filter(action='return').order_by('pk').values_list('comment', flat=True)),
                         ['Уточнить материал', 'Добавить операцию'])

    def test_manager_roles_can_approve_their_own_template(self):
        for role, user in self.users.items():
            if role in (DESIGNER, DEPUTY_PRODUCTION_HEAD):
                continue
            with self.subTest(role=role):
                draft = self.draft(name=role, actor=user)
                _write(lifecycle.submit_for_approval, draft, user)
                approved = _write(lifecycle.approve_version, draft, user)
                self.assertEqual((approved.status, approved.created_by_id, approved.approved_by_id),
                                 ('approved', user.pk, user.pk))

    def test_approval_checks_permissions_status_revision_and_readiness_again(self):
        draft = self.draft()
        with self.assertRaises(PermissionDenied):
            _write(lifecycle.approve_version, draft, self.head)
        pending = _write(lifecycle.submit_for_approval, draft, self.designer)
        for role in (DESIGNER, DEPUTY_PRODUCTION_HEAD):
            with self.subTest(role=role), self.assertRaises(PermissionDenied):
                _write(lifecycle.approve_version, pending, self.users[role])
        with self.assertRaises(RevisionConflict):
            lifecycle.approve_version(version_id=pending.pk, expected_revision=pending.revision - 1, actor=self.head)
        update_equipment(equipment_id=draft.equipment_id, actor=self.head, responsible_designer_id=None)
        with self.assertRaises(EquipmentServiceError):
            _write(lifecycle.approve_version, pending, self.head)
        pending.refresh_from_db()
        self.assertEqual(pending.status, 'pending')
        self.assertFalse(pending.change_log.filter(action='approve').exists())

    def test_new_version_copies_source_data_and_does_not_mutate_snapshots(self):
        draft = self.draft()
        node = _write(assembly.add_assembly, draft, self.designer, name='Рама', quantity=2)
        part = draft.parts.get()
        _write(parts.update_part, draft, self.designer, part_id=part.pk, assembly_unit_id=node.pk,
               goods_nomenclature_id=self.goods.pk, material_consumption='1.5', consumption_unit='pcs')
        component = _write(parts.add_component, draft, self.designer, goods_nomenclature_id=self.goods.pk,
                           assembly_unit_id=node.pk, quantity=4)
        operation = _write(operations.add_operation, draft, self.designer, part_id=part.pk, area_id=self.area.pk)
        draft.parts.update(excel_source={'name': 'Деталь из Excel', 'corrections': {'quantity': 1}})
        draft.excel_import_exclusions = [{'source': {'name': 'Исключённая строка'}}]
        draft.number = '1.9'
        draft.save(update_fields=['excel_import_exclusions', 'number'])
        approved = self.publish(draft)
        approved_revision = approved.revision
        new = _next_version(approved, self.designer)
        self.assertEqual((new.status, new.number, new.revision), ('draft', '1.10', 1))
        self.assertEqual(new.equipment_id, approved.equipment_id)
        self.assertEqual(new.equipment.approved_version, approved)
        self.assertIsNone(new.approved_at)
        self.assertIsNone(new.approved_by_id)
        self.assertIsNone(new.submitted_by_id)
        self.assertEqual(new.equipment_name_snapshot, '')
        self.assertEqual(new.excel_import_exclusions, draft.excel_import_exclusions)
        new_node, new_part, new_component = new.assembly_units.get(), new.parts.get(), new.purchased_components.get()
        new_operation = new_part.operations.get()
        for old, clone in ((node, new_node), (part, new_part), (component, new_component), (operation, new_operation)):
            self.assertNotEqual(old.pk, clone.pk)
        self.assertEqual(new_part.assembly_unit_id, new_node.pk)
        self.assertEqual(new_component.assembly_unit_id, new_node.pk)
        self.assertEqual(new_operation.area_id, self.area.pk)
        self.assertEqual(new_part.excel_source, approved.parts.get().excel_source)
        self.assertEqual(new_part.material_consumption, approved.parts.get().material_consumption)
        _write(parts.update_part, new, self.designer, part_id=new_part.pk, name='Новая деталь')
        update_equipment(equipment_id=new.equipment_id, actor=self.head, name='Новая модель')
        self.category.name = 'Новая категория'
        self.category.save()
        self.goods.name = 'Новое имя'
        self.goods.save()
        area_name = self.area.name
        self.area.name = 'Новый участок'
        self.area.save()
        newer = self.publish(new)
        approved.refresh_from_db()
        part.refresh_from_db()
        self.assertEqual(approved.status, 'archived')
        self.assertEqual(approved.archived_by_id, self.head.pk)
        self.assertEqual(approved.revision, approved_revision + 1)
        self.assertEqual((part.name, part.material_snapshot['name']), ('Деталь', 'Болт'))
        self.assertEqual((approved.equipment_name_snapshot, approved.category_name_snapshot), ('Модель', 'Шаблоны'))
        args = {'version_id': approved.pk, 'actor': self.designer}
        material, = calculations.material_requirements(**args).requirements
        purchase, = calculations.component_requirements(**args)
        area, = calculations.production_area_summary(**args)
        self.assertEqual((material.nomenclature_name, material.unit, material.quantity), ('Болт', 'pcs', 3))
        self.assertEqual((purchase.nomenclature_name, purchase.unit, purchase.quantity), ('Болт', 'pcs', 8))
        self.assertEqual(area.area_name, area_name)
        self.assertEqual(new.equipment.approved_version, newer)

    def test_stale_draft_cannot_approve_after_newer_version_even_if_archived(self):
        source = self.publish(self.draft())
        stale, newer = (_next_version(source, self.designer) for _ in range(2))
        _write(lifecycle.submit_for_approval, stale, self.designer)
        approved = self.publish(newer)
        with self.assertRaises(PermissionDenied):
            _write(lifecycle.archive_version, approved, self.designer)
        archived = _write(lifecycle.archive_version, approved, self.head)
        self.assertEqual(archived.status, 'archived')
        self.assertIsNone(archived.equipment.approved_version)
        with self.assertRaisesMessage(EquipmentServiceError, 'Уже утверждалась'):
            _write(lifecycle.approve_version, stale, self.head)

    def test_approval_rolls_back_snapshots_statuses_revisions_and_history(self):
        source = self.publish(self.draft())
        draft = _next_version(source, self.designer)
        pending = _write(lifecycle.submit_for_approval, draft, self.designer)
        log_event = lifecycle._log_event

        def fail_approval(version, actor, action, obj, **kwargs):
            if action == 'approve':
                raise RuntimeError('Ошибка журнала')
            return log_event(version, actor, action, obj, **kwargs)

        with patch.object(lifecycle, '_log_event', side_effect=fail_approval), self.assertRaises(RuntimeError):
            _write(lifecycle.approve_version, pending, self.head)
        draft.refresh_from_db()
        self.assertEqual(draft.equipment.approved_version, source)
        self.assertEqual(draft.equipment.approved_version.revision, source.revision)
        self.assertEqual((draft.status, draft.revision, draft.equipment_name_snapshot), ('pending', pending.revision, ''))
        self.assertEqual(draft.parts.get().material_snapshot, {})
        self.assertFalse(draft.equipment.change_log.filter(action='archive').exists())

    def test_deleted_version_number_and_actor_snapshot_are_preserved(self):
        source = self.publish(self.draft())
        draft = _next_version(source, self.designer)
        _write(delete_draft, draft, self.designer)
        employment = self.designer.current_employment
        position = employment.positions.get()
        position.name = 'Новое название должности'
        position.save()
        employment.termination_date = date(2025, 1, 1)
        employment.save()
        self.designer.first_name = 'Пётр'
        self.designer.save()
        entries = equipment_history(equipment_id=source.equipment_id, actor=self.head)
        deletion = next(entry for entry in entries if entry.action == 'delete_draft')
        self.assertIsNone(deletion.version_id)
        self.assertEqual((deletion.version_number, deletion.object_id), (draft.number, draft.pk))
        self.assertEqual((deletion.actor_full_name, deletion.actor_position), ('Иванов Иван', ROLE_NAMES[DESIGNER]))
        position_deletion = next(entry for entry in entries if entry.action == 'delete')
        self.assertIsNone(position_deletion.version_id)
        self.assertEqual(position_deletion.old_values['name'], 'Деталь')
        self.assertEqual(_next_version(source, self.head).number, '1.2')
        with self.assertRaises(PermissionDenied):
            equipment_history(equipment_id=source.equipment_id, actor=self.designer)

    def test_branch_changes_log_old_values_and_cascade_deletions(self):
        draft = self.draft()
        parent = _write(assembly.add_assembly, draft, self.designer, name='Рама')
        child = _write(assembly.add_assembly, draft, self.designer, name='Вставка')
        _write(assembly.move_assembly, draft, self.designer, assembly_id=child.pk, parent_id=parent.pk)
        change = draft.change_log.get(action='move')
        self.assertEqual((change.old_values['parent_id'], change.new_values['parent_id']), (None, parent.pk))
        part = draft.parts.get()
        _write(parts.move_part, draft, self.designer, part_id=part.pk, assembly_unit_id=child.pk)
        component = _write(parts.add_component, draft, self.designer, goods_nomenclature_id=self.goods.pk,
                           assembly_unit_id=child.pk, quantity=4)
        op = _write(operations.add_operation, draft, self.designer, area_id=self.area.pk, part_id=part.pk)
        _write(assembly.delete_assembly, draft, self.designer, assembly_id=parent.pk)
        deleted = {(row.object_type, row.object_id) for row in draft.change_log.filter(action='delete')}
        self.assertSetEqual(deleted, {
            ('assemblyunit', parent.pk), ('assemblyunit', child.pk), ('part', part.pk),
            ('purchasedcomponent', component.pk), ('productionoperation', op.pk),
        })

    def test_admin_cannot_write_history_and_omits_empty_equipment(self):
        root = get_user_model().objects.create_superuser(username='root')
        draft = self.draft()
        _write(delete_draft, draft, self.designer)
        entry = EquipmentChangeLog.objects.get(equipment_id=draft.equipment_id, action='delete_draft')
        self.client.force_login(root)
        listing = reverse('admin:equipment_equipment_changelist')
        self.assertNotContains(self.client.get(listing), 'Модель')
        for endpoint in ('change', 'delete', 'add'):
            args = [] if endpoint == 'add' else [entry.pk]
            url = reverse(f'admin:equipment_equipmentchangelog_{endpoint}', args=args)
            self.assertEqual(self.client.post(url, {'action': 'fake', 'post': 'yes'}).status_code, 403)
        self.client.post(reverse('admin:equipment_equipmentchangelog_changelist'), {
            'action': 'delete_selected', '_selected_action': [entry.pk], 'post': 'yes',
        })
        entry.refresh_from_db()
        self.assertEqual(entry.action, 'delete_draft')


class ConcurrentLifecycleTests(TransactionTestCase):
    def setUp(self):
        if connection.vendor == 'sqlite' and connection.creation.is_in_memory_db(connection.settings_dict['NAME']):
            self.skipTest('Для проверки ожидания блокировки SQLite нужна файловая тестовая база.')
        self.head = get_user_model().objects.create_user(username='head')
        hire(self.head, create_position(CHIEF_DESIGNER))
        designer = get_user_model().objects.create_user(username='designer')
        hire(designer, create_position(DESIGNER))
        category = EquipmentCategory.objects.create(name='Шаблоны')
        source = create_equipment(name='Модель', category_id=category.pk, actor=self.head,
                                  responsible_designer_id=designer.pk)
        _write(parts.add_part, source, self.head, name='Деталь')
        _write(lifecycle.submit_for_approval, source, self.head)
        self.source = _write(lifecycle.approve_version, source, self.head)

    def overlap(self, first, second):
        first_written, second_locking = Event(), Event()

        def first_transaction():
            close_old_connections()
            try:
                with transaction.atomic():
                    result = first()
                    first_written.set()
                    if not second_locking.wait(timeout=10):
                        raise AssertionError('Конкурирующая операция не запросила блокировку.')
                    return result
            finally:
                connections.close_all()

        def observe_lock(execute, sql, params, many, context):
            if ('FOR UPDATE' in sql or sql.startswith('UPDATE')) and '"equipment_equipment"' in sql:
                second_locking.set()
            return execute(sql, params, many, context)

        def second_transaction():
            close_old_connections()
            try:
                if not first_written.wait(timeout=10):
                    raise AssertionError('Первая операция не завершила запись.')
                with connection.execute_wrapper(observe_lock):
                    return second()
            except EquipmentServiceError as exc:
                return exc
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first_task = executor.submit(first_transaction)
            second_task = executor.submit(second_transaction)
            return first_task.result(timeout=15), second_task.result(timeout=15)

    def test_concurrent_creation_allocates_distinct_version_numbers(self):
        def create():
            return copying.create_new_version(source_version_id=self.source.pk,
                                              expected_revision=self.source.revision, actor=self.head)

        first, second = self.overlap(create, create)
        self.assertEqual((first.number, second.number), ('1.1', '1.2'))
        self.assertEqual(self.source.equipment.approved_version, self.source)

    def test_concurrent_approval_rejects_older_pending_version(self):
        older = _next_version(self.source, self.head)
        newer = _next_version(self.source, self.head)
        older = _write(lifecycle.submit_for_approval, older, self.head)
        newer = _write(lifecycle.submit_for_approval, newer, self.head)
        approved, rejected = self.overlap(
            lambda: lifecycle.approve_version(version_id=newer.pk, expected_revision=newer.revision, actor=self.head),
            lambda: lifecycle.approve_version(version_id=older.pk, expected_revision=older.revision, actor=self.head),
        )
        self.assertIsInstance(rejected, EquipmentServiceError)
        self.assertIn('Уже утверждалась', rejected.messages[0])
        self.assertEqual(list(EquipmentVersion.objects.filter(status='approved')), [approved])
        self.assertEqual(EquipmentVersion.objects.get(pk=older.pk).status, 'pending')
        self.assertEqual(EquipmentVersion.objects.get(pk=self.source.pk).status, 'archived')

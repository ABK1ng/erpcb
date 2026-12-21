from datetime import date, timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Permission
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.utils import timezone

from custom_user.models import Employment, Position
from equipment.access import EquipmentAccess
from equipment.models import Equipment, EquipmentCategory, EquipmentVersion
from equipment.permissions import (
    APPROVE, ARCHIVE, ASSIGN_DESIGNER, CHIEF_DESIGNER, COPY_TEMPLATES, CREATE_TEMPLATES,
    DELETE_ALL, DELETE_OWN, DEPUTY_PRODUCTION_HEAD, DESIGNER, EDIT_ALL, EDIT_ASSIGNED,
    MANAGE_REFERENCES, MANAGING_DIRECTOR, PRODUCTION_HEAD, RETURN, ROLE_MARKERS, ROLE_NAMES,
    SUBMIT, TECHNICAL_DIRECTOR, VIEW_HISTORY, VIEW_TEMPLATES,
)
from equipment.services import assembly, calculations, copying, operations, parts
from equipment.services.equipment import create_equipment, delete_draft, update_equipment
from equipment.services.exceptions import DraftRequired
from equipment.services.nomenclature import search_nomenclature
from warehouse.models import GoodsKind, GoodsNomenclature

from .access_fixtures import create_position, hire


class EquipmentAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.users, cls.positions = {}, {}
        for role in ROLE_NAMES:
            fields = {'parent': cls.positions[CHIEF_DESIGNER]} if role == DESIGNER else {}
            cls.positions[role] = create_position(role, **fields)
            cls.users[role] = get_user_model().objects.create_user(username=role)
            hire(cls.users[role], cls.positions[role])
        cls.designer = cls.users[DESIGNER]
        cls.head = cls.users[PRODUCTION_HEAD]
        cls.deputy = cls.users[DEPUTY_PRODUCTION_HEAD]
        cls.other = get_user_model().objects.create_user(username='operator', is_staff=True)
        hire(cls.other, Position.objects.create(name='Оператор', parent=cls.positions[MANAGING_DIRECTOR]))
        cls.category = EquipmentCategory.objects.create(name='Шаблоны')
        cls.goods = GoodsNomenclature.objects.create(kind=GoodsKind.objects.get(name='Крепёж'), name='Болт')
        cls.draft = create_equipment(name='Модель', category_id=cls.category.pk, actor=cls.designer)
        cls.foreign_draft = create_equipment(
            name='Закреплённый за другим', category_id=cls.category.pk, actor=cls.head,
            responsible_designer_id=None,
        )
        # Данные существующего шаблона, назначенные до текущей проверки.
        cls.foreign_draft.equipment.responsible_designer = cls.users[CHIEF_DESIGNER]
        cls.foreign_draft.equipment.save(update_fields=['responsible_designer'])
        cls.unassigned = create_equipment(name='Свободный', category_id=cls.category.pk, actor=cls.head)

    def test_matrix_for_every_role(self):
        expected = {
            VIEW_TEMPLATES: '111111',
            CREATE_TEMPLATES: '111111',
            COPY_TEMPLATES: '111111',
            EDIT_ASSIGNED: '111111',
            EDIT_ALL: '111110',
            SUBMIT: '111111',
            APPROVE: '111100',
            RETURN: '111100',
            DELETE_OWN: '111101',
            DELETE_ALL: '111100',
            ARCHIVE: '111100',
            ASSIGN_DESIGNER: '111000',
            MANAGE_REFERENCES: '111100',
            VIEW_HISTORY: '111111',
        }
        roles = (MANAGING_DIRECTOR, TECHNICAL_DIRECTOR, CHIEF_DESIGNER, PRODUCTION_HEAD, DEPUTY_PRODUCTION_HEAD, DESIGNER)
        for index, role in enumerate(roles):
            access = EquipmentAccess.for_user(self.users[role])
            with self.subTest(role=role):
                self.assertEqual(access.roles, {role})
                self.assertEqual(access.permissions, {code for code, row in expected.items() if row[index] == '1'})

    def test_inherited_groups_and_manual_grants_do_not_leak_and_direct_jobs_combine(self):
        self.assertTrue(self.designer.has_perm(f'equipment.{APPROVE}'))
        self.assertTrue(self.other.has_perm(f'equipment.{CREATE_TEMPLATES}'))
        self.assertFalse(EquipmentAccess.for_user(self.other).allows(VIEW_TEMPLATES))
        permission = Permission.objects.get(content_type__app_label='equipment', codename=APPROVE)
        self.designer.user_permissions.add(permission)
        self.positions[DESIGNER].group.permissions.add(permission)
        self.assertFalse(EquipmentAccess.for_user(self.designer).allows(APPROVE))
        self.designer.current_employment.positions.add(self.positions[DEPUTY_PRODUCTION_HEAD])
        access = EquipmentAccess.for_user(self.designer)
        self.assertTrue(access.allows(EDIT_ALL))
        self.assertTrue(access.allows(DELETE_OWN))
        self.assertFalse(access.allows(APPROVE))
        self.designer.current_employment.positions.add(self.positions[CHIEF_DESIGNER])
        self.assertTrue(EquipmentAccess.for_user(self.designer).allows(APPROVE))

    def test_position_rename_keeps_access_and_default_assignment(self):
        position = self.positions[DESIGNER]
        group_id = position.group_id
        position.name = 'Инженер по проектированию'
        position.save()
        position.refresh_from_db()
        self.assertEqual(position.group_id, group_id)
        self.assertEqual(position.group.name, position.name)
        draft = create_equipment(name='После переименования', category_id=self.category.pk, actor=self.designer)
        self.assertEqual(draft.equipment.responsible_designer_id, self.designer.pk)

    def test_inactive_dismissed_future_and_anonymous_have_no_access(self):
        users = get_user_model().objects
        users.filter(pk=self.designer.pk).update(is_active=False)
        self.assertTrue(self.designer.is_active)
        employment = self.head.current_employment
        employment.termination_date = date(2025, 4, 1)
        employment.save()
        future = users.create_user(username='future')
        Employment.objects.create(
            user=future, hire_date=timezone.localdate() + timedelta(days=1),
        ).positions.add(self.positions[CHIEF_DESIGNER])
        for user in (None, AnonymousUser(), self.designer, self.head, future):
            with self.subTest(user=user), self.assertRaises(PermissionDenied):
                calculations.material_requirements(version_id=self.draft.pk, actor=user)

    def test_object_checks_for_edit_submit_and_ownership(self):
        designer = EquipmentAccess.for_user(self.designer)
        for draft in (self.draft, self.unassigned):
            self.assertTrue(designer.allows_version(EDIT_ASSIGNED, draft))
            self.assertTrue(designer.allows_version(SUBMIT, draft))
        self.assertFalse(designer.allows_version(EDIT_ASSIGNED, self.foreign_draft))
        self.assertTrue(designer.allows_version(SUBMIT, self.foreign_draft))
        self.assertTrue(designer.allows_version(DELETE_OWN, self.draft))
        self.assertFalse(designer.allows_version(DELETE_OWN, self.unassigned))
        deputy = EquipmentAccess.for_user(self.deputy)
        self.assertTrue(deputy.allows_version(SUBMIT, self.foreign_draft))
        self.assertFalse(deputy.allows_version(DELETE_OWN, self.foreign_draft))
        self.assertTrue(EquipmentAccess.for_user(self.head).allows_version(DELETE_OWN, self.draft))

    def test_transition_and_removal_statuses_for_director_and_superuser(self):
        root = get_user_model().objects.create_superuser(username='technical-root', password='test')
        for user in (root, self.users[MANAGING_DIRECTOR]):
            access = EquipmentAccess.for_user(user)
            for status in EquipmentVersion.Status:
                self.draft.status = status
                for action, allowed in (
                    (EDIT_ASSIGNED, ('draft',)), (EDIT_ALL, ('draft',)), (SUBMIT, ('draft',)),
                    (APPROVE, ('pending',)), (RETURN, ('pending',)), (ARCHIVE, ('approved',)),
                    (DELETE_OWN, ('draft',)), (DELETE_ALL, ('draft',)),
                ):
                    with self.subTest(user=user, status=status, action=action):
                        self.assertEqual(access.allows_version(action, self.draft), status in allowed)
        EquipmentVersion.objects.filter(pk=self.draft.pk).update(status=EquipmentVersion.Status.APPROVED)
        with self.assertRaises(DraftRequired):
            delete_draft(version_id=self.draft.pk, expected_revision=1, actor=root)
        for status in ('pending', 'approved', 'archived'):
            EquipmentVersion.objects.filter(pk=self.draft.pk).update(status=status)
            with self.subTest(status=status), self.assertRaises(ProtectedError), transaction.atomic():
                EquipmentVersion.objects.filter(pk=self.draft.pk).delete()
        self.draft.refresh_from_db()
        self.assertEqual(self.draft.revision, 1)
        Employment.objects.create(user=root, hire_date=date(2020, 1, 1), termination_date=date(2025, 1, 1))
        access = EquipmentAccess.for_user(root)
        self.assertTrue(access.allows(VIEW_TEMPLATES))
        self.assertFalse(access.roles)
        root.is_active = False
        root.save(update_fields=['is_active'])
        self.assertFalse(EquipmentAccess.for_user(root).allows(VIEW_TEMPLATES))

    def test_deputy_can_delete_composition_but_cannot_delete_own_draft(self):
        draft = create_equipment(name='Черновик заместителя', category_id=self.category.pk, actor=self.deputy)
        unit = assembly.add_assembly(version_id=draft.pk, expected_revision=1, actor=self.deputy, name='Узел')
        assembly.delete_assembly(version_id=draft.pk, expected_revision=2, actor=self.deputy, assembly_id=unit.pk)
        with self.assertRaises(PermissionDenied):
            delete_draft(version_id=draft.pk, expected_revision=3, actor=self.deputy)
        draft.refresh_from_db()
        self.assertEqual(draft.revision, 3)
        self.assertFalse(draft.assembly_units.exists())
        delete_draft(version_id=draft.pk, expected_revision=3, actor=self.head)
        self.assertTrue(Equipment.objects.filter(pk=draft.equipment_id, versions__isnull=True).exists())
        delete_draft(version_id=self.draft.pk, expected_revision=1, actor=self.designer)
        self.assertFalse(EquipmentVersion.objects.filter(pk=self.draft.pk).exists())

    def test_removing_draft_preserves_approved_version(self):
        approved = EquipmentVersion.objects.create(
            equipment=self.draft.equipment, number='2.0', status=EquipmentVersion.Status.APPROVED,
            created_by=self.head,
        )
        delete_draft(version_id=self.draft.pk, expected_revision=1, actor=self.designer)
        self.assertEqual(list(approved.equipment.versions.all()), [approved])
        with self.assertRaises(DraftRequired):
            update_equipment(equipment_id=approved.equipment_id, actor=self.head, name='Новое имя')
        approved.equipment.refresh_from_db()
        self.assertEqual(approved.equipment.name, 'Модель')

    def test_creation_copy_and_update_cannot_bypass_assignment(self):
        fields = {'actor': self.head, 'responsible_designer_id': self.designer.pk}
        with self.assertRaises(PermissionDenied):
            create_equipment(name='Запрещённое назначение', category_id=self.category.pk, **fields)
        with self.assertRaises(PermissionDenied):
            copying.copy_equipment(name='Запрещённая копия', source_version_id=self.draft.pk, **fields)
        with self.assertRaises(PermissionDenied):
            update_equipment(equipment_id=self.draft.equipment_id, actor=self.head, responsible_designer_id=None)
        self.assertEqual(Equipment.objects.count(), 3)
        changed = update_equipment(
            equipment_id=self.draft.equipment_id, actor=self.users[CHIEF_DESIGNER], responsible_designer_id=None,
        )
        self.assertIsNone(changed.responsible_designer_id)

    def test_direct_service_calls_scope_and_revision(self):
        draft = self.foreign_draft
        unit = assembly.add_assembly(version_id=draft.pk, expected_revision=1, actor=self.head, name='Рама')
        for method, fields in (
            (assembly.update_assembly, {'assembly_id': unit.pk, 'name': 'Другая'}),
            (parts.add_part, {'name': 'Деталь'}),
            (parts.add_component, {'goods_nomenclature_id': self.goods.pk}),
            (operations.add_operation, {'assembly_unit_id': unit.pk}),
        ):
            with self.subTest(method=method), self.assertRaises(PermissionDenied):
                method(version_id=draft.pk, expected_revision=2, actor=self.designer, **fields)
        with self.assertRaises(PermissionDenied):
            assembly.inspect_branch(version_id=draft.pk, assembly_id=unit.pk, actor=self.designer)
        with self.assertRaises(PermissionDenied):
            copying._copy_composition(
                source_version_id=self.draft.pk, target_version_id=self.unassigned.pk,
                expected_revision=1, actor=self.other,
            )
        with self.assertRaises(PermissionDenied):
            copying.copy_equipment(name='Недоступная копия', source_version_id=draft.pk, actor=self.other)
        with self.assertRaises(PermissionDenied):
            update_equipment(equipment_id=draft.equipment_id, actor=self.designer, name='Попытка записи')
        for method in (calculations.material_requirements, calculations.component_report,
                       calculations.component_requirements, calculations.production_area_summary):
            with self.subTest(method=method), self.assertRaises(PermissionDenied):
                method(version_id=draft.pk, actor=self.other)
        with self.assertRaises(PermissionDenied):
            calculations.effective_quantity(model=type(unit), version_id=draft.pk, position_id=unit.pk, actor=self.other)
        draft.refresh_from_db()
        self.unassigned.refresh_from_db()
        self.assertEqual(draft.revision, 2)
        self.assertEqual(self.unassigned.revision, 1)
        self.assertEqual(draft.assembly_units.get().name, 'Рама')
        self.assertFalse(draft.parts.exists())
        self.assertFalse(draft.purchased_components.exists())
        self.assertTrue(calculations.material_requirements(version_id=draft.pk, actor=self.designer).is_complete)

    def test_nomenclature_search_is_read_only_and_checks_object(self):
        self.assertIn(('goods', self.goods.pk, self.goods.name_display),
                      search_nomenclature(actor=self.designer, query='болт', version_id=self.draft.pk))
        for user, version_id in ((self.designer, self.foreign_draft.pk), (self.other, None)):
            with self.assertRaises(PermissionDenied):
                search_nomenclature(actor=user, query='болт', version_id=version_id)


class ConfigureEquipmentPermissionsTests(TestCase):
    def test_explicit_configuration_preview_apply_and_repeat(self):
        positions = {role: Position.objects.create(name=f'Должность {index}') for index, role in enumerate(ROLE_NAMES)}
        options = {role.replace('-', '_'): position.pk for role, position in positions.items()}
        unrelated = Position.objects.create(name='Другая должность')
        warehouse_permission = Permission.objects.filter(content_type__app_label='warehouse').first()
        view = Permission.objects.get(content_type__app_label='equipment', codename=VIEW_TEMPLATES)
        unrelated.group.permissions.add(warehouse_permission, view)
        out = StringIO()
        call_command('configure_equipment_permissions', stdout=out, **options)
        self.assertIn('+ equipment_role_designer', out.getvalue())
        self.assertIn('- view_equipment_templates', out.getvalue())
        self.assertFalse(positions[DESIGNER].group.permissions.exists())
        self.assertTrue(unrelated.group.permissions.filter(pk=view.pk).exists())
        with self.assertRaises(CommandError):
            call_command('configure_equipment_permissions', apply=True, stdout=out,
                         **(options | {'designer': options['chief_designer']}))
        with self.assertRaises(CommandError):
            call_command('configure_equipment_permissions', apply=True, stdout=out, **(options | {'designer': 99999}))
        self.assertFalse(positions[DESIGNER].group.permissions.exists())
        call_command('configure_equipment_permissions', apply=True, stdout=out, **options)
        self.assertTrue(positions[DESIGNER].group.permissions.filter(codename=ROLE_MARKERS[DESIGNER]).exists())
        self.assertEqual(list(unrelated.group.permissions.all()), [warehouse_permission])
        out = StringIO()
        call_command('configure_equipment_permissions', apply=True, stdout=out, **options)
        self.assertNotIn('  + ', out.getvalue())
        self.assertNotIn('  - ', out.getvalue())

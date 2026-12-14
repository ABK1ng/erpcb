import re
from importlib import import_module
from pathlib import Path

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.staticfiles import finders
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse

from core.icon_catalog import ICON_GROUPS
from core.icons import ICON_ID_PATTERN, ICON_INDEX, resolve_icon
from equipment.models import Equipment, EquipmentCategory, EquipmentVersion, ProductionArea
from equipment.permissions import DESIGNER
from equipment.services.copying import copy_equipment, create_new_version
from equipment.services.equipment import create_equipment, update_equipment
from equipment.services.exceptions import DraftRequired
from equipment.services.references import save_reference

from .access_fixtures import create_position, hire


class IconCatalogTests(SimpleTestCase):
    def test_allowed_icons_and_all_font_sources_exist_in_local_tabler_release(self):
        legacy = {'category', 'settings', 'cut', 'cylinder', 'flame', 'tools', 'prism-light', 'test-pipe-2',
                  'angle', 'assembly', 'bolt', 'truck', 'box', 'package', 'automation', 'engine', 'building-factory'}
        entries = [item for _, _, icons in ICON_GROUPS for item in icons]
        self.assertEqual(len(entries), len(ICON_INDEX))
        self.assertEqual(len(ICON_GROUPS), 11)
        self.assertTrue(150 <= len(entries) <= 200)
        self.assertTrue(legacy <= ICON_INDEX.keys())
        self.assertTrue(all(re.fullmatch(ICON_ID_PATTERN, identifier) and label and keywords
                            for identifier, label, keywords in entries))
        css_path = Path(finders.find('vendor/tabler-icons/dist/tabler-icons.min.css'))
        css = css_path.read_text(encoding='utf-8')
        glyphs = set(re.findall(r'\.ti-([a-z0-9-]+)::?before', css))
        self.assertEqual(set(ICON_INDEX) - glyphs, set())
        sources = re.findall(r'url\("(\./fonts/[^"?]+)', css)
        self.assertTrue(sources)
        for source in sources:
            self.assertTrue((css_path.parent / source).is_file())


class EquipmentIconTests(TestCase):
    ajax = {'X-Requested-With': 'XMLHttpRequest'}

    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.root = users.create_superuser(username='icon-root')
        cls.designer = users.create_user(username='icon-designer')
        hire(cls.designer, create_position(DESIGNER))
        cls.category = EquipmentCategory.objects.create(name='Роботы', icon='automation')
        cls.version = create_equipment(name='Манипулятор', category_id=cls.category.pk, actor=cls.root)
        cls.other_version = create_equipment(name='Закреплённая модель', category_id=cls.category.pk,
                                             actor=cls.root, responsible_designer_id=cls.designer.pk)

    def setUp(self):
        self.client.force_login(self.root)

    def test_create_category_with_icon_inline_and_in_references(self):
        inline = self.client.post(reverse('equipment:create_category'), {'name': 'Механика', 'icon': 'engine'})
        self.assertEqual(inline.status_code, 201)
        self.assertEqual(inline.json()['icon'], 'engine')
        self.assertEqual(EquipmentCategory.objects.get(name='Механика').icon, 'engine')
        response = self.client.post(reverse('equipment:reference_create', args=['categories', 'create']),
                                    {'name': 'Транспорт', 'icon': 'truck'}, headers=self.ajax)
        self.assertEqual(response.status_code, 200)
        self.assertIn('ti-truck', response.json()['html'])
        self.assertEqual(EquipmentCategory.objects.get(name='Транспорт').icon, 'truck')

    def test_change_category_icon_updates_reference_and_inheriting_catalog_card(self):
        url = reverse('equipment:reference_change', args=['categories', self.category.pk, 'edit'])
        response = self.client.post(url, {'name': self.category.name, 'icon': 'package'}, headers=self.ajax)
        self.assertEqual(response.status_code, 200)
        self.assertIn('ti-package', response.json()['html'])
        self.assertContains(self.client.get(reverse('equipment:catalog_results')), 'ti-package')

    def test_edit_production_area_icon_and_keep_its_code(self):
        area = ProductionArea.objects.get(code='welding')
        self.assertEqual(area.icon, 'flame')
        url = reverse('equipment:reference_change', args=['areas', area.pk, 'edit'])
        response = self.client.post(url, {'name': area.name, 'icon': 'tools'}, headers=self.ajax)
        self.assertEqual(response.status_code, 200)
        self.assertIn('ti-tools', response.json()['html'])
        area.refresh_from_db()
        self.assertEqual((area.code, area.icon), ('welding', 'tools'))

    def test_equipment_icon_inherits_category_then_uses_standard_fallback(self):
        model = self.version.equipment
        self.assertEqual(model.display_icon, 'automation')
        self.assertContains(self.client.get(reverse('equipment:detail', args=[model.pk])), 'ti-automation')
        self.category.icon = ''
        self.category.save(update_fields=['icon'])
        model.refresh_from_db()
        self.assertEqual(model.display_icon, 'settings')
        self.assertContains(self.client.get(reverse('equipment:catalog_results')), 'ti-settings')

    def test_individual_icon_creation_update_and_reset(self):
        response = self.client.post(reverse('equipment:catalog'), {
            'name': 'Модель с индивидуальной иконкой', 'category': self.category.pk, 'icon': 'engine',
        })
        self.assertEqual(response.status_code, 302)
        model = Equipment.objects.get(name='Модель с индивидуальной иконкой')
        self.assertEqual(model.display_icon, 'engine')
        url = reverse('equipment:update_icon', args=[model.pk])
        for value, expected in [('truck', 'truck'), ('', 'automation')]:
            response = self.client.post(url, {'icon': value, 'revision': model.versions.get().revision,
                                              'equipment_updated_at': model.updated_at.isoformat()}, headers=self.ajax)
            self.assertEqual(response.status_code, 200)
            self.assertIn(f'ti-{expected}', response.json()['html'])
            model.refresh_from_db()
            self.assertEqual((model.icon, model.display_icon), (value, expected))
        entry = model.change_log.filter(action='update_equipment').first()
        self.assertEqual((entry.old_values['icon'], entry.new_values['icon']), ('truck', ''))
        self.assertEqual(model.versions.get().revision, 3)

    def test_copy_inherits_individual_icon_and_new_version_shares_model(self):
        model = update_equipment(equipment_id=self.version.equipment_id, actor=self.root, icon='truck')
        clone = copy_equipment(source_version_id=self.version.pk, name='Копия', actor=self.root)
        self.assertEqual(clone.equipment.icon, 'truck')
        EquipmentVersion.objects.filter(pk=self.version.pk).update(status=EquipmentVersion.Status.APPROVED)
        fresh = create_new_version(source_version_id=self.version.pk, expected_revision=1, actor=self.root)
        self.assertEqual((fresh.equipment_id, fresh.equipment.icon), (model.pk, 'truck'))
        self.assertNotIn('icon', [field.name for field in EquipmentVersion._meta.fields])

    def test_unknown_identifiers_fail_in_forms_services_and_database(self):
        value = 'bolt" onclick="alert(1)'
        url = reverse('equipment:update_icon', args=[self.version.equipment_id])
        self.assertEqual(self.client.post(url, {'icon': value}, headers=self.ajax).status_code, 400)
        inline = self.client.post(reverse('equipment:create_category'), {'name': 'Недопустимая', 'icon': value})
        self.assertEqual(inline.status_code, 400)
        with self.assertRaises(ValidationError):
            save_reference(EquipmentCategory, pk=self.category.pk, actor=self.root, icon='arbitrary-class')
        with self.assertRaises(ValidationError):
            create_equipment(name='Недопустимая', category_id=self.category.pk, actor=self.root, icon='arbitrary-class')
        for model, pk in ((Equipment, self.version.equipment_id), (EquipmentCategory, self.category.pk),
                          (ProductionArea, ProductionArea.objects.get(code='welding').pk)):
            with self.subTest(model=model), self.assertRaises(IntegrityError), transaction.atomic():
                model.objects.filter(pk=pk).update(icon=value)
        self.assertEqual(resolve_icon('arbitrary-class'), 'settings')

    def test_grouped_picker_accepts_new_icon_and_exposes_russian_search_terms(self):
        picker = self.client.get(reverse('equipment:catalog'))
        self.assertContains(picker, '<optgroup label="Электрика и электроника">')
        self.assertContains(picker, 'data-group="industrial"')
        self.assertContains(picker, 'data-keywords="сварка горелка огонь нагрев обжиг"')
        response = self.client.post(reverse('equipment:create_category'), {'name': 'Электроника', 'icon': 'circuit-resistor'})
        self.assertEqual(response.status_code, 201)
        self.assertEqual(EquipmentCategory.objects.get(name='Электроника').icon, 'circuit-resistor')

    def test_permissions_and_lifecycle_constraints_apply_to_icon_change(self):
        self.client.force_login(self.designer)
        self.assertEqual(self.client.post(reverse('equipment:create_category'), {'name': 'Запрет'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('equipment:reference_change', args=['categories', self.category.pk,
                                                                                      'edit']),
                                          {'name': self.category.name, 'icon': 'truck'}).status_code, 403)
        other = get_user_model().objects.create_user(username='other-designer')
        hire(other, *self.designer.current_positions)
        self.client.force_login(other)
        url = reverse('equipment:update_icon', args=[self.other_version.equipment_id])
        self.assertEqual(self.client.post(url, {'icon': 'truck'}).status_code, 403)
        self.client.force_login(self.designer)
        self.assertEqual(self.client.post(url, {'icon': 'tools', 'revision': self.other_version.revision,
                                              'equipment_updated_at': self.other_version.equipment.updated_at.isoformat()},
                                          headers=self.ajax).status_code, 200)
        EquipmentVersion.objects.create(equipment_id=self.other_version.equipment_id, number='2.0',
                                        status=EquipmentVersion.Status.PENDING, created_by=self.designer)
        self.assertEqual(self.client.post(url, {'icon': 'truck'}, headers=self.ajax).status_code, 400)
        with self.assertRaises(DraftRequired):
            update_equipment(equipment_id=self.other_version.equipment_id, actor=self.root, icon='truck')
        EquipmentVersion.objects.filter(pk=self.version.pk).update(status=EquipmentVersion.Status.APPROVED)
        with self.assertRaises(DraftRequired):
            update_equipment(equipment_id=self.version.equipment_id, actor=self.root, icon='truck')


class VisualIconMigrationTests(TransactionTestCase):
    before = [('equipment', '0006_lifecycle_history')]
    visual_icons = [('equipment', '0007_visual_icons')]
    after = [('equipment', '0008_expand_icon_catalog')]

    def test_existing_data_and_user_icons_survive_seeding(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(self.before)
        old = executor.loader.project_state(self.before).apps
        user = old.get_model('custom_user', 'User').objects.create(username='migration-user')
        category = old.get_model('equipment', 'EquipmentCategory').objects.create(name='Миграция')
        model = old.get_model('equipment', 'Equipment').objects.create(
            name='Существующая модель', category_id=category.pk, created_by_id=user.pk,
        )
        old.get_model('equipment', 'EquipmentVersion').objects.create(
            equipment_id=model.pk, created_by_id=user.pk, description='Сохраняемый состав',
        )
        old.get_model('equipment', 'ProductionArea').objects.update_or_create(
            code='welding', defaults={'name': 'Переименованный цех', 'is_active': False},
        )
        custom = old.get_model('equipment', 'ProductionArea').objects.create(code='custom', name='Свой участок')

        executor = MigrationExecutor(connection)
        executor.migrate(self.visual_icons)
        previous = executor.loader.project_state(self.visual_icons).apps
        previous.get_model('equipment', 'Equipment').objects.filter(pk=model.pk).update(icon='truck')
        previous.get_model('equipment', 'EquipmentCategory').objects.filter(pk=category.pk).update(icon='assembly')
        MigrationExecutor(connection).migrate(self.after)
        MigrationExecutor(connection).migrate(latest)
        updated = Equipment.objects.get(pk=model.pk)
        self.assertEqual((updated.category_id, updated.icon, updated.category.icon), (category.pk, 'truck', 'assembly'))
        self.assertFalse(updated.photo or updated.photo_thumbnail)
        self.assertEqual(updated.versions.get().description, 'Сохраняемый состав')
        area = ProductionArea.objects.get(code='welding')
        self.assertEqual((area.name, area.is_active, area.icon), ('Переименованный цех', False, 'flame'))
        self.assertEqual(ProductionArea.objects.get(pk=custom.pk).icon, '')
        area.icon = 'bolt'
        area.save(update_fields=['icon'])
        migration = import_module('equipment.migrations.0007_visual_icons')
        with connection.schema_editor() as editor:
            migration.seed_standard_icons(apps, editor)
        area.refresh_from_db()
        self.assertEqual(area.icon, 'bolt')

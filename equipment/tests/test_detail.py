from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse
from PIL import Image

from custom_user.models import Position
from equipment.models import Equipment, EquipmentCategory, EquipmentVersion, Part, ProductionArea, PurchasedComponent
from equipment.permissions import DESIGNER
from equipment.services.equipment import create_equipment, update_equipment
from warehouse.models import GoodsKind, GoodsNomenclature, GoodsSpec, MaterialMark, MaterialType, MetalKind, MetalNomenclature

from .access_fixtures import create_position, hire


class EquipmentDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.root = users.create_superuser(username='stage62-root')
        cls.designer = users.create_user(username='stage62-designer')
        cls.other_designer = users.create_user(username='stage62-foreign-designer')
        position = create_position(DESIGNER)
        hire(cls.designer, position)
        hire(cls.other_designer, position)
        cls.category = EquipmentCategory.objects.create(name='Роликовые системы', icon='automation')
        cls.version = create_equipment(name='Модель с составом', category_id=cls.category.pk, actor=cls.designer)
        cls.other = create_equipment(name='Другая модель', category_id=cls.category.pk, actor=cls.other_designer)
        cls.area = ProductionArea.objects.create(name='Учебная сборка', code='test-build', icon='tools')
        cls.archive = ProductionArea.objects.create(name='Архив участка', code='test-archived', is_active=False)
        goods_kind = GoodsKind.objects.create(name='Тестовые крепления', unit='pcs')
        cls.material_type = MaterialType.objects.create(name='Учебная сталь')
        mark = MaterialMark.objects.create(name='Метка А12', material_type=cls.material_type)
        spec = GoodsSpec.objects.create(kind=goods_kind, type=cls.material_type, mark=mark, name='М8 × 30')
        cls.goods = GoodsNomenclature.objects.create(kind=goods_kind, spec=spec, name='Код КР-008')
        metal_kind = MetalKind.objects.create(name='Профиль учебный', geometry_fields=['width_mm'])
        cls.metal = MetalNomenclature.objects.create(kind=metal_kind, type=cls.material_type, mark=mark, width_mm=25)

    def setUp(self):
        self.client.force_login(self.designer)

    def url(self, name, *args, version=None, unit=None):
        selected = version or self.version
        return reverse(f'equipment:{name}', args=[selected.equipment_id, selected.pk, *args],
                       query={'unit': unit.pk} if unit else None)

    def change(self, kind, fields, *, item=None, action=None, unit=None):
        self.version.refresh_from_db()
        args = (kind, item.pk, action or 'edit') if item else (kind, 'add')
        return self.client.post(self.url('position_editor' if item else 'position_add', *args, unit=unit),
                                {'revision': self.version.revision, **fields})

    def add_unit(self, name, parent=None, quantity=2, order=0):
        response = self.change('assembly', {'name': name, 'parent': parent.pk if parent else '',
                                            'quantity': quantity, 'display_order': order}, unit=parent)
        self.assertEqual(response.status_code, 200, response.content)
        return self.version.assembly_units.get(name=name)

    def part_data(self, **fields):
        return {'name': 'Пластина', 'drawing_number': 'А.01', 'quantity': 3,
                'operations-INITIAL_FORMS': 0, 'operations-TOTAL_FORMS': 0, **fields}

    def update_model(self, version=None, **fields):
        version = version or self.version
        version.refresh_from_db()
        return self.client.post(self.url('model_editor', 'edit', version=version), {
            'revision': version.revision, 'equipment_updated_at': version.equipment.updated_at.isoformat(),
            'name': version.equipment.name, 'category': self.category.pk, **fields,
        })

    def test_cards_deep_navigation_order_and_dynamic_counts(self):
        root = self.add_unit('Верхний узел', quantity=3, order=20)
        first = self.add_unit('Первый узел', order=10)
        child = root
        for level in range(8):
            child = self.add_unit(f'Вложенный {level}', parent=child, quantity=2)
        response = self.client.get(self.url('version_detail'))
        self.assertContains(response, f'data-unit-id="{root.pk}"')
        self.assertLess(response.content.index(f'data-unit-id="{first.pk}"'.encode()),
                        response.content.index(f'data-unit-id="{root.pk}"'.encode()))
        part = self.change('part', self.part_data(parent=child.pk), unit=child)
        self.assertEqual(part.status_code, 200, part.content)
        fragment = part.json()
        self.assertEqual(fragment['unit_id'], child.pk)
        self.assertIn('Вложенный 0', fragment['unit'])
        self.assertIn('Пластина', fragment['unit'])
        self.assertIn('2304 шт', fragment['overview'])
        self.assertIn('unit-parts-tab', fragment['unit'])

    def test_move_cycle_delete_preview_and_revision(self):
        root = self.add_unit('Рама')
        child = self.add_unit('Угол', parent=root)
        cycle = self.change('assembly', {'name': root.name, 'parent': child.pk, 'quantity': 2, 'display_order': 0},
                            item=root, unit=root)
        self.assertEqual(cycle.status_code, 400)
        part = self.change('part', self.part_data(parent=child.pk), unit=child)
        self.assertEqual(part.status_code, 200, part.content)
        saved = self.version.parts.get()
        moved = self.change('part', self.part_data(parent=''), item=saved, unit=child)
        self.assertEqual(moved.status_code, 200, moved.content)
        self.assertIn(saved.name, moved.json()['overview'])
        self.assertNotIn(saved.name, moved.json()['unit'])
        self.assertTrue(self.version.equipment.change_log.filter(action='move', object_id=saved.pk).exists())
        branch_url = self.url('position_editor', 'assembly', root.pk, 'delete', unit=root)
        self.assertContains(self.client.get(branch_url), 'Подузлы')
        self.version.refresh_from_db()
        self.assertEqual(self.client.post(branch_url, {'revision': self.version.revision}).status_code, 400)
        conflict = self.client.post(branch_url, {'revision': self.version.revision - 1, 'confirm': 'yes'})
        self.assertEqual(conflict.status_code, 409)
        self.assertIn('другим сотрудником', conflict.json()['errors'][0])
        removed = self.client.post(branch_url, {'revision': self.version.revision, 'confirm': 'yes'})
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertIsNone(removed.json()['unit_id'])
        self.assertFalse(self.version.assembly_units.exists())
        self.assertTrue(self.version.parts.filter(pk=saved.pk, assembly_unit__isnull=True).exists())
        self.assertEqual(self.change('part', {'confirm': 'yes'}, item=saved, action='delete').status_code, 200)
        self.assertFalse(self.version.parts.exists())

    def test_search_binding_decimal_norm_and_imported_component_move(self):
        search = self.client.get(self.url('nomenclature'), {'q': 'учебная а12 25'})
        self.assertEqual(search.json()['results'][0]['value'], f'metal:{self.metal.pk}')
        goods = self.client.get(self.url('nomenclature'), {'q': 'кр-008 м8', 'kind': 'component'}).json()['results']
        self.assertEqual(goods[0]['value'], f'goods:{self.goods.pk}')
        imported = Part.objects.create(version=self.version, name='Импорт', quantity=1, excel_source={'name': 'Импорт'})
        bound = self.change('part', self.part_data(material=f'metal:{self.metal.pk}', length_mm=147), item=imported)
        self.assertEqual(bound.status_code, 200, bound.content)
        imported.refresh_from_db()
        self.assertEqual((imported.material_consumption, imported.consumption_unit), (Decimal('0.147'), 'm'))
        self.assertEqual(imported.excel_source['name'], 'Импорт')
        root = self.add_unit('Рама')
        component = PurchasedComponent.objects.create(version=self.version, quantity=4, unit='pcs',
                                                       excel_source={'name': 'Исходный болт'})
        self.assertContains(self.client.get(self.url('version_detail')), 'Требуется сопоставление')
        response = self.change('component', {'quantity': 4, 'parent': root.pk}, item=component)
        self.assertEqual(response.status_code, 200, response.content)
        response = self.change('component', {'quantity': 4, 'parent': root.pk, 'material': f'goods:{self.goods.pk}'},
                               item=component, unit=root)
        self.assertEqual(response.status_code, 200, response.content)
        component.refresh_from_db()
        self.assertEqual((component.goods_nomenclature_id, component.assembly_unit_id), (self.goods.pk, root.pk))
        self.assertNotIn('Требуется сопоставление', response.json()['unit'])
        self.assertEqual(self.change('component', {'confirm': 'yes'}, item=component, action='delete', unit=root).status_code, 200)

    def test_operation_forms_preserve_archived_assignments_and_save_atomically(self):
        root = self.add_unit('Узел с операциями')
        payload = self.part_data(parent=root.pk, **{
            'operations-TOTAL_FORMS': 2, 'operations-0-area': self.area.pk, 'operations-0-work_description': 'Сборка',
            'operations-1-area': self.archive.pk,
        })
        response = self.change('part', payload, unit=root)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(self.version.parts.exists())
        payload['operations-1-area'] = self.area.pk
        payload['operations-1-display_order'] = 1
        response = self.change('part', payload, unit=root)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('Учебная сборка', response.json()['unit'])
        item = self.version.parts.get()
        self.assertEqual(item.operations.count(), 2)
        self.area.is_active = False
        self.area.save(update_fields=['is_active'])
        payload.update({'operations-INITIAL_FORMS': 2, 'operations-0-work_description': 'Проверка',
                        'operations-0-display_order': 1, 'operations-1-DELETE': 'on'})
        self.assertEqual(self.change('part', payload, item=item, unit=root).status_code, 200)
        self.assertEqual(item.operations.get().work_description, 'Проверка')
        self.assertEqual(self.change('operation', {'area': self.area.pk}, unit=root).status_code, 400)
        active = ProductionArea.objects.create(name='Резка', code='stage62-cut')
        self.assertEqual(self.change('operation', {'area': active.pk}, unit=root).status_code, 200)
        operation = root.operations.get()
        self.assertEqual(self.change('operation', {'area': active.pk, 'work_description': 'Обрезать'},
                                     item=operation, unit=root).status_code, 200)
        self.assertEqual(self.change('operation', {'confirm': 'yes'}, item=operation, action='delete', unit=root).status_code, 200)
        self.assertTrue(self.version.equipment.change_log.filter(action='delete', object_type='productionoperation').exists())

    def test_access_csrf_foreign_ids_and_readonly_statuses(self):
        unit = self.add_unit('Узел защищённой модели')
        foreign = self.other.assembly_units.create(name='Другой узел')
        self.assertEqual(self.client.get(self.url('structure', unit=foreign)).status_code, 404)
        self.assertEqual(self.client.get(self.url('position_editor', 'assembly', foreign.pk, 'edit')).status_code, 404)
        self.assertEqual(self.client.get(self.url('nomenclature', version=self.other), {'q': 'М8'}).status_code, 403)
        self.assertEqual(self.client.get(self.url('version_detail', version=self.other)).status_code, 200)
        self.assertEqual(self.client.post(self.url('position_add', 'assembly', 'add', version=self.other)).status_code, 403)
        wrong_model = reverse('equipment:structure', args=[self.version.equipment_id, self.other.pk])
        self.assertEqual(self.client.get(wrong_model).status_code, 404)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.designer)
        self.assertEqual(csrf.post(self.url('position_add', 'assembly', 'add')).status_code, 403)
        for status in ('pending', 'approved', 'archived'):
            EquipmentVersion.objects.filter(pk=self.version.pk).update(status=status)
            fragment = self.client.get(self.url('structure', unit=unit)).json()
            self.assertIn(unit.name, fragment['unit'])
            self.assertNotIn('data-editor-url', fragment['unit'])
            self.assertEqual(self.change('assembly', {'name': 'Запрет'}, item=unit).status_code, 403)
            self.assertEqual(self.update_model().status_code, 403)

    def test_edit_snapshot_and_shared_metadata_conflict(self):
        self.client.force_login(self.root)
        snapshot = self.version.equipment.versions.create(number='1.1', created_by=self.root, status='approved',
                                                          equipment_name_snapshot='Исходное имя', description='Снимок')
        parallel = self.version.equipment.versions.create(number='1.2', created_by=self.root)
        timestamp = self.version.equipment.updated_at.isoformat()
        result = self.update_model(name='Новое имя', description='Новый черновик', notes='Заметки', icon='truck',
                                   responsible_designer=self.other_designer.pk)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertIn('Новое имя', result.json()['overview'])
        self.assertIn('Исходное имя', self.client.get(self.url('version_detail', version=snapshot)).content.decode())
        snapshot.refresh_from_db()
        self.assertEqual((snapshot.description, snapshot.revision), ('Снимок', 1))
        conflict = self.update_model(parallel, name='Устаревшие данные', equipment_updated_at=timestamp)
        self.assertEqual(conflict.status_code, 409)
        actions = self.version.equipment.change_log.values_list('action', flat=True)
        self.assertTrue({'assign_designer', 'update_version_details', 'update_equipment'} <= set(actions))

    def test_copy_from_view_keeps_composition_and_creates_independent_draft(self):
        root = self.add_unit('Исходный узел')
        self.assertEqual(self.change('part', self.part_data(parent=root.pk, **{
            'operations-TOTAL_FORMS': 1, 'operations-0-area': self.area.pk,
        }), unit=root).status_code, 200)
        self.version.refresh_from_db()
        response = self.client.post(self.url('model_editor', 'copy'), {
            'revision': self.version.revision, 'equipment_updated_at': self.version.equipment.updated_at.isoformat(),
            'name': 'Копия модели', 'category': self.category.pk, 'responsible_designer': self.designer.pk,
        })
        self.assertEqual(response.status_code, 200, response.content)
        clone = Equipment.objects.get(name='Копия модели').versions.get()
        self.assertEqual((clone.number, clone.status), ('1.0', 'draft'))
        self.assertNotEqual(clone.assembly_units.get().pk, root.pk)
        self.assertEqual(clone.parts.get().operations.get().area_id, self.area.pk)


class EquipmentPhotoTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(username='photo-root')
        cls.outsider = get_user_model().objects.create_user(username='photo-outsider')
        hire(cls.outsider, Position.objects.create(name='Оператор фотокаталога'))
        cls.category = EquipmentCategory.objects.create(name='Фотокаталог', icon='automation')

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.media = Path(temporary.name)
        override = self.settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.client.force_login(self.user)

    def upload(self, format='PNG', size=(1900, 950), mode='RGB'):
        buffer = BytesIO()
        Image.new(mode, size).save(buffer, format)
        return SimpleUploadedFile('пользовательский-файл.bin', buffer.getvalue(), content_type='application/octet-stream')

    def create(self, upload):
        return self.client.post(reverse('equipment:catalog'), {
            'name': 'Модель с фотографией', 'category': self.category.pk, 'photo': upload, 'icon': 'truck',
        })

    def edit(self, equipment, **fields):
        equipment.refresh_from_db()
        version = equipment.versions.get(status='draft')
        return self.client.post(reverse('equipment:model_editor', args=[equipment.pk, version.pk, 'edit']), {
            'revision': version.revision, 'equipment_updated_at': equipment.updated_at.isoformat(),
            'name': equipment.name, 'category': self.category.pk, 'icon': equipment.icon, **fields,
        })

    def files(self):
        return {file.name for file in self.media.rglob('*.webp')}

    def test_upload_thumbnails_priority_and_authorized_access(self):
        response = self.create(self.upload())
        self.assertEqual(response.status_code, 302)
        equipment = Equipment.objects.get()
        self.assertEqual(len(self.files()), 2)
        for field, size in ((equipment.photo, (1600, 800)), (equipment.photo_thumbnail, (256, 128))):
            with field.open('rb') as file, Image.open(file) as image:
                self.assertEqual((image.format, image.size), ('WEBP', size))
                self.assertFalse(image.getexif())
        thumbnail = reverse('equipment:photo', args=[equipment.pk, 'thumbnail'])
        full = reverse('equipment:photo', args=[equipment.pk, 'full'])
        catalog = self.client.get(reverse('equipment:catalog_results'))
        self.assertContains(catalog, thumbnail)
        self.assertNotContains(catalog, 'ti-truck')
        self.assertContains(self.client.get(response.url), full)
        approved = equipment.versions.create(number='1.1', status='approved', created_by=self.user)
        self.assertContains(self.client.get(reverse('equipment:version_detail', args=[equipment.pk, approved.pk])), full)
        stream = self.client.get(full)
        self.assertEqual(stream.status_code, 200)
        self.assertEqual(stream['Cache-Control'], 'private, no-store')
        self.assertTrue(b''.join(stream.streaming_content).startswith(b'RIFF'))
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(full).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(thumbnail).status_code, 302)
        self.assertEqual(self.client.get(f'/media/{equipment.photo.name}').status_code, 404)

    def test_rejects_bad_formats_corrupt_files_and_size_limits(self):
        for file in (
            SimpleUploadedFile('malformed.jpg', b'<html>text</html>'),
            SimpleUploadedFile('photo.png', b'\x89PNG\r\n\x1a\n'),
            self.upload(format='BMP', size=(16, 16)), self.upload(size=(6000, 5000), mode='1'),
            SimpleUploadedFile('large.png', b'0' * (10 * 1024 * 1024 + 1)),
        ):
            with self.subTest(file=file.name):
                response = self.create(file)
                self.assertEqual(response.status_code, 200)
                self.assertIn('photo', response.context['create_form'].errors)
                self.assertFalse(self.files())
                self.assertFalse(Equipment.objects.exists())

    def test_replace_remove_copy_and_rollback(self):
        self.assertEqual(self.create(self.upload(format='JPEG', size=(64, 32))).status_code, 302)
        equipment = Equipment.objects.get()
        original_files = self.files()
        with equipment.photo.open('rb') as file, Image.open(file) as image:
            self.assertEqual(image.size, (64, 32))
        with patch('equipment.services.equipment._log_event', side_effect=RuntimeError('test rollback')):
            with self.assertRaises(RuntimeError):
                self.edit(equipment, photo=self.upload(format='WEBP', size=(120, 60)))
        self.assertEqual(self.files(), original_files)
        equipment.refresh_from_db()
        self.assertIn(Path(equipment.photo.name).name, original_files)
        version = equipment.versions.get()
        copied = self.client.post(reverse('equipment:model_editor', args=[equipment.pk, version.pk, 'copy']), {
            'revision': version.revision, 'equipment_updated_at': equipment.updated_at.isoformat(),
            'name': 'Копия с фотографией', 'category': self.category.pk,
        })
        self.assertEqual(copied.status_code, 200, copied.content)
        clone = Equipment.objects.get(name='Копия с фотографией')
        clone_files = self.files() - original_files
        self.assertEqual(len(clone_files), 2)
        self.assertNotEqual(equipment.photo.name, clone.photo.name)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.edit(clone, photo=self.upload(size=(200, 150)))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(original_files <= self.files())
        self.assertTrue(clone_files.isdisjoint(self.files()))
        with self.captureOnCommitCallbacks(execute=True):
            removed = self.edit(clone, remove_photo='on')
        self.assertEqual(removed.status_code, 200, removed.content)
        self.assertIn('ti-truck', removed.json()['overview'])
        self.assertEqual(self.files(), original_files)
        events = clone.change_log.filter(action='update_photo').values_list('new_values', flat=True)
        self.assertEqual([entry['photo'] for entry in events], ['remove', 'replace', 'copy'])

    def test_photo_replacement_requires_expected_revision(self):
        self.assertEqual(self.create(self.upload(size=(64, 32))).status_code, 302)
        equipment = Equipment.objects.get()
        version = equipment.versions.get()
        update_equipment(equipment_id=equipment.pk, version_id=version.pk, expected_revision=1,
                         actor=self.user, notes='Сохранено другим сотрудником')
        existing = self.files()
        response = self.edit(equipment, revision=1, photo=self.upload(size=(16, 16)))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(self.files(), existing)

    def test_partial_storage_failure_removes_saved_file(self):
        storage = Equipment._meta.get_field('photo').storage
        save = storage.save
        calls = []

        def fail_thumbnail(name, file, **kwargs):
            calls.append(name)
            if len(calls) == 2:
                raise OSError('test storage failure')
            return save(name, file, **kwargs)

        with patch.object(storage, 'save', side_effect=fail_thumbnail):
            response = self.create(self.upload(size=(100, 50)))
        self.assertIn('photo', response.context['create_form'].errors)
        self.assertEqual(len(calls), 2)
        self.assertFalse(Equipment.objects.exists())
        self.assertFalse(self.files())

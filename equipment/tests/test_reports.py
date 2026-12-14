from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from custom_user.models import Position
from equipment.models import (
    AssemblyUnit, EquipmentCategory, EquipmentVersion, Part, ProductionArea, ProductionOperation, PurchasedComponent,
)
from equipment.permissions import DESIGNER
from equipment.services.equipment import create_equipment
from equipment.services.lifecycle import approve_version, archive_version, submit_for_approval
from warehouse.models import GoodsKind, GoodsNomenclature

from .access_fixtures import create_position, hire


class EquipmentReportsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.editor = users.create_user(username='report-editor')
        cls.viewer = users.create_user(username='report-viewer')
        cls.denied = users.create_user(username='report-denied')
        cls.approver = users.create_superuser(username='report-approver')
        position = create_position(DESIGNER)
        hire(cls.editor, position)
        hire(cls.viewer, position)
        hire(cls.denied, Position.objects.create(name='Оператор без доступа к ведомостям'))
        cls.category = EquipmentCategory.objects.create(name='Категория ведомости')
        cls.version = create_equipment(name='Оборудование для отчёта', category_id=cls.category.pk, actor=cls.editor)
        cls.other = create_equipment(name='Пустой шаблон', category_id=cls.category.pk, actor=cls.viewer)
        cls.stock_kind = GoodsKind.objects.create(name='Исходный складской вид', unit='pcs')
        cls.goods = GoodsNomenclature.objects.create(kind=cls.stock_kind, name='Исходная номенклатура')
        cls.same_name = GoodsNomenclature.objects.create(kind=cls.stock_kind, name=cls.goods.name)
        cls.area = ProductionArea.objects.create(name='Исходный участок', code='report-area', icon='flame')
        cls.root = AssemblyUnit.objects.create(version=cls.version, name='Рама', quantity=2)
        cls.child = AssemblyUnit.objects.create(version=cls.version, parent=cls.root, name='Вставка', quantity=3)
        cls.part = Part.objects.create(
            version=cls.version, assembly_unit=cls.child, name='Накладка', drawing_number='Д-42', quantity=4,
            goods_nomenclature=cls.goods, material_consumption=Decimal('0.125'), consumption_unit='m',
        )
        cls.direct = Part.objects.create(
            version=cls.version, name='Кронштейн', quantity=2, goods_nomenclature=cls.goods,
            material_consumption=Decimal('0.250'), consumption_unit='m',
        )
        cls.component = PurchasedComponent.objects.create(
            version=cls.version, goods_nomenclature=cls.goods, quantity=1, unit='pcs', assembly_unit=cls.child,
        )
        PurchasedComponent.objects.create(version=cls.version, goods_nomenclature=cls.goods, quantity=2, unit='pcs')
        ProductionOperation.objects.bulk_create([
            ProductionOperation(part=cls.part, area=cls.area, work_description='Сверлить'),
            ProductionOperation(part=cls.part, area=cls.area, work_description='Разметить', display_order=1),
            ProductionOperation(assembly_unit=cls.child, area=cls.area, work_description='Собрать'),
        ])

    def setUp(self):
        self.client.force_login(self.editor)

    def url(self, name, *args, version=None):
        version = version or self.version
        return reverse(f'equipment:{name}', args=[version.equipment_id, version.pk, *args])

    def details(self, kind, key):
        response = self.client.get(self.url('report_detail', kind, key))
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['html']

    def test_summary_and_drilldown_account_for_nested_and_direct_positions(self):
        response = self.client.get(self.url('version_detail'))
        self.assertContains(response, 'Потребность в материалах')
        self.assertContains(response, 'Покупные комплектующие')
        self.assertContains(response, 'Сводка по производственным участкам')
        material, = response.context['materials']
        self.assertEqual((len(material.rows), material.quantity), (2, Decimal('3.500')))
        purchase, = response.context['linked_purchases']
        self.assertEqual((len(purchase.rows), purchase.quantity), (2, Decimal(8)))
        area, = response.context['production']
        self.assertEqual((len(area.parts), area.total_parts, len(area.assemblies), area.total_assemblies), (1, 24, 1, 6))
        self.assertEqual((area.operation_count, area.total_operation_executions), (3, 54))
        material_html = self.details('material', f'goods-{self.goods.pk}-m')
        for value in ('Накладка', 'Д-42', 'Рама / Вставка', 'Кронштейн', 'Множитель вложенности', '0,125'):
            self.assertIn(value, material_html)
        self.assertIn('Рама / Вставка', self.details('purchase', f'goods-{self.goods.pk}-pcs'))
        production_html = self.details('production', self.area.pk)
        for value in ('Разметить', 'Сверлить', 'Собрать', 'Сборочный узел', 'data-report-type'):
            self.assertIn(value, production_html)

    def test_incomplete_materials_and_same_name_or_different_units(self):
        for name, material, rate, unit, source in (
            ('Без нормы', self.goods, None, '', {}),
            ('Импортированный материал', None, Decimal('2'), 'kg', {'material': 'Лист из Excel'}),
            ('Без материала', None, None, '', {}),
            ('Другой расход', self.goods, Decimal('1'), 'kg', {}),
            ('Другая номенклатура', self.same_name, Decimal('2'), 'm', {}),
        ):
            Part.objects.create(version=self.version, name=name, goods_nomenclature=material,
                                material_consumption=rate, consumption_unit=unit, excel_source=source)
        foreign = AssemblyUnit.objects.create(version=self.other, name='Узел другой версии')
        Part.objects.create(version=self.version, assembly_unit=foreign, name='Повреждённая привязка',
                            goods_nomenclature=self.goods, material_consumption=Decimal('2'), consumption_unit='m')
        response = self.client.get(self.url('version_detail'))
        groups = {group.key: group for group in response.context['materials']}
        self.assertEqual(groups[f'goods-{self.goods.pk}-m'].quantity, Decimal('3.5'))
        self.assertTrue(groups[f'goods-{self.goods.pk}-m'].incomplete)
        self.assertEqual(groups[f'goods-{self.goods.pk}-kg'].quantity, Decimal(1))
        self.assertEqual(groups[f'goods-{self.same_name.pk}-m'].quantity, Decimal(2))
        self.assertIsNone(groups[f'goods-{self.goods.pk}-unknown'].quantity)
        self.assertIn('Не указана', self.details('material', f'goods-{self.goods.pk}-unknown'))
        self.assertIn('Лист из Excel', self.details('warning', 'unlinked_material'))
        self.assertIn('Без материала', self.details('warning', 'missing_material'))
        self.assertIn('Без нормы', self.details('warning', 'missing_consumption'))
        self.assertIn('Родительский узел недоступен', self.details('warning', 'invalid_material_data'))
        self.assertNotIn(foreign.name, self.details('material', f'goods-{self.goods.pk}-m'))
        self.assertIn('Открыть редактор', self.details('warning', 'missing_operations'))

    def test_purchases_keep_imported_entries_and_units_separate(self):
        for unit in ('m', 'kg'):
            PurchasedComponent.objects.create(version=self.version, goods_nomenclature=self.goods,
                                              quantity=Decimal('0.375'), unit=unit, assembly_unit=self.child)
        for count in (2, 3):
            PurchasedComponent.objects.create(version=self.version, assembly_unit=self.root, quantity=count, unit='pcs',
                                              excel_source={'name': 'Муфта из Excel', 'drawing': 'М-404'})
        response = self.client.get(self.url('version_detail'))
        self.assertEqual({group.unit: group.quantity for group in response.context['linked_purchases']},
                         {'pcs': Decimal(8), 'm': Decimal('2.25'), 'kg': Decimal('2.25')})
        self.assertEqual([group.quantity for group in response.context['unlinked_purchases']], [Decimal(4), Decimal(6)])
        self.assertEqual(self.details('warning', 'unlinked_component').count('М-404'), 2)

    def test_published_versions_read_snapshots_and_selected_composition(self):
        latest = submit_for_approval(version_id=self.version.pk, expected_revision=self.version.revision, actor=self.editor)
        approved = approve_version(version_id=latest.pk, expected_revision=latest.revision, actor=self.approver)
        EquipmentVersion.objects.create(equipment_id=approved.equipment_id, number='2.0', created_by=self.editor)
        GoodsNomenclature.objects.filter(pk=self.goods.pk).update(name='Новое складское имя')
        GoodsKind.objects.filter(pk=self.stock_kind.pk).update(name='Новый вид', unit='kg')
        ProductionArea.objects.filter(pk=self.area.pk).update(name='Новое имя участка')
        EquipmentCategory.objects.filter(pk=self.category.pk).update(name='Новая категория')
        for status in ('approved', 'archived'):
            if status == 'archived':
                archive_version(version_id=approved.pk, expected_revision=approved.revision, actor=self.approver)
            response = self.client.get(self.url('version_detail'))
            for value in (self.goods.name, self.stock_kind.name, self.area.name, self.category.name):
                self.assertContains(response, value)
            for value in ('Новое складское имя', 'Новый вид', 'Новое имя участка', 'Новая категория'):
                self.assertNotContains(response, value)
            self.assertIn(self.goods.name, self.details('purchase', f'goods-{self.goods.pk}-pcs'))
            self.assertNotIn('Открыть редактор', self.details('warning', 'missing_operations'))
        different_version = EquipmentVersion.objects.get(equipment_id=approved.equipment_id, number='2.0')
        self.assertContains(self.client.get(self.url('version_detail', version=different_version)), 'Позиций материалов пока нет')
        self.assertEqual(self.client.get(self.url('report_detail', 'production', self.area.pk,
                                                 version=different_version)).status_code, 404)

    def test_fragments_include_current_reports_after_add_move_and_delete(self):
        response = self.client.post(self.url('position_add', 'component', 'add'), {
            'revision': self.version.revision, 'material': f'goods:{self.goods.pk}', 'quantity': '2',
            'parent': self.root.pk,
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('<td>12</td>', response.json()['overview'])
        item = self.version.purchased_components.order_by('-pk').first()
        response = self.client.post(self.url('position_editor', 'component', item.pk, 'edit'), {
            'revision': response.json()['revision'], 'material': f'goods:{self.goods.pk}', 'quantity': '2', 'parent': '',
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('<td>10</td>', response.json()['overview'])
        response = self.client.post(self.url('position_editor', 'component', item.pk, 'delete'), {
            'revision': response.json()['revision'], 'confirm': 'yes',
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('<td>8</td>', response.json()['overview'])

    def test_access_and_identifiers_are_scoped_to_the_version(self):
        detail = self.url('report_detail', 'warning', 'missing_operations')
        self.client.logout()
        self.assertEqual(self.client.get(detail).status_code, 302)
        self.client.force_login(self.denied)
        self.assertEqual(self.client.get(detail).status_code, 403)
        self.assertEqual(self.client.get(self.url('structure')).status_code, 403)
        self.client.force_login(self.viewer)
        self.assertNotIn('Открыть редактор', self.client.get(detail).json()['html'])
        self.assertEqual(self.client.get(self.url('position_editor', 'part', self.direct.pk, 'edit')).status_code, 403)
        wrong_model = reverse('equipment:report_detail', args=(self.other.equipment_id, self.version.pk,
                                                              'production', self.area.pk))
        self.assertEqual(self.client.get(wrong_model).status_code, 404)
        for kind, key in (('production', self.area.pk), ('material', f'goods-{self.goods.pk}-m'),
                          ('purchase', f'goods-{self.goods.pk}-pcs'), ('warning', 'missing_operations')):
            self.assertEqual(self.client.get(self.url('report_detail', kind, key, version=self.other)).status_code, 404)
        self.assertEqual(self.client.post(detail).status_code, 405)

    def test_report_queries_do_not_grow_with_composition_size(self):
        overview = self.url('version_detail')
        detail = self.url('report_detail', 'material', f'goods-{self.goods.pk}-m')
        with CaptureQueriesContext(connection) as initial:
            self.assertEqual(self.client.get(overview).status_code, 200)
            self.assertEqual(self.client.get(detail).status_code, 200)
        Part.objects.bulk_create([
            Part(version=self.version, assembly_unit=self.child, name=f'Деталь {index}', goods_nomenclature=self.goods,
                 material_consumption=Decimal('0.125'), consumption_unit='m') for index in range(1200)
        ])
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(overview)
            detail_response = self.client.get(detail)
        material, = response.context['materials']
        self.assertEqual(material.quantity, Decimal('903.5'))
        self.assertEqual(len(material.rows), 1202)
        self.assertIn('Деталь 1199', detail_response.json()['html'])
        self.assertLessEqual(len(large), len(initial))

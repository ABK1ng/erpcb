from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from equipment.models import (
    AssemblyUnit, Equipment, EquipmentCategory, EquipmentChangeLog, EquipmentVersion,
    Part, ProductionArea, ProductionOperation, PurchasedComponent,
)
from equipment.permissions import CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER
from equipment.services import assembly, calculations, copying, operations, parts
from equipment.services.equipment import create_equipment, update_equipment
from equipment.services.exceptions import DraftRequired, EquipmentServiceError, InvalidStructure, RevisionConflict
from warehouse.models import GoodsKind, GoodsNomenclature, MaterialMark, MaterialType, MetalKind, MetalNomenclature

from .access_fixtures import create_position, hire


class EquipmentServiceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username='author')
        cls.other_user = get_user_model().objects.create_user(username='operator')
        cls.category = EquipmentCategory.objects.create(name='Шаблоны станков')
        hire(cls.actor, create_position(DESIGNER))
        hire(cls.other_user, create_position(DEPUTY_PRODUCTION_HEAD))
        cls.chief = get_user_model().objects.create_user(username='chief')
        hire(cls.chief, create_position(CHIEF_DESIGNER))
        cls.version = create_equipment(name='Станок', category_id=cls.category.pk, actor=cls.actor)
        cls.area = ProductionArea.objects.get(code='welding')
        cls.other_area = ProductionArea.objects.get(code='assembly')
        cls.goods = cls.create_goods('Болт', GoodsKind.Unit.PCS)
        cls.metres = cls.create_goods('Кабель', GoodsKind.Unit.M)
        cls.kilos = cls.create_goods('Порошок', GoodsKind.Unit.KG)
        material_type = MaterialType.objects.create(name='Сплав')
        mark = MaterialMark.objects.create(name='Марка', material_type=material_type, density_g_cm3='7.850')
        metal_kind = MetalKind.objects.create(name='Профиль для оборудования', geometry_fields=['width_mm'])
        # Совпадение PK в разных каталогах проверяет состав ключа группировки.
        cls.metal = MetalNomenclature.objects.create(
            pk=cls.goods.pk, kind=metal_kind, type=material_type, mark=mark, width_mm=10,
            arrival_unit=MetalNomenclature.ArrivalUnit.KG,
        )

    @staticmethod
    def create_goods(name, unit):
        kind = GoodsKind.objects.create(name=name, unit=unit)
        return GoodsNomenclature.objects.create(kind=kind, name=name)

    def write(self, action, **fields):
        self.version.refresh_from_db()
        return action(
            version_id=self.version.pk, expected_revision=self.version.revision, actor=self.actor, **fields,
        )

    def new_version(self, **fields):
        return EquipmentVersion.objects.create(
            equipment=self.version.equipment, number='2.0', created_by=self.actor, **fields,
        )

    def add_tree(self):
        root = self.write(assembly.add_assembly, name='Рама', quantity=2, display_order=30)
        inner = self.write(assembly.add_assembly, name='Опора', parent_id=root.pk, quantity=3, display_order=20)
        leaf = self.write(assembly.add_assembly, name='Кронштейн', parent_id=inner.pk, drawing_number='У-01')
        return root, inner, leaf

    def test_create_and_update_equipment(self):
        self.assertEqual(self.version.status, EquipmentVersion.Status.DRAFT)
        self.assertEqual(self.version.number, '1.0')
        self.assertEqual(self.version.revision, 1)
        self.assertEqual(self.version.created_by, self.actor)
        self.assertEqual(self.version.equipment.created_by, self.actor)
        self.assertEqual(self.version.equipment.responsible_designer, self.actor)
        another = create_equipment(name='  Новый станок  ', category_id=self.category.pk, actor=self.other_user)
        self.assertEqual(another.equipment.name, 'Новый станок')
        self.assertIsNone(another.equipment.responsible_designer)
        equipment = update_equipment(
            equipment_id=another.equipment_id, actor=self.chief, name='Новая модель',
            responsible_designer_id=self.actor.pk,
        )
        self.assertEqual(equipment.name, 'Новая модель')
        self.assertEqual(equipment.responsible_designer, self.actor)
        self.assertEqual(equipment.versions.get(), another)
        explicit = create_equipment(
            name='Без назначения', category_id=self.category.pk, actor=self.actor, responsible_designer_id=None,
        )
        self.assertIsNone(explicit.equipment.responsible_designer)
        with self.assertRaises(ValidationError):
            create_equipment(name=' Станок ', category_id=self.category.pk, actor=self.actor)
        with self.assertRaises(EquipmentServiceError):
            create_equipment(name='Новая категория', category_id=self.category.pk + 99, actor=self.actor)
        self.category.is_active = False
        self.category.save(update_fields=['is_active'])
        with self.assertRaises(EquipmentServiceError):
            create_equipment(name='Неактивная категория', category_id=self.category.pk, actor=self.actor)
        with self.assertRaises(EquipmentServiceError):
            update_equipment(equipment_id=equipment.pk, category_id=self.category.pk, actor=self.actor)

    def test_create_rolls_back_when_initial_version_fails(self):
        with patch.object(EquipmentVersion, 'save', side_effect=RuntimeError('Ошибка версии')):
            with self.assertRaisesMessage(RuntimeError, 'Ошибка версии'):
                create_equipment(name='Временный', category_id=self.category.pk, actor=self.actor)
        self.assertFalse(Equipment.objects.filter(name='Временный').exists())
        self.assertEqual(EquipmentVersion.objects.count(), 1)

    def test_update_and_move_subtree(self):
        root, inner, leaf = self.add_tree()
        other_root = self.write(assembly.add_assembly, name='Вторая рама', quantity=5)
        changed = self.write(assembly.update_assembly, assembly_id=inner.pk, quantity=4, display_order=50)
        self.assertEqual((changed.quantity, changed.display_order), (4, 50))
        self.write(assembly.move_assembly, assembly_id=inner.pk, parent_id=other_root.pk)
        inner.refresh_from_db()
        leaf.refresh_from_db()
        self.assertEqual(inner.parent_id, other_root.pk)
        self.assertEqual(leaf.parent_id, inner.pk)
        self.assertFalse(root.children.exists())
        self.assertEqual(calculations.effective_quantity(
            actor=self.actor, model=AssemblyUnit, version_id=self.version.pk, position_id=leaf.pk,
        ), 20)

    def test_cycle_and_version_boundaries_roll_back_revision(self):
        root, inner, leaf = self.add_tree()
        other_version = self.new_version(status=EquipmentVersion.Status.APPROVED)
        foreign = AssemblyUnit.objects.create(version=other_version, name='Узел другой версии')
        self.version.refresh_from_db()
        revision = self.version.revision
        for destination in (leaf.pk, root.pk, foreign.pk):
            with self.subTest(destination=destination), self.assertRaises(ValidationError):
                self.write(assembly.move_assembly, assembly_id=root.pk, parent_id=destination)
        with self.assertRaises(EquipmentServiceError):
            self.write(assembly.update_assembly, assembly_id=inner.pk, version=other_version)
        with self.assertRaises(EquipmentServiceError):
            self.write(assembly.delete_assembly, assembly_id=foreign.pk)
        root.refresh_from_db()
        self.version.refresh_from_db()
        self.assertIsNone(root.parent_id)
        self.assertEqual(self.version.revision, revision)

    def test_branch_preview_and_deletion_include_all_bound_records(self):
        root, inner, leaf = self.add_tree()
        keep = self.write(parts.add_part, name='Вне ветви', assembly_unit_id=root.pk)
        part = self.write(parts.add_part, name='Деталь', assembly_unit_id=leaf.pk)
        component = self.write(
            parts.add_component, goods_nomenclature_id=self.goods.pk, quantity=3, assembly_unit_id=inner.pk,
        )
        part_operation = self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk)
        node_operation = self.write(operations.add_operation, area_id=self.area.pk, assembly_unit_id=inner.pk)
        scope = assembly.inspect_branch(actor=self.actor, version_id=self.version.pk, assembly_id=inner.pk)
        self.assertEqual(scope.assembly_unit_ids, (inner.pk, leaf.pk))
        self.assertEqual(scope.part_ids, (part.pk,))
        self.assertEqual(scope.component_ids, (component.pk,))
        self.assertEqual(set(scope.operation_ids), {part_operation.pk, node_operation.pk})
        self.assertEqual(self.write(assembly.delete_assembly, assembly_id=inner.pk), scope)
        self.assertEqual(list(self.version.assembly_units.all()), [root])
        self.assertEqual(list(self.version.parts.all()), [keep])
        self.assertFalse(self.version.purchased_components.exists())
        self.assertFalse(ProductionOperation.objects.exists())

    def test_branch_rejects_corrupt_inbound_cross_version_link(self):
        root, inner, _ = self.add_tree()
        published = self.new_version(status=EquipmentVersion.Status.APPROVED)
        other_part = Part.objects.create(version=published, name='В чужой ветви', assembly_unit=inner)
        with self.assertRaises(InvalidStructure):
            self.write(assembly.delete_assembly, assembly_id=root.pk)
        self.assertTrue(Part.objects.filter(pk=other_part.pk).exists())

    def test_part_validation_update_move_and_delete(self):
        _, inner, leaf = self.add_tree()
        part = self.write(parts.add_part, name=' Пластина ', goods_nomenclature_id=self.goods.pk)
        self.assertEqual(part.name, 'Пластина')
        self.assertIsNone(part.assembly_unit_id)
        self.assertIsNone(part.material_consumption)
        self.write(parts.move_part, part_id=part.pk, assembly_unit_id=inner.pk)
        part = self.write(
            parts.update_part, part_id=part.pk, assembly_unit_id=leaf.pk, quantity=4,
            material_consumption='0.35', consumption_unit=GoodsKind.Unit.M, drawing_number='Д-01',
        )
        self.assertEqual(part.assembly_unit_id, leaf.pk)
        self.assertEqual(part.material_consumption, Decimal('0.35'))
        foreign = AssemblyUnit.objects.create(version=self.new_version(), name='Другой узел')
        invalid_changes = (
            {'name': ' '}, {'quantity': 0}, {'quantity': Decimal('1.5')},
            {'assembly_unit_id': foreign.pk}, {'metal_nomenclature_id': self.metal.pk},
            {'goods_nomenclature_id': self.goods.pk + 999}, {'material_consumption': '0.0001'},
            {'material_consumption': '0'}, {'consumption_unit': 'litre'}, {'consumption_unit': ''},
        )
        for changes in invalid_changes:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                self.write(parts.update_part, part_id=part.pk, **changes)
        operation = self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk)
        self.write(parts.delete_part, part_id=part.pk)
        self.assertFalse(Part.objects.filter(pk=part.pk).exists())
        self.assertFalse(ProductionOperation.objects.filter(pk=operation.pk).exists())

    def test_component_uses_stock_unit_and_model_precision(self):
        _, inner, _ = self.add_tree()
        component = self.write(parts.add_component, goods_nomenclature_id=self.goods.pk, quantity='2')
        self.assertEqual(component.unit, GoodsKind.Unit.PCS)
        for invalid in ('1.5', '0', '-1'):
            with self.subTest(quantity=invalid), self.assertRaises(ValidationError):
                self.write(parts.update_component, component_id=component.pk, quantity=invalid)
        for goods in (self.metres, self.kilos):
            component = self.write(
                parts.update_component, component_id=component.pk, goods_nomenclature_id=goods.pk, quantity='1.125',
            )
            self.assertEqual(component.unit, goods.unit)
        with self.assertRaises(ValidationError):
            self.write(parts.update_component, component_id=component.pk, quantity='0.1111')
        with self.assertRaises(ValidationError):
            self.write(parts.add_component, goods_nomenclature_id=self.goods.pk + 999, quantity=1)
        foreign = AssemblyUnit.objects.create(version=self.new_version(), name='Другой узел')
        with self.assertRaises(ValidationError):
            self.write(parts.move_component, component_id=component.pk, assembly_unit_id=foreign.pk)
        moved = self.write(parts.move_component, component_id=component.pk, assembly_unit_id=inner.pk)
        self.assertEqual(moved.assembly_unit_id, inner.pk)
        self.write(parts.delete_component, component_id=component.pk)
        self.assertFalse(self.version.purchased_components.exists())

    def test_operations_validate_target_and_archived_areas(self):
        root, _, _ = self.add_tree()
        part = self.write(parts.add_part, name='Деталь')
        first = self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk)
        second = self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk, display_order=10)
        self.assertIsNone(first.display_order)
        self.assertEqual(first.work_description, '')
        part2 = Part.objects.create(version=self.new_version(), name='Чужая деталь')
        for target in ({}, {'part_id': part.pk, 'assembly_unit_id': root.pk}, {'part_id': part2.pk},
                       {'purchased_component_id': 1}):
            with self.subTest(target=target), self.assertRaises(EquipmentServiceError):
                self.write(operations.add_operation, area_id=self.area.pk, **target)
        changed = self.write(
            operations.update_operation, operation_id=second.pk, part_id=None, assembly_unit_id=root.pk,
            work_description='Сварить', display_order=20,
        )
        self.assertEqual(changed.assembly_unit_id, root.pk)
        self.area.is_active = False
        self.area.save(update_fields=['is_active'])
        with self.assertRaises(EquipmentServiceError):
            self.write(operations.add_operation, area_id=self.area.pk, assembly_unit_id=root.pk)
        with self.assertRaises(EquipmentServiceError):
            self.write(operations.update_operation, operation_id=first.pk, part_id=None, assembly_unit_id=root.pk)
        changed = self.write(operations.update_operation, operation_id=first.pk, work_description='Уточнение')
        self.assertEqual(changed.work_description, 'Уточнение')
        self.write(operations.delete_operation, operation_id=first.pk)
        self.assertEqual(list(ProductionOperation.objects.all().values_list('pk', flat=True)), [second.pk])

    def test_material_calculation_groups_units_and_catalogues_and_marks_missing_data(self):
        _, _, leaf = self.add_tree()
        main = self.write(
            parts.add_part, name='Профиль', quantity=4, assembly_unit_id=leaf.pk,
            metal_nomenclature_id=self.metal.pk, material_consumption='0.350', consumption_unit='m',
        )
        for fields in (
            {'metal_nomenclature_id': self.metal.pk, 'material_consumption': '0.600', 'consumption_unit': 'm'},
            {'metal_nomenclature_id': self.metal.pk, 'material_consumption': '1.250', 'consumption_unit': 'kg'},
            {'goods_nomenclature_id': self.goods.pk, 'material_consumption': '0.001', 'consumption_unit': 'm'},
        ):
            self.write(parts.add_part, name='Деталь', **fields)
        self.assertEqual(calculations.effective_quantity(
            actor=self.actor, model=Part, version_id=self.version.pk, position_id=main.pk,
        ), 24)
        self.assertTrue(calculations.material_requirements(actor=self.actor, version_id=self.version.pk).is_complete)
        absent_material = self.write(parts.add_part, name='Без материала', material_consumption='1', consumption_unit='kg')
        absent_rate = self.write(parts.add_part, name='Без нормы', goods_nomenclature_id=self.goods.pk)
        absent_both = self.write(parts.add_part, name='Без данных')
        report = calculations.material_requirements(actor=self.actor, version_id=self.version.pk)
        grouped = {(row.nomenclature_type, row.nomenclature_id, row.unit): row.quantity for row in report.requirements}
        self.assertEqual(grouped, {
            ('metal', self.metal.pk, 'm'): Decimal('9'),
            ('metal', self.metal.pk, 'kg'): Decimal('1.25'),
            ('goods', self.goods.pk, 'm'): Decimal('0.001'),
        })
        self.assertFalse(report.is_complete)
        self.assertEqual(report.parts_without_material, (absent_material, absent_both))
        self.assertEqual(report.parts_without_consumption, (absent_rate, absent_both))
        self.assertEqual(report.parts_with_missing_data, (absent_material, absent_rate, absent_both))

    def test_component_calculation_aggregates_by_stored_unit(self):
        root, _, leaf = self.add_tree()
        component = self.write(
            parts.add_component, goods_nomenclature_id=self.metres.pk, quantity='0.375', assembly_unit_id=leaf.pk,
        )
        self.write(parts.add_component, goods_nomenclature_id=self.metres.pk, quantity='0.750')
        self.write(parts.add_component, goods_nomenclature_id=self.goods.pk, quantity=3, assembly_unit_id=root.pk)
        # Складская единица справочника могла измениться после включения в состав.
        GoodsKind.objects.filter(pk=self.metres.kind_id).update(unit='kg')
        self.write(parts.add_component, goods_nomenclature_id=self.metres.pk, quantity='0.750')
        result = calculations.component_requirements(actor=self.actor, version_id=self.version.pk)
        self.assertEqual(calculations.effective_quantity(
            actor=self.actor, model=PurchasedComponent, version_id=self.version.pk, position_id=component.pk,
        ), Decimal('2.25'))
        self.assertEqual({(row.nomenclature_id, row.unit): row.quantity for row in result}, {
            (self.goods.pk, 'pcs'): Decimal('6'),
            (self.metres.pk, 'm'): Decimal('3.00'),
            (self.metres.pk, 'kg'): Decimal('0.750'),
        })

    def test_production_summary_distinguishes_items_operations_and_executions(self):
        root, inner, leaf = self.add_tree()
        part = self.write(parts.add_part, name='Деталь', quantity=4, drawing_number='Д-01', assembly_unit_id=leaf.pk)
        self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk, work_description='Вторая')
        self.write(
            operations.add_operation, area_id=self.area.pk, part_id=part.pk, work_description='Первая', display_order=5,
        )
        self.write(operations.add_operation, area_id=self.area.pk, assembly_unit_id=leaf.pk, work_description='Узел')
        self.write(operations.add_operation, area_id=self.other_area.pk, part_id=part.pk)
        first, second = calculations.production_area_summary(actor=self.actor, version_id=self.version.pk)
        self.assertEqual((first.area_id, first.area_name), (self.area.pk, self.area.name))
        self.assertEqual(first.unique_position_count, 2)
        self.assertEqual(first.total_items, 30)
        self.assertEqual(first.operation_count, 3)
        self.assertEqual(first.total_operation_executions, 54)
        entry, = first.parts
        self.assertEqual((entry.position_id, entry.quantity, entry.drawing_number), (part.pk, 24, 'Д-01'))
        self.assertEqual(entry.parent_path, (root, inner, leaf))
        self.assertEqual(entry.parent, leaf)
        self.assertEqual([op.description for op in entry.operations], ['Первая', 'Вторая'])
        unit, = first.assemblies
        self.assertEqual(unit.drawing_number, 'У-01')
        self.assertEqual(unit.parent_path, (root, inner))
        self.assertEqual(second.total_operation_executions, 24)

    def test_damaged_tree_is_detected(self):
        root, _, leaf = self.add_tree()
        AssemblyUnit.objects.filter(pk=root.pk).update(parent=leaf)
        for report in (calculations.material_requirements, calculations.component_requirements,
                       calculations.production_area_summary):
            with self.subTest(report=report.__name__), self.assertRaises(InvalidStructure):
                report(actor=self.actor, version_id=self.version.pk)
        with self.assertRaises(InvalidStructure):
            calculations.effective_quantity(actor=self.actor, model=AssemblyUnit, version_id=self.version.pk, position_id=root.pk)
        with self.assertRaises(InvalidStructure):
            assembly.inspect_branch(actor=self.actor, version_id=self.version.pk, assembly_id=root.pk)

    def test_deep_tree_calculation_copy_and_deletion_are_iterative(self):
        node_count = 1050
        ids = range(10000, 10000 + node_count)
        AssemblyUnit.objects.bulk_create([
            AssemblyUnit(
                pk=pk, version=self.version, parent_id=pk - 1 if pk > ids.start else None,
                name='Узел', quantity=2,
            )
            for pk in ids
        ])
        part = Part.objects.create(
            version=self.version, assembly_unit_id=ids[-1], name='Профиль', quantity=3,
            metal_nomenclature=self.metal, material_consumption=Decimal('0.125'), consumption_unit='m',
        )
        count = 3 * 2**node_count
        report = calculations.material_requirements(actor=self.actor, version_id=self.version.pk)
        self.assertEqual(report.requirements[0].quantity, Decimal(count // 8))
        self.assertEqual(calculations.effective_quantity(
            actor=self.actor, model=Part, version_id=self.version.pk, position_id=part.pk,
        ), count)
        clone = copying.copy_equipment(source_version_id=self.version.pk, actor=self.actor, name='Глубокая копия')
        self.assertEqual(clone.assembly_units.count(), node_count)
        self.assertEqual(calculations.material_requirements(actor=self.actor, version_id=clone.pk), report)
        scope = self.write(assembly.delete_assembly, assembly_id=ids.start)
        self.assertEqual(len(scope.assembly_unit_ids), node_count)
        self.assertFalse(self.version.assembly_units.exists())
        self.assertFalse(self.version.parts.exists())
        self.assertEqual(clone.assembly_units.count(), node_count)

    def test_equipment_copy_preserves_composition_and_resets_approval_data(self):
        root, _, leaf = self.add_tree()
        part = self.write(
            parts.add_part, name='Профиль', assembly_unit_id=leaf.pk, quantity=4, description='Описание детали',
            notes='Примечание детали', display_order=40,
            metal_nomenclature_id=self.metal.pk, material_consumption='0.125', consumption_unit='m',
        )
        Part.objects.filter(pk=part.pk).update(material_snapshot={'name': 'Снимок материала'})
        component = self.write(
            parts.add_component, assembly_unit_id=root.pk, goods_nomenclature_id=self.goods.pk, quantity=2,
            notes='Примечание комплектующего', display_order=50,
        )
        PurchasedComponent.objects.filter(pk=component.pk).update(nomenclature_snapshot={'name': 'Снимок товара'})
        self.write(
            operations.add_operation, area_id=self.area.pk, part_id=part.pk, work_description='Сварить',
            display_order=30,
        )
        self.write(operations.add_operation, area_id=self.area.pk, assembly_unit_id=leaf.pk)
        ProductionOperation.objects.update(area_name_snapshot='Снимок участка')
        ProductionArea.objects.filter(pk=self.area.pk).update(is_active=False)
        AssemblyUnit.objects.filter(pk=root.pk).update(description='Описание узла', notes='Примечание узла')
        EquipmentVersion.objects.filter(pk=self.version.pk).update(
            number='2.7', description='Описание версии', notes='Примечание версии',
            status='archived', approved_by=self.actor, archived_by=self.actor, equipment_name_snapshot='Снимок модели',
        )
        EquipmentChangeLog.objects.create(
            equipment=self.version.equipment, version=self.version, actor=self.actor,
            action='archive', object_type='version', object_id=self.version.pk, object_name='2.7',
        )
        clone = copying.copy_equipment(source_version_id=self.version.pk, actor=self.actor, name='Копия станка')
        self.assertEqual((clone.number, clone.status, clone.revision), ('1.0', 'draft', 1))
        self.assertEqual(clone.created_by, self.actor)
        self.assertEqual(clone.equipment.responsible_designer, self.actor)
        self.assertEqual(clone.equipment.category, self.category)
        self.assertEqual((clone.description, clone.notes), ('Описание версии', 'Примечание версии'))
        self.assertIsNone(clone.approved_by_id)
        self.assertIsNone(clone.archived_by_id)
        self.assertEqual(clone.equipment_name_snapshot, '')
        self.assertCountEqual(clone.equipment.change_log.values_list('action', flat=True),
                              ['create_equipment', 'copy_equipment'])
        self.assertEqual(clone.change_log.get(action='copy_equipment').new_values['source_version_id'], self.version.pk)
        self.assertEqual(clone.assembly_units.count(), 3)
        self.assertFalse(clone.assembly_units.filter(pk__in=self.version.assembly_units.values('pk')).exists())
        target_part = clone.parts.get()
        target_component = clone.purchased_components.get()
        target_root = clone.assembly_units.get(parent=None)
        self.assertEqual(target_root.display_order, 30)
        self.assertEqual((target_root.description, target_root.notes), ('Описание узла', 'Примечание узла'))
        self.assertNotEqual(target_part.pk, part.pk)
        self.assertNotEqual(target_component.pk, component.pk)
        self.assertEqual(target_part.assembly_unit.parent.parent, target_root)
        self.assertEqual(target_component.assembly_unit, target_root)
        self.assertEqual((target_part.description, target_part.notes), (part.description, part.notes))
        self.assertEqual(target_part.display_order, part.display_order)
        self.assertEqual(target_component.notes, component.notes)
        self.assertEqual(target_component.display_order, component.display_order)
        self.assertEqual(target_part.material_snapshot, {})
        self.assertEqual(target_component.nomenclature_snapshot, {})
        original_op = part.operations.get()
        target_op = target_part.operations.get()
        self.assertNotEqual(target_op.pk, original_op.pk)
        self.assertEqual(target_op.area, self.area)
        self.assertEqual(target_op.work_description, original_op.work_description)
        self.assertEqual(target_op.display_order, original_op.display_order)
        self.assertEqual(target_op.area_name_snapshot, '')
        self.assertEqual(target_part.assembly_unit.operations.get().area_id, self.area.pk)
        original_material, = calculations.material_requirements(actor=self.actor, version_id=self.version.pk).requirements
        copied_material, = calculations.material_requirements(actor=self.actor, version_id=clone.pk).requirements
        self.assertEqual((original_material.nomenclature_id, original_material.unit, original_material.quantity),
                         (copied_material.nomenclature_id, copied_material.unit, copied_material.quantity))
        original_component, = calculations.component_requirements(actor=self.actor, version_id=self.version.pk)
        copied_component, = calculations.component_requirements(actor=self.actor, version_id=clone.pk)
        self.assertEqual((original_component.nomenclature_id, original_component.unit, original_component.quantity),
                         (copied_component.nomenclature_id, copied_component.unit, copied_component.quantity))
        parts.update_part(
            version_id=clone.pk, part_id=target_part.pk, quantity=5, actor=self.actor, expected_revision=1,
        )
        part.refresh_from_db()
        self.assertEqual(part.quantity, 4)

    def test_copy_composition_into_existing_empty_draft(self):
        self.add_tree()
        target = self.new_version()
        result = copying._copy_composition(
            source_version_id=self.version.pk, target_version_id=target.pk, actor=self.actor, expected_revision=1,
        )
        self.assertEqual(result.revision, 2)
        self.assertEqual(target.assembly_units.count(), 3)
        with self.assertRaisesMessage(EquipmentServiceError, 'требуется пустая версия'):
            copying._copy_composition(
                source_version_id=self.version.pk, target_version_id=target.pk, actor=self.actor, expected_revision=2,
            )
        target.refresh_from_db()
        self.assertEqual(target.revision, 2)

    def test_copy_rolls_back_target_and_all_written_rows(self):
        self.add_tree()
        part = self.write(parts.add_part, name='Деталь')
        self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk)
        target = self.new_version()
        with patch('django.db.models.query.QuerySet.bulk_create', side_effect=RuntimeError('Ошибка копирования')):
            with self.assertRaisesMessage(RuntimeError, 'Ошибка копирования'):
                copying.copy_equipment(source_version_id=self.version.pk, actor=self.actor, name='Частичная копия')
            with self.assertRaisesMessage(RuntimeError, 'Ошибка копирования'):
                copying._copy_composition(
                    source_version_id=self.version.pk, target_version_id=target.pk, actor=self.actor,
                    expected_revision=1,
                )
        self.assertFalse(Equipment.objects.filter(name='Частичная копия').exists())
        target.refresh_from_db()
        self.assertEqual(target.revision, 1)
        self.assertFalse(target.assembly_units.exists())
        self.assertFalse(target.parts.exists())
        self.assertEqual(self.version.assembly_units.count(), 3)
        self.assertEqual(self.version.parts.count(), 1)

    def test_every_composition_write_requires_draft_even_for_superuser(self):
        root, _, _ = self.add_tree()
        part = self.write(parts.add_part, name='Деталь')
        item = self.write(parts.add_component, goods_nomenclature_id=self.goods.pk, quantity=2)
        operation = self.write(operations.add_operation, area_id=self.area.pk, part_id=part.pk)
        admin = get_user_model().objects.create_superuser(username='admin', password='test')
        self.version.refresh_from_db()
        revision = self.version.revision
        actions = (
            (assembly.add_assembly, {'name': 'Другой узел'}),
            (assembly.update_assembly, {'assembly_id': root.pk, 'quantity': 10}),
            (assembly.move_assembly, {'assembly_id': root.pk, 'parent_id': None}),
            (assembly.delete_assembly, {'assembly_id': root.pk}),
            (parts.add_part, {'name': 'Другая деталь'}),
            (parts.update_part, {'part_id': part.pk, 'name': 'Другая деталь'}),
            (parts.move_part, {'part_id': part.pk, 'assembly_unit_id': root.pk}),
            (parts.delete_part, {'part_id': part.pk}),
            (parts.add_component, {'quantity': 5, 'goods_nomenclature_id': self.goods.pk}),
            (parts.update_component, {'component_id': item.pk, 'quantity': 3}),
            (parts.move_component, {'component_id': item.pk, 'assembly_unit_id': root.pk}),
            (parts.delete_component, {'component_id': item.pk}),
            (operations.add_operation, {'area_id': self.area.pk, 'part_id': part.pk}),
            (operations.update_operation, {'operation_id': operation.pk, 'work_description': 'Изменение'}),
            (operations.delete_operation, {'operation_id': operation.pk}),
        )
        for status in ('pending', 'approved', 'archived'):
            EquipmentVersion.objects.filter(pk=self.version.pk).update(status=status)
            for action, fields in actions:
                with self.subTest(status=status, action=action.__name__), self.assertRaises(DraftRequired):
                    action(version_id=self.version.pk, actor=admin, expected_revision=revision, **fields)
            other = self.new_version()
            with self.subTest(status=status, action='copy'), self.assertRaises(DraftRequired):
                copying._copy_composition(
                    source_version_id=other.pk, target_version_id=self.version.pk, actor=admin,
                    expected_revision=revision,
                )
            other.delete()
        self.version.refresh_from_db()
        self.assertEqual(self.version.revision, revision)

    def test_stale_revision_and_validation_failure_preserve_last_edit(self):
        initial = self.version.revision
        part = self.write(parts.add_part, name='Первая деталь')
        with self.assertRaisesMessage(RevisionConflict, 'Состав уже изменён') as conflict:
            parts.update_part(
                version_id=self.version.pk, part_id=part.pk, name='Устаревшее изменение',
                actor=self.actor, expected_revision=initial,
            )
        self.assertEqual(conflict.exception.actual, initial + 1)
        with self.assertRaises(ValidationError):
            self.write(parts.update_part, part_id=part.pk, quantity=-10)
        self.version.refresh_from_db()
        part.refresh_from_db()
        self.assertEqual(self.version.revision, initial + 1)
        self.assertEqual(part.name, 'Первая деталь')
        self.assertEqual(part.quantity, 1)


class ConcurrentVersionEditTests(TransactionTestCase):
    def test_overlapping_writers_commit_exactly_one_edit_for_the_same_revision(self):
        if connection.vendor == 'sqlite' and connection.creation.is_in_memory_db(connection.settings_dict['NAME']):
            self.skipTest('Для проверки ожидания блокировки SQLite нужна файловая тестовая база.')
        actor = get_user_model().objects.create_user(username='concurrent')
        hire(actor, create_position(DESIGNER))
        category = EquipmentCategory.objects.create(name='Проверка конкуренции')
        version = create_equipment(name='Проверка конкуренции', category_id=category.pk, actor=actor)
        first_has_written = Event()
        second_is_updating = Event()

        def first_writer():
            close_old_connections()
            try:
                with transaction.atomic():
                    parts.add_part(version_id=version.pk, expected_revision=1, actor=actor, name='Первая запись')
                    first_has_written.set()
                    if not second_is_updating.wait(timeout=10):
                        raise AssertionError('Второй редактор не начал запись.')
            finally:
                connections.close_all()

        def notify_update(execute, sql, params, many, context):
            if (
                (sql.startswith('UPDATE') and 'equipment_equipmentversion' in sql)
                or ('FOR UPDATE' in sql and 'equipment_equipmentversion' in sql)
            ):
                second_is_updating.set()
            return execute(sql, params, many, context)

        def second_writer():
            close_old_connections()
            try:
                if not first_has_written.wait(timeout=10):
                    raise AssertionError('Первый редактор не получил блокировку.')
                with connection.execute_wrapper(notify_update):
                    parts.add_part(version_id=version.pk, expected_revision=1, actor=actor, name='Вторая запись')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(first_writer)
            second = executor.submit(second_writer)
            first.result(timeout=15)
            with self.assertRaises(RevisionConflict):
                second.result(timeout=15)
        version.refresh_from_db()
        self.assertEqual(version.revision, 2)
        self.assertEqual(list(version.parts.values_list('name', flat=True)), ['Первая запись'])

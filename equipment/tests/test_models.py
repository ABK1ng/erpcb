from datetime import date
from decimal import Decimal

from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse

from custom_user.models import Employment, Position
from warehouse.models import GoodsKind, GoodsNomenclature, MaterialMark, MaterialType, MetalKind, MetalNomenclature

from equipment.models import (
    AssemblyUnit,
    Equipment,
    EquipmentCategory,
    EquipmentChangeLog,
    EquipmentVersion,
    Part,
    ProductionArea,
    ProductionOperation,
    PurchasedComponent,
)
from equipment.permissions import DESIGNER, EQUIPMENT_PERMISSIONS, PRODUCTION_HEAD, VIEW_HISTORY, VIEW_TEMPLATES

from .access_fixtures import create_position


class EquipmentModelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = get_user_model().objects.create_user(username='designer')
        cls.category = EquipmentCategory.objects.create(name='Станки')
        cls.equipment = Equipment.objects.create(
            name='Модель А', category=cls.category, created_by=cls.author,
        )
        cls.version = EquipmentVersion.objects.create(equipment=cls.equipment, created_by=cls.author)
        cls.area = ProductionArea.objects.get(code='welding')
        cls.pcs_kind = GoodsKind.objects.create(name='Крепёж для шаблона', unit=GoodsKind.Unit.PCS)
        cls.goods = GoodsNomenclature.objects.create(kind=cls.pcs_kind, name='Болт')
        material_type = MaterialType.objects.create(name='Тестовый сплав')
        mark = MaterialMark.objects.create(name='Тестовая марка', material_type=material_type, density_g_cm3='7.850')
        metal_kind = MetalKind.objects.create(name='Тестовый профиль', geometry_fields=['width_mm'])
        cls.metal = MetalNomenclature.objects.create(
            kind=metal_kind, type=material_type, mark=mark, width_mm=10,
            arrival_unit=MetalNomenclature.ArrivalUnit.KG,
        )

    def create_version(self, **values):
        fields = {'equipment': self.equipment, 'created_by': self.author, 'number': '1.1'}
        return EquipmentVersion.objects.create(**(fields | values))

    def assert_invalid(self, instance, field):
        with self.assertRaises(ValidationError) as exc:
            instance.full_clean()
        self.assertIn(field, exc.exception.message_dict)

    def assert_database_rejects(self, model, **values):
        with self.assertRaises(IntegrityError), transaction.atomic():
            model.objects.create(**values)

    def test_initial_version(self):
        self.equipment.full_clean()
        self.version.full_clean()
        self.assertIsNone(self.equipment.responsible_designer)
        self.assertEqual(self.equipment.versions.get(), self.version)
        self.assertEqual(self.version.number, '1.0')
        self.assertEqual(self.version.status, EquipmentVersion.Status.DRAFT)
        self.assertEqual(self.version.revision, 1)
        self.assertIsNone(self.equipment.approved_version)

    def test_version_number_is_unique_per_equipment(self):
        self.assert_database_rejects(
            EquipmentVersion, equipment=self.equipment, created_by=self.author, number='1.0',
        )
        another = Equipment.objects.create(name='Модель Б', category=self.category, created_by=self.author)
        self.assertEqual(self.create_version(equipment=another, number='1.0').number, '1.0')
        self.create_version(number='1.10').full_clean()
        self.assert_invalid(
            EquipmentVersion(equipment=another, created_by=self.author, number='01.0'), 'number',
        )

    def test_only_one_approved_version(self):
        self.version.status = EquipmentVersion.Status.APPROVED
        self.version.save(update_fields=['status'])
        self.assertEqual(self.equipment.approved_version, self.version)
        self.assert_database_rejects(
            EquipmentVersion, equipment=self.equipment, created_by=self.author,
            number='2.0', status=EquipmentVersion.Status.APPROVED,
        )
        self.create_version().full_clean()
        self.version.status = EquipmentVersion.Status.ARCHIVED
        self.version.save(update_fields=['status'])
        current = self.create_version(number='2.0', status=EquipmentVersion.Status.APPROVED)
        self.assertEqual(self.equipment.approved_version, current)

    def test_status_and_revision_constraints(self):
        for fields in ({'status': 'unknown'}, {'revision': 0}):
            with self.subTest(fields=fields):
                self.assert_database_rejects(
                    EquipmentVersion, equipment=self.equipment, created_by=self.author, number='1.1', **fields,
                )

    def test_assembly_tree_and_version_isolation(self):
        root = AssemblyUnit(version=self.version, name='Рама', quantity=2)
        root.full_clean()
        root.save()
        parent = root
        for depth in range(1, 6):
            unit = AssemblyUnit(version=self.version, parent=parent, name=f'Узел {depth}')
            unit.full_clean()
            unit.save()
            self.assertEqual(parent.children.get(), unit)
            parent = unit
        new_version = self.create_version()
        AssemblyUnit.objects.create(version=new_version, name='Другая рама')
        self.assertEqual(self.version.assembly_units.count(), 6)
        self.assertEqual(new_version.assembly_units.count(), 1)

    def test_cycle_and_self_parent_are_rejected(self):
        root = AssemblyUnit.objects.create(version=self.version, name='Рама')
        child = AssemblyUnit.objects.create(version=self.version, parent=root, name='Опора')
        leaf = AssemblyUnit.objects.create(version=self.version, parent=child, name='Площадка')
        root.parent = leaf
        self.assert_invalid(root, 'parent')
        root.parent = root
        self.assert_invalid(root, 'parent')
        with self.assertRaises(IntegrityError), transaction.atomic():
            AssemblyUnit.objects.filter(pk=root.pk).update(parent=root)

    def test_cross_version_assembly_links_are_rejected(self):
        parent = AssemblyUnit.objects.create(version=self.version, name='Рама')
        other_version = self.create_version()
        self.assert_invalid(AssemblyUnit(version=other_version, name='Узел', parent=parent), 'parent')
        self.assert_invalid(Part(version=other_version, name='Деталь', assembly_unit=parent), 'assembly_unit')
        self.assert_invalid(
            PurchasedComponent(
                version=other_version, goods_nomenclature=self.goods, quantity=1,
                unit=GoodsKind.Unit.PCS, assembly_unit=parent,
            ),
            'assembly_unit',
        )
        parent.version = other_version
        self.assert_invalid(parent, 'version')

    def test_part_without_material_or_consumption(self):
        part = Part(version=self.version, name='Пластина')
        part.full_clean()
        part.save()
        part.refresh_from_db()
        self.assertIsNone(part.assembly_unit)
        self.assertIsNone(part.metal_nomenclature)
        self.assertIsNone(part.goods_nomenclature)
        self.assertIsNone(part.material_consumption)
        self.assertEqual(part.consumption_unit, '')

    def test_part_with_material_but_without_consumption(self):
        part = Part(version=self.version, name='Опора', goods_nomenclature=self.goods)
        part.full_clean()
        part.save()
        self.assertIsNone(Part.objects.get(pk=part.pk).material_consumption)

    def test_metal_consumption_uses_unit_independently_of_arrival_unit(self):
        part = Part(
            version=self.version, name='Профиль', metal_nomenclature=self.metal,
            material_consumption=Decimal('0.125'), consumption_unit=GoodsKind.Unit.M,
        )
        part.full_clean()
        part.save()
        part.refresh_from_db()
        self.assertEqual(part.metal_nomenclature.arrival_unit, 'kg')
        self.assertEqual(part.material_consumption, Decimal('0.125'))
        self.assertEqual(part.consumption_unit, GoodsKind.Unit.M)

    def test_two_materials_are_rejected(self):
        self.assert_database_rejects(
            Part, version=self.version, name='Деталь', metal_nomenclature=self.metal, goods_nomenclature=self.goods,
        )

    def test_quantity_must_be_positive_and_counts_must_be_integral(self):
        for model in (AssemblyUnit, Part):
            for quantity in (0, -1):
                with self.subTest(model=model, quantity=quantity):
                    self.assert_database_rejects(model, version=self.version, name='Позиция', quantity=quantity)
            with self.subTest(model=model, quantity=Decimal('1.5')):
                position = model(version=self.version, name='Позиция', quantity=Decimal('1.5'))
                self.assert_invalid(position, 'quantity')
                with self.assertRaises(ValidationError), transaction.atomic():
                    position.save()
        for quantity in (0, -1):
            with self.subTest(purchased_quantity=quantity):
                self.assert_database_rejects(
                    PurchasedComponent, version=self.version, goods_nomenclature=self.goods,
                    quantity=quantity, unit=GoodsKind.Unit.PCS,
                )

    def test_invalid_consumption_is_rejected(self):
        invalid = (
            (Decimal('0'), GoodsKind.Unit.KG), (Decimal('-0.100'), GoodsKind.Unit.KG),
            (None, GoodsKind.Unit.M), (Decimal('0.100'), ''), (Decimal('1'), GoodsKind.Unit.PCS),
        )
        for value, unit in invalid:
            with self.subTest(value=value, unit=unit):
                self.assert_database_rejects(
                    Part, version=self.version, name='Деталь', metal_nomenclature=self.metal,
                    material_consumption=value, consumption_unit=unit,
                )

    def test_purchased_quantities_in_all_warehouse_units(self):
        assembly = AssemblyUnit.objects.create(version=self.version, name='Рама')
        for unit, quantity in ((GoodsKind.Unit.PCS, '2'), (GoodsKind.Unit.M, '0.125'), (GoodsKind.Unit.KG, '1.005')):
            with self.subTest(unit=unit):
                kind = GoodsKind.objects.create(name=f'Тестовая единица {unit}', unit=unit)
                goods = GoodsNomenclature.objects.create(kind=kind, name='Комплектующее')
                component = PurchasedComponent(
                    version=self.version, assembly_unit=assembly, goods_nomenclature=goods,
                    quantity=Decimal(quantity), unit=unit,
                )
                component.full_clean()
                component.save()
                component.refresh_from_db()
                self.assertEqual(component.quantity, Decimal(quantity))
                self.assertEqual(component.unit, unit)
        self.assertEqual(assembly.purchased_components.count(), 3)

    def test_purchased_fractional_pieces_and_wrong_unit_are_rejected(self):
        self.assert_database_rejects(
            PurchasedComponent, version=self.version, goods_nomenclature=self.goods, quantity=Decimal('1.5'),
            unit=GoodsKind.Unit.PCS,
        )
        self.assert_invalid(
            PurchasedComponent(
                version=self.version, goods_nomenclature=self.goods, quantity=1, unit=GoodsKind.Unit.M,
            ),
            'unit',
        )

    def test_operations_on_parts_and_assemblies(self):
        part = Part.objects.create(version=self.version, name='Деталь')
        assembly = AssemblyUnit.objects.create(version=self.version, name='Рама')
        targets = ({'part': part}, {'part': part, 'display_order': 10}, {'assembly_unit': assembly})
        for values in targets:
            operation = ProductionOperation(area=self.area, **values)
            operation.full_clean()
            operation.save()
        self.assertEqual(part.operations.count(), 2)
        self.assertEqual(assembly.operations.get().area, self.area)

    def test_operation_requires_exactly_one_target(self):
        part = Part.objects.create(version=self.version, name='Деталь')
        assembly = AssemblyUnit.objects.create(version=self.version, name='Рама')
        for targets in ({}, {'part': part, 'assembly_unit': assembly}):
            with self.subTest(targets=targets):
                self.assert_database_rejects(ProductionOperation, area=self.area, **targets)

    def test_used_references_cannot_be_deleted(self):
        Part.objects.create(version=self.version, name='Деталь', metal_nomenclature=self.metal)
        PurchasedComponent.objects.create(
            version=self.version, goods_nomenclature=self.goods, quantity=1, unit=GoodsKind.Unit.PCS,
        )
        assembly = AssemblyUnit.objects.create(version=self.version, name='Рама')
        ProductionOperation.objects.create(assembly_unit=assembly, area=self.area)
        for reference in (self.category, self.goods, self.metal, self.area):
            with self.subTest(reference=reference), self.assertRaises(ProtectedError):
                reference.delete()

    def test_production_areas_are_seeded_and_code_is_stable(self):
        self.assertEqual(list(ProductionArea.objects.values_list('code', flat=True)), [
            'preparation', 'laser_cutting', 'bending', 'tube_cutting', 'turning', 'milling',
            'fitting', 'welding', 'assembly', 'electrical', 'outsourcing',
        ])
        self.area.code = 'renamed'
        self.assert_invalid(self.area, 'code')

    def test_log_survives_part_and_draft_deletion_and_staff_changes(self):
        actor = get_user_model().objects.create_user(username='reviewer')
        position = Position.objects.create(name='Конструктор шаблонов')
        employment = Employment.objects.create(user=actor, hire_date=date(2025, 1, 1))
        employment.positions.add(position)
        assembly = AssemblyUnit.objects.create(version=self.version, name='Рама')
        part = Part.objects.create(version=self.version, assembly_unit=assembly, name='Деталь')
        log = EquipmentChangeLog(
            equipment=self.equipment, version=self.version, actor=actor,
            actor_full_name='Иванов Иван Иванович', actor_position=position.name,
            action='create', object_type='part', object_id=part.pk, object_name=part.name,
            new_values={'quantity': 1},
        )
        log.full_clean()
        log.save()
        part_id = part.pk
        part.delete()
        log.refresh_from_db()
        self.assertEqual(log.object_id, part_id)
        self.assertEqual(log.version, self.version)
        self.version.delete()
        self.assertFalse(AssemblyUnit.objects.filter(pk=assembly.pk).exists())
        position.name = 'Новая должность'
        position.save()
        employment.termination_date = date(2025, 2, 1)
        employment.save()
        log.refresh_from_db()
        self.assertIsNone(log.version)
        self.assertEqual(log.actor, actor)
        self.assertEqual(log.actor_position, 'Конструктор шаблонов')
        actor.delete()
        log.refresh_from_db()
        self.assertIsNone(log.actor)
        self.assertEqual(log.actor_full_name, 'Иванов Иван Иванович')
        self.assertEqual(log.new_values, {'quantity': 1})
        with self.assertRaises(ProtectedError):
            self.equipment.delete()

    def test_history_rejects_version_of_other_equipment(self):
        other = Equipment.objects.create(name='Другая модель', category=self.category, created_by=self.author)
        self.assert_invalid(
            EquipmentChangeLog(
                equipment=other, version=self.version, actor_full_name='Конструктор',
                action='create', object_type='part', object_id=1, object_name='Деталь',
            ),
            'version',
        )

    def test_snapshots_preserve_names_after_reference_renames(self):
        self.version.equipment_name_snapshot = self.equipment.name
        self.version.category_name_snapshot = self.category.name
        self.version.status = EquipmentVersion.Status.APPROVED
        self.version.save()
        part = Part.objects.create(
            version=self.version, name='Деталь', metal_nomenclature=self.metal,
            material_snapshot={'name': self.metal.name_display},
        )
        component = PurchasedComponent.objects.create(
            version=self.version, goods_nomenclature=self.goods, quantity=1, unit=GoodsKind.Unit.PCS,
            nomenclature_snapshot={'name': self.goods.name_display, 'unit': self.goods.unit},
        )
        operation = ProductionOperation.objects.create(part=part, area=self.area, area_name_snapshot=self.area.name)
        Equipment.objects.filter(pk=self.equipment.pk).update(name='Новое оборудование')
        EquipmentCategory.objects.filter(pk=self.category.pk).update(name='Новая категория')
        MaterialMark.objects.filter(pk=self.metal.mark_id).update(name='Новая марка')
        GoodsNomenclature.objects.filter(pk=self.goods.pk).update(name='Новый товар')
        ProductionArea.objects.filter(pk=self.area.pk).update(name='Новый участок')
        self.version.refresh_from_db()
        part.refresh_from_db()
        component.refresh_from_db()
        operation.refresh_from_db()
        self.assertEqual(str(self.version), 'Модель А · 1.0')
        self.assertEqual(self.version.category_name_snapshot, 'Станки')
        self.assertIn('Тестовая марка', part.material_snapshot['name'])
        self.assertEqual(str(component), 'Болт')
        self.assertEqual(str(operation), 'Сварочный участок')


class EquipmentAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser(username='root', password='test-password')
        cls.staff = users.create_user(username='staff', is_staff=True)
        cls.employment = Employment.objects.create(user=cls.staff, hire_date=date(2025, 1, 1))
        cls.head = create_position(PRODUCTION_HEAD)
        cls.designer = create_position(DESIGNER, parent=cls.head)
        cls.category = EquipmentCategory.objects.create(name='Станки')
        cls.equipment = Equipment.objects.create(name='Модель А', category=cls.category, created_by=cls.admin)
        cls.approved = EquipmentVersion.objects.create(
            equipment=cls.equipment, created_by=cls.admin, status=EquipmentVersion.Status.APPROVED,
        )
        cls.archived = EquipmentVersion.objects.create(
            equipment=cls.equipment, created_by=cls.admin, status=EquipmentVersion.Status.ARCHIVED, number='0.9',
        )
        cls.part = Part.objects.create(version=cls.approved, name='Деталь')

    def test_admin_cannot_mutate_templates_or_bulk_delete_versions(self):
        self.client.force_login(self.admin)
        for version in (self.approved, self.archived):
            with self.subTest(status=version.status):
                change = reverse('admin:equipment_equipmentversion_change', args=[version.pk])
                delete = reverse('admin:equipment_equipmentversion_delete', args=[version.pk])
                self.assertEqual(self.client.get(change).status_code, 200)
                self.assertEqual(self.client.post(change, {'status': 'draft', '_save': 1}).status_code, 403)
                self.assertEqual(self.client.post(delete, {'post': 'yes'}).status_code, 403)
                version.refresh_from_db()
                self.assertNotEqual(version.status, EquipmentVersion.Status.DRAFT)
        self.assertEqual(self.client.get(reverse('admin:equipment_equipmentversion_add')).status_code, 403)
        self.assertEqual(self.client.post(
            reverse('admin:equipment_part_change', args=[self.part.pk]), {'name': 'Новая деталь', '_save': 1},
        ).status_code, 403)
        self.assertEqual(self.client.post(
            reverse('admin:equipment_part_delete', args=[self.part.pk]), {'post': 'yes'},
        ).status_code, 403)
        self.client.post(reverse('admin:equipment_equipmentversion_changelist'), {
            'action': 'delete_selected', ACTION_CHECKBOX_NAME: [self.approved.pk, self.archived.pk], 'post': 'yes',
        })
        self.assertEqual(self.equipment.versions.count(), 2)
        self.part.refresh_from_db()
        self.assertEqual(self.part.name, 'Деталь')

    def test_custom_permissions_exist_and_history_uses_separate_permission(self):
        permissions = Permission.objects.filter(content_type__app_label='equipment')
        self.assertCountEqual(permissions.values_list('codename', flat=True), dict(EQUIPMENT_PERMISSIONS))
        self.staff.user_permissions.add(permissions.get(codename=VIEW_TEMPLATES))
        self.client.force_login(self.staff)
        listing = reverse('admin:equipment_equipment_changelist')
        self.assertEqual(self.client.get(listing).status_code, 403)
        history_url = reverse('admin:equipment_equipmentchangelog_changelist')
        self.assertEqual(self.client.get(history_url).status_code, 403)
        self.employment.positions.add(self.designer)
        self.designer.group.permissions.remove(permissions.get(codename=VIEW_HISTORY))
        self.staff.user_permissions.add(permissions.get(codename=VIEW_HISTORY))
        self.assertEqual(self.client.get(listing).status_code, 200)
        self.assertEqual(self.client.get(history_url).status_code, 403)
        self.designer.group.permissions.add(permissions.get(codename=VIEW_HISTORY))
        self.assertEqual(self.client.get(history_url).status_code, 200)

    def test_reference_manager_can_add_and_edit_areas_but_cannot_change_code_or_delete(self):
        self.client.force_login(self.staff)
        add_url = reverse('admin:equipment_productionarea_add')
        values = {'name': 'Контроль', 'code': 'inspection', 'display_order': 120, 'is_active': 'on', '_save': 1}
        self.employment.positions.add(self.designer)
        self.assertEqual(self.client.post(add_url, values).status_code, 403)
        self.assertFalse(ProductionArea.objects.filter(code='inspection').exists())
        self.employment.positions.set([self.head])
        self.assertRedirects(
            self.client.post(add_url, values), reverse('admin:equipment_productionarea_changelist'),
        )
        area = ProductionArea.objects.get(code='inspection')
        change_url = reverse('admin:equipment_productionarea_change', args=[area.pk])
        self.assertEqual(self.client.post(change_url, values | {'name': 'ОТК', 'code': 'changed'}).status_code, 302)
        area.refresh_from_db()
        self.assertEqual((area.name, area.code), ('ОТК', 'inspection'))
        delete_url = reverse('admin:equipment_productionarea_delete', args=[area.pk])
        self.assertEqual(self.client.post(delete_url, {'post': 'yes'}).status_code, 403)
        self.employment.termination_date = date(2025, 2, 1)
        self.employment.save()
        self.assertEqual(self.client.post(change_url, values | {'name': 'После увольнения'}).status_code, 302)
        area.refresh_from_db()
        self.assertEqual(area.name, 'ОТК')

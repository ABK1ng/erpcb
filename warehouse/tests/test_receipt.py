from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse

from warehouse.models import (
    Warehouse, MetalKind, MaterialType, MaterialMark, StorageLocation,
    MetalNomenclature, MetalMovement, MetalPiece,
)
from warehouse.services.metal_calc import calc_weight_per_m
from warehouse.services.receipt import receive_piece

from . import WarehouseAccountMixin


class ReceivePieceTest(WarehouseAccountMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.warehouse, _ = Warehouse.objects.get_or_create(
            code='saw',
            defaults={'name': 'Пила', 'kind': 'metal', 'has_locations': False},
        )
        cls.type_ss, _ = MaterialType.objects.get_or_create(name='Нержавейка')
        cls.mark, _ = MaterialMark.objects.get_or_create(
            name='AISI 304',
            defaults={'material_type': cls.type_ss, 'density_g_cm3': Decimal('7.930')},
        )
        cls.kind_pipe, _ = MetalKind.objects.get_or_create(
            name='Труба',
            defaults={'min_keep_length_mm': 1000,
                      'geometry_fields': ['diameter_mm', 'thickness_mm']},
        )
        cls.kind_circle, _ = MetalKind.objects.get_or_create(
            name='Круг',
            defaults={'min_keep_length_mm': 100, 'geometry_fields': ['diameter_mm']},
        )
        cls.kind_sheet, _ = MetalKind.objects.get_or_create(
            name='Лист',
            defaults={'min_keep_side_mm': 500, 'geometry_fields': ['thickness_mm']},
        )

        # Тестовые номенклатуры — уникальные в рамках теста
        cls.nom_pipe = MetalNomenclature.objects.create(
            kind=cls.kind_pipe, type=cls.type_ss, mark=cls.mark,
            diameter_mm=Decimal('20'), thickness_mm=Decimal('2'),
            arrival_unit='m',
        )
        cls.nom_circle_kg = MetalNomenclature.objects.create(
            kind=cls.kind_circle, type=cls.type_ss, mark=cls.mark,
            diameter_mm=Decimal('21'),  # уникальный диаметр, чтобы не пересечься с seed
            arrival_unit='kg',
        )
        cls.nom_circle_kg.weight_per_m_kg = calc_weight_per_m(cls.nom_circle_kg)
        cls.nom_circle_kg.save()

        cls.nom_sheet = MetalNomenclature.objects.create(
            kind=cls.kind_sheet, type=cls.type_ss, mark=cls.mark,
            thickness_mm=Decimal('2'), arrival_unit='m',
        )

    def test_receive_pipe(self):
        piece = receive_piece(
            nomenclature=self.nom_pipe, warehouse=self.warehouse,
            dims={'length_mm': 6000}, user=self.employee,
        )
        self.assertEqual(piece.length_mm, 6000)
        self.assertEqual(piece.warehouse, self.warehouse)
        self.assertEqual(piece.created_by, self.employee)

        m = MetalMovement.objects.get(nomenclature=self.nom_pipe, type='receipt')
        self.assertEqual(m.length_mm, 6000)
        self.assertEqual(m.user_ref, self.employee)
        with self.assertRaises(ProtectedError):
            self.employee.delete()

    def test_receive_sheet(self):
        piece = receive_piece(
            nomenclature=self.nom_sheet, warehouse=self.warehouse,
            dims={'width_mm': 3000, 'height_mm': 1500}, user=self.employee,
        )
        self.assertEqual(piece.width_mm, 3000)
        self.assertEqual(piece.height_mm, 1500)
        self.assertIsNone(piece.length_mm)

    def test_receive_kg_piece(self):
        # Круг Ø21 AISI 304: weight_per_m ≈ 2.7465 кг/м
        # 50 кг / 2.7465 ≈ 18.205 м = 18205 мм
        piece = receive_piece(
            nomenclature=self.nom_circle_kg, warehouse=self.warehouse,
            dims={'weight_kg': Decimal('50')}, user=self.employee,
        )
        self.assertIsNotNone(piece.length_mm)
        self.assertGreater(piece.length_mm, 18100)
        self.assertLess(piece.length_mm, 18400)
        self.assertEqual(piece.weight_kg, Decimal('50.000'))

    def test_receive_without_user_raises(self):
        with self.assertRaises(ValidationError):
            receive_piece(
                nomenclature=self.nom_pipe, warehouse=self.warehouse,
                dims={'length_mm': 6000}, user=None,
            )

    def test_receive_wrong_dims(self):
        with self.assertRaises(ValidationError):
            receive_piece(
                nomenclature=self.nom_pipe, warehouse=self.warehouse,
                dims={'weight_kg': Decimal('10')},
                user=self.employee,
            )

    def test_receive_on_addressed_warehouse_with_or_without_shelf(self):
        warehouse = Warehouse.objects.create(
            code='metal-addressed-test', name='Адресный склад', kind=Warehouse.Kind.METAL, has_locations=True,
        )
        rack = StorageLocation.objects.create(warehouse=warehouse, location_type='rack', code='1')
        section = StorageLocation.objects.create(warehouse=warehouse, location_type='section', parent=rack, code='1')
        shelf = StorageLocation.objects.create(warehouse=warehouse, location_type='shelf', parent=section, code='1')
        url = reverse('warehouse:api:receipt_create')
        base = {'warehouse_id': warehouse.pk, 'nomenclature_id': self.nom_pipe.pk, 'length_mm': 6000}

        for location, expected_status in ((None, 200), (rack.pk, 400), (shelf.pk, 200)):
            with self.subTest(location=location):
                response = self.client.post(url, {**base, 'location_id': location}, content_type='application/json')
                self.assertEqual(response.status_code, expected_status, response.content)
        self.assertCountEqual(
            MetalPiece.objects.filter(warehouse=warehouse).values_list('storage_location_id', flat=True),
            [None, shelf.pk],
        )

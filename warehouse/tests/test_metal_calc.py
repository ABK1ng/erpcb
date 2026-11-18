from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from warehouse.models import MetalKind, MaterialType, MaterialMark, MetalNomenclature
from warehouse.services.metal_calc import (
    calc_weight_per_m, kg_to_mm, mm_to_kg,
)


class CalcWeightPerMTest(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.type_ss, _ = MaterialType.objects.get_or_create(name='Нержавейка')
        cls.mark_304, _ = MaterialMark.objects.get_or_create(
            name='AISI 304',
            defaults={'material_type': cls.type_ss, 'density_g_cm3': Decimal('7.930')},
        )
        cls.kind_circle, _ = MetalKind.objects.get_or_create(
            name='Круг',
            defaults={'min_keep_length_mm': 100, 'geometry_fields': ['diameter_mm']},
        )
        cls.kind_square, _ = MetalKind.objects.get_or_create(
            name='Квадрат',
            defaults={'min_keep_length_mm': 100, 'geometry_fields': ['width_mm', 'height_mm']},
        )
        cls.kind_pipe, _ = MetalKind.objects.get_or_create(
            name='Труба',
            defaults={'min_keep_length_mm': 1000, 'geometry_fields': ['diameter_mm', 'thickness_mm']},
        )
        cls.kind_profile, _ = MetalKind.objects.get_or_create(
            name='Профиль',
            defaults={'min_keep_length_mm': 1000,
                      'geometry_fields': ['width_mm', 'height_mm', 'thickness_mm']},
        )
        cls.kind_hex, _ = MetalKind.objects.get_or_create(
            name='Шестигранник',
            defaults={'min_keep_length_mm': 100, 'geometry_fields': ['width_mm']},
        )

    def _nom(self, **kwargs):
        kwargs.setdefault('arrival_unit', 'kg')
        return MetalNomenclature(
            type=self.type_ss, mark=self.mark_304,
            **kwargs,
        )

    def test_circle_20(self):
        nom = self._nom(kind=self.kind_circle, diameter_mm=Decimal('20'))
        result = calc_weight_per_m(nom)
        self.assertAlmostEqual(float(result), 2.4913, places=3)

    def test_square_40(self):
        nom = self._nom(
            kind=self.kind_square,
            width_mm=Decimal('40'), height_mm=Decimal('40'),
        )
        result = calc_weight_per_m(nom)
        self.assertEqual(result, Decimal('12.6880'))

    def test_pipe_20x2(self):
        nom = self._nom(
            kind=self.kind_pipe,
            diameter_mm=Decimal('20'), thickness_mm=Decimal('2'),
        )
        result = calc_weight_per_m(nom)
        self.assertAlmostEqual(float(result), 0.8969, places=3)

    def test_profile_40x40x2(self):
        nom = self._nom(
            kind=self.kind_profile,
            width_mm=Decimal('40'), height_mm=Decimal('40'),
            thickness_mm=Decimal('2'),
        )
        result = calc_weight_per_m(nom)
        self.assertEqual(result, Decimal('2.4107'))

    def test_hexagon_10(self):
        nom = self._nom(kind=self.kind_hex, width_mm=Decimal('10'))
        result = calc_weight_per_m(nom)
        self.assertAlmostEqual(float(result), 0.6867, places=3)

    def test_no_density_raises(self):
        mark_no, _ = MaterialMark.objects.get_or_create(
            name='_test_ZEDEX_nodensity',
            defaults={'material_type': self.type_ss, 'density_g_cm3': None},
        )
        nom = MetalNomenclature(
            kind=self.kind_circle, type=self.type_ss, mark=mark_no,
            arrival_unit='kg', diameter_mm=Decimal('20'),
        )
        with self.assertRaises(ValidationError):
            calc_weight_per_m(nom)

    def test_wrong_unit_raises(self):
        nom = self._nom(
            kind=self.kind_circle, diameter_mm=Decimal('20'),
            arrival_unit='m',
        )
        with self.assertRaises(ValidationError):
            calc_weight_per_m(nom)

    def test_kg_to_mm(self):
        nom = self._nom(kind=self.kind_circle, diameter_mm=Decimal('20'))
        nom.weight_per_m_kg = calc_weight_per_m(nom)
        result = kg_to_mm(Decimal('50'), nom)
        self.assertAlmostEqual(result, 20070, delta=5)

    def test_mm_to_kg(self):
        nom = self._nom(kind=self.kind_circle, diameter_mm=Decimal('20'))
        nom.weight_per_m_kg = calc_weight_per_m(nom)
        result = mm_to_kg(2000, nom)
        self.assertAlmostEqual(float(result), 4.983, places=2)
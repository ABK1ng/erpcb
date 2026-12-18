from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from warehouse.models import (
    Warehouse, MetalKind, MaterialType, MaterialMark,
    MetalNomenclature, MetalPiece, Order,
)
from warehouse.services.receipt import receive_piece
from warehouse.services.write_off import write_off_piece

from . import WarehouseAccountMixin


class WriteOffPieceTest(WarehouseAccountMixin, TestCase):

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
        # Уникальная номенклатура для теста
        cls.nom_pipe = MetalNomenclature.objects.create(
            kind=cls.kind_pipe, type=cls.type_ss, mark=cls.mark,
            diameter_mm=Decimal('25'), thickness_mm=Decimal('3'),
            arrival_unit='m',
        )
        cls.order, _ = Order.objects.get_or_create(
            number='_test_ЗК-001',
            defaults={'name': 'Тестовый заказ', 'is_system': False},
        )

    def _make_pipe(self, length_mm=6000):
        return receive_piece(
            nomenclature=self.nom_pipe, warehouse=self.warehouse,
            dims={'length_mm': length_mm}, user=self.employee,
        )

    def test_write_off_simple(self):
        piece = self._make_pipe(6000)
        movements = write_off_piece(
            piece=piece, remaining={'length_mm': 4000},
            user=self.employee, order=self.order,
        )
        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0].type, 'write_off')
        self.assertEqual(movements[0].length_mm, 2000)
        self.assertEqual(movements[0].order, self.order)

        piece.refresh_from_db()
        self.assertEqual(piece.length_mm, 4000)

    def test_write_off_exact_to_zero(self):
        piece = self._make_pipe(6000)
        movements = write_off_piece(
            piece=piece, remaining={'length_mm': 0},
            user=self.employee,
        )
        # При остатке 0 — только write_off, без waste
        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0].type, 'write_off')
        self.assertEqual(movements[0].length_mm, 6000)

        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())

    def test_write_off_below_threshold(self):
        piece = self._make_pipe(6000)
        # Остаток 500 мм < порога 1000 → в отходы
        movements = write_off_piece(
            piece=piece, remaining={'length_mm': 500},
            user=self.employee,
        )
        self.assertEqual(len(movements), 2)
        self.assertEqual(movements[0].length_mm, 5500)
        self.assertEqual(movements[1].type, 'waste')
        self.assertEqual(movements[1].length_mm, 500)

        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())

    def test_write_off_above_threshold(self):
        piece = self._make_pipe(6000)
        movements = write_off_piece(
            piece=piece, remaining={'length_mm': 1500},
            user=self.employee,
        )
        self.assertEqual(len(movements), 1)
        self.assertEqual(movements[0].length_mm, 4500)

        piece.refresh_from_db()
        self.assertEqual(piece.length_mm, 1500)

    def test_write_off_more_than_original_raises(self):
        piece = self._make_pipe(6000)
        with self.assertRaises(ValidationError):
            write_off_piece(
                piece=piece, remaining={'length_mm': 7000},
                user=self.employee,
            )

    def test_write_off_no_change_raises(self):
        piece = self._make_pipe(6000)
        with self.assertRaises(ValidationError):
            write_off_piece(
                piece=piece, remaining={'length_mm': 6000},
                user=self.employee,
            )

    def test_write_off_without_user_raises(self):
        piece = self._make_pipe(6000)
        with self.assertRaises(ValidationError):
            write_off_piece(
                piece=piece, remaining={'length_mm': 4000},
                user=None,
            )
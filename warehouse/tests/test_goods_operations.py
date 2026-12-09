from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from warehouse.models import GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, StorageLocation, Warehouse

from . import WarehouseAccountMixin


class GoodsOperationsTest(WarehouseAccountMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.goods = GoodsNomenclature.objects.get(name='Перчатки')
        cls.metre = GoodsNomenclature.objects.create(
            kind=GoodsKind.objects.get(unit=GoodsKind.Unit.M), name='Шланг для теста',
        )
        cls.kg = GoodsNomenclature.objects.create(
            kind=GoodsKind.objects.create(name='Весовой', unit=GoodsKind.Unit.KG), name='Порошок',
        )
        cls.tool = GoodsNomenclature.objects.create(
            kind=GoodsKind.objects.get(unit=GoodsKind.Unit.PCS, is_returnable=True), name='Ключ',
        )
        cls.warehouse = Warehouse.objects.create(name='Тестовый товарный', code='goods-test', kind=Warehouse.Kind.GOODS)
        cls.addressed = Warehouse.objects.create(
            name='Тестовый адресный', code='goods-addressed-test', kind=Warehouse.Kind.GOODS, has_locations=True,
        )
        rack = StorageLocation.objects.create(warehouse=cls.addressed, location_type='rack', code='1')
        section = StorageLocation.objects.create(warehouse=cls.addressed, location_type='section', code='2', parent=rack)
        cls.shelf = StorageLocation.objects.create(warehouse=cls.addressed, location_type='shelf', code='3', parent=section)

    def test_goods_stock_sorts_quantity_numerically_and_keeps_the_warehouse_filter(self):
        GoodsPiece.objects.create(nomenclature=self.goods, warehouse=self.warehouse, quantity=10)
        GoodsPiece.objects.create(nomenclature=self.tool, warehouse=self.warehouse, quantity=2)
        url = reverse('warehouse:goods_stock')
        for direction, quantities in (('desc', [10, 2]), ('asc', [2, 10])):
            response = self.client.get(url, {
                'sort': 'quantity', 'direction': direction, 'warehouse': self.warehouse.pk,
            })
            self.assertEqual([row['quantity'] for row in response.context['rows']], quantities)
            links = response.context['stock_headers'][3]['links']
            for order in ('asc', 'desc'):
                self.assertIn(f'warehouse={self.warehouse.pk}', links[order])
                self.assertIn(f'direction={order}', links[order])

    def receipt(self, nomenclature, **fields):
        return self.client.post(reverse('warehouse:api:goods_receipt'), {
            'warehouse': self.warehouse.pk, 'nomenclature': nomenclature.pk, **fields,
        }, content_type='application/json')

    def write_off(self, piece, **fields):
        return self.client.post(reverse('warehouse:api:goods_write_off'), {
            'piece_id': piece.pk, **fields,
        }, content_type='application/json')

    def test_receipt_and_partial_then_full_write_off(self):
        self.assertEqual(self.receipt(self.goods, quantity='10').status_code, 201)
        piece = GoodsPiece.objects.get(nomenclature=self.goods)
        self.assertEqual(piece.quantity, 10)
        self.assertEqual(self.write_off(piece, quantity='11').status_code, 400)
        self.assertEqual(self.write_off(piece, quantity='3').status_code, 201)
        piece.refresh_from_db()
        self.assertEqual(piece.quantity, 7)
        self.assertEqual(self.write_off(piece).status_code, 201)
        self.assertFalse(GoodsPiece.objects.filter(pk=piece.pk).exists())
        self.assertCountEqual(
            GoodsMovement.objects.values_list('type', 'quantity'),
            [('receipt', 10), ('write_off', 3), ('write_off', 7)],
        )
        card = self.client.get(reverse('warehouse:goods_movements_card_partial')).json()['html']
        self.assertIn('Перчатки', card)
        self.assertIn('data-type="out"', card)

    def test_amount_follows_unit(self):
        self.assertEqual(self.receipt(self.goods, quantity='1.5').status_code, 400)
        self.assertEqual(self.receipt(self.metre, quantity='2').status_code, 400)
        self.assertEqual(self.receipt(self.metre, length_mm=2000).status_code, 201)
        metre_piece = GoodsPiece.objects.get(nomenclature=self.metre)
        self.assertEqual(self.write_off(metre_piece, length_mm=500).status_code, 201)
        metre_piece.refresh_from_db()
        self.assertEqual(metre_piece.length_mm, 1500)
        self.assertIsNone(metre_piece.quantity)
        self.assertEqual(self.receipt(self.kg, quantity='2.750').status_code, 201)
        kg_piece = GoodsPiece.objects.get(nomenclature=self.kg)
        self.assertEqual(self.write_off(kg_piece, quantity='0.375').status_code, 201)
        kg_piece.refresh_from_db()
        self.assertEqual(kg_piece.quantity, Decimal('2.375'))

    def test_addressed_receipt_accepts_optional_shelf_on_selected_warehouse(self):
        self.assertEqual(self.receipt(self.goods, warehouse=self.addressed.pk, quantity=2).status_code, 201)
        self.assertEqual(self.receipt(self.goods, storage_location=self.shelf.pk, quantity=2).status_code, 400)
        response = self.receipt(self.goods, warehouse=self.addressed.pk, storage_location=self.shelf.pk, quantity=2)
        self.assertEqual(response.status_code, 201, response.content)
        stock = self.client.get(reverse('warehouse:api:goods_available_stock'), {'nomenclature': self.goods.pk}).json()
        self.assertCountEqual([item['location'] for item in stock['items']], [None, 'ст1с2п3'])

    def test_returnable_goods_are_individual_and_issued_units_are_unavailable(self):
        self.assertEqual(self.receipt(self.tool, quantity=2).status_code, 201)
        pieces = list(GoodsPiece.objects.filter(nomenclature=self.tool))
        self.assertEqual([piece.quantity for piece in pieces], [1, 1])
        piece = pieces[0]
        piece.issued_to = 'Сотрудник'
        piece.issued_at = timezone.now()
        piece.save(update_fields=['issued_to', 'issued_at'])
        stock = self.client.get(reverse('warehouse:api:goods_available_stock'), {'nomenclature': self.tool.pk}).json()
        self.assertEqual([item['id'] for item in stock['items']], [pieces[1].pk])
        self.assertEqual(self.write_off(piece).status_code, 400)

    def test_goods_stock_groups_available_amounts_across_warehouses(self):
        GoodsPiece.objects.bulk_create([
            GoodsPiece(nomenclature=self.goods, warehouse=self.warehouse, quantity=2),
            GoodsPiece(nomenclature=self.goods, warehouse=self.warehouse, quantity=3),
            GoodsPiece(nomenclature=self.goods, warehouse=self.addressed, quantity=5),
            GoodsPiece(nomenclature=self.goods, warehouse=self.addressed, quantity=0),
            GoodsPiece(nomenclature=self.tool, warehouse=self.warehouse, quantity=1,
                       issued_to='Сотрудник', issued_at=timezone.now()),
            GoodsPiece(nomenclature=self.metre, warehouse=self.warehouse, length_mm=1250),
            GoodsPiece(nomenclature=self.metre, warehouse=self.addressed, length_mm=1500),
            GoodsPiece(nomenclature=self.kg, warehouse=self.warehouse, quantity=Decimal('1.125')),
            GoodsPiece(nomenclature=self.kg, warehouse=self.warehouse, quantity=Decimal('0.750')),
        ])
        page = self.client.get(reverse('warehouse:goods_stock'))
        self.assertTemplateUsed(page, 'warehouse/includes/_goods_movement_modal.html')
        self.assertContains(page, 'data-bs-target="#goodsMovementModal"', count=2)
        self.assertContains(page, 'data-refresh-event="warehouse:goods-movements-changed"')
        rows = {row['nomenclature'].pk: row for row in page.context['rows']}
        self.assertEqual(len(page.context['rows']), 3)
        self.assertNotIn(self.tool.pk, rows)
        self.assertEqual(rows[self.goods.pk]['quantity'], Decimal(10))
        self.assertEqual(rows[self.goods.pk]['warehouses'], [self.addressed.name, self.warehouse.name])
        self.assertEqual(rows[self.metre.pk]['quantity'], Decimal('2.75'))
        self.assertEqual(rows[self.kg.pk]['quantity'], Decimal('1.875'))

    def test_goods_stock_partial_keeps_filters_after_receipt_and_write_off(self):
        url = reverse('warehouse:goods_stock_table')
        filters = {'warehouse': self.addressed.pk, 'kind': self.goods.kind_id, 'unit': 'pcs', 'query': 'ПЕРЧАТКИ'}
        self.assertEqual(self.client.get(url, filters).context['rows'], [])
        self.assertEqual(self.receipt(self.goods, quantity=10).status_code, 201)
        self.assertEqual(self.receipt(self.goods, warehouse=self.addressed.pk, quantity=8).status_code, 201)
        response = self.client.get(url, filters)
        self.assertTemplateNotUsed(response, 'warehouse/base.html')
        row, = response.context['rows']
        self.assertEqual(row['quantity'], Decimal(8))
        self.assertEqual(row['warehouses'], [self.addressed.name])
        piece = GoodsPiece.objects.get(nomenclature=self.goods, warehouse=self.addressed)
        self.assertEqual(self.write_off(piece, quantity=3).status_code, 201)
        row, = self.client.get(url, filters).context['rows']
        self.assertEqual(row['quantity'], Decimal(5))

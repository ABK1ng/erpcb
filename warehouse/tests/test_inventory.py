from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, InventorySession, MaterialMark,
    MetalInventoryLine, MetalKind, MetalMovement, MetalNomenclature, MetalPiece, StorageLocation, Warehouse,
)

from . import WarehouseAccountMixin


class InventoryWorkflowTests(WarehouseAccountMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.warehouse = Warehouse.objects.create(name='Склад пилы', code='inventory-saw', kind='mixed', has_locations=True)
        cls.other = Warehouse.objects.create(name='Другой склад', code='inventory-other', kind='mixed')
        rack = StorageLocation.objects.create(warehouse=cls.warehouse, code='1', location_type='rack')
        section = StorageLocation.objects.create(warehouse=cls.warehouse, parent=rack, code='1', location_type='section')
        cls.old_shelf = StorageLocation.objects.create(warehouse=cls.warehouse, parent=section, code='1', location_type='shelf')
        cls.new_shelf = StorageLocation.objects.create(warehouse=cls.warehouse, parent=section, code='2', location_type='shelf')
        mark = MaterialMark.objects.get(name='AISI 304')
        cls.profile = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Профиль'), type=mark.material_type, mark=mark,
            width_mm=40, height_mm=40, thickness_mm=2, arrival_unit='kg',
        )
        kind, _ = GoodsKind.objects.get_or_create(name='Тестовые болты', defaults={'unit': 'pcs'})
        cls.goods = GoodsNomenclature.objects.create(kind=kind, name='Болт М8 для пересчёта')

    def start(self):
        url = reverse('warehouse:inventory_list')
        self.assertContains(self.client.get(url), 'Начать инвентаризацию')
        response = self.client.post(url, {'warehouse': self.warehouse.pk, 'responsible': self.employee.pk})
        session = InventorySession.objects.get(warehouse=self.warehouse, status='open')
        self.url = reverse('warehouse:inventory_detail', args=[session.pk])
        self.assertRedirects(response, self.url)
        return session

    def add_metal(self, length, count, revision=None):
        if revision is None:
            revision = InventorySession.objects.get(warehouse=self.warehouse, status='open').revision
        return self.client.post(self.url, {
            'action': 'metal', 'metal-nomenclature': self.profile.pk, 'metal-storage_location': self.new_shelf.pk,
            'metal-length_mm': length, 'metal-count': count, 'metal-revision': revision,
        })

    def goods_receipt(self, warehouse):
        return self.client.post(reverse('warehouse:api:goods_receipt'), {
            'nomenclature': self.goods.pk, 'warehouse': warehouse.pk, 'quantity': '2',
        }, content_type='application/json')

    def test_replaces_stock_and_links_only_discrepancies_to_inventory(self):
        old_full = MetalPiece.objects.create(
            nomenclature=self.profile, warehouse=self.warehouse, storage_location=self.old_shelf,
            length_mm=6000, weight_kg='14.465',
        )
        MetalPiece.objects.bulk_create([
            MetalPiece(nomenclature=self.profile, warehouse=self.warehouse, length_mm=6000, weight_kg='14.465')
            for _ in range(5)
        ])
        other_piece = MetalPiece.objects.create(
            nomenclature=self.profile, warehouse=self.other, length_mm=5000, weight_kg='12.054',
        )
        goods = GoodsPiece.objects.create(nomenclature=self.goods, warehouse=self.warehouse, quantity=10)
        issued = GoodsPiece.objects.create(
            nomenclature=self.goods, warehouse=self.warehouse, quantity=1, issued_to='Мастер', issued_at=timezone.now(),
        )
        previous = InventorySession.objects.create(warehouse=self.warehouse, responsible=self.employee, status='closed')
        legacy = MetalInventoryLine.objects.create(session=previous, piece=old_full)
        session = self.start()
        self.assertEqual(self.goods_receipt(self.warehouse).status_code, 400)
        self.assertEqual(self.goods_receipt(self.other).status_code, 201)
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': old_full.pk,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)
        self.assertIn('инвентаризацию', response.json()['detail'][0] if isinstance(response.json(), dict) else response.json()[0])
        response = self.client.post(reverse('warehouse:api:goods_write_off'), {
            'piece_id': goods.pk, 'quantity': 1,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 400)

        self.assertContains(self.client.get(self.url), 'Длина одного куска, мм')
        for length, count in ((6000, 5), (2000, 1), (1500, 1)):
            response = self.add_metal(length, count)
            self.assertEqual(response.status_code, 302, response.context and response.context['count_forms']['metal'].errors)
        self.assertEqual(self.client.post(self.url, {
            'action': 'goods', 'goods-nomenclature': self.goods.pk, 'goods-quantity': '8',
            'goods-storage_location': self.new_shelf.pk, 'goods-revision': 3,
        }).status_code, 302)
        self.assertEqual(MetalPiece.objects.filter(warehouse=self.warehouse).count(), 6)
        self.assertFalse(MetalMovement.objects.exists())
        preview = self.client.get(self.url, {'review': 1})
        self.assertContains(preview, 'Недостача')
        self.assertContains(preview, 'Излишек')
        self.assertContains(preview, '1500 мм')
        session.refresh_from_db()
        self.assertRedirects(self.client.post(self.url, {'action': 'close', 'revision': session.revision}), self.url)

        self.assertCountEqual(MetalPiece.objects.filter(warehouse=self.warehouse).values_list('length_mm', flat=True), [6000] * 5 + [2000, 1500])
        self.assertEqual(MetalPiece.objects.filter(warehouse=self.warehouse, storage_location=self.new_shelf).count(), 7)
        self.assertEqual(MetalPiece.objects.get(warehouse=self.warehouse, length_mm=1500).weight_kg, Decimal('3.616'))
        self.assertTrue(MetalPiece.objects.filter(pk=other_piece.pk).exists())
        self.assertFalse(MetalPiece.objects.filter(pk=old_full.pk).exists())
        self.assertTrue(GoodsPiece.objects.filter(pk=issued.pk).exists())
        self.assertEqual(GoodsPiece.objects.get(warehouse=self.warehouse, issued_to__isnull=True).quantity, 8)
        legacy.refresh_from_db()
        self.assertIsNone(legacy.piece_id)
        self.assertIn('AISI 304', legacy.piece_description)
        self.assertCountEqual(session.metal_movements.values_list('type', 'length_mm'), [
            ('inventory_shortage', 6000), ('inventory_surplus', 2000), ('inventory_surplus', 1500),
        ])
        self.assertEqual(session.goods_movements.values_list('type', 'quantity').get(), ('inventory_shortage', 2))
        session.refresh_from_db()
        self.assertEqual(session.status, 'closed')
        journal = self.client.get(reverse('warehouse:movements'), {'inventory': session.pk})
        self.assertContains(journal, f'Инвентаризация №{session.pk}', count=4)
        self.assertNotContains(journal, 'Приход</span>')
        self.assertEqual(self.goods_receipt(self.warehouse).status_code, 201)
        self.assertEqual(session.metal_movements.count(), 3)

    def test_stale_review_and_unconfirmed_empty_stock_keep_warehouse_closed(self):
        session = self.start()
        duplicate = self.client.post(reverse('warehouse:inventory_list'), {'warehouse': self.warehouse.pk, 'responsible': self.employee.pk})
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(InventorySession.objects.filter(warehouse=self.warehouse).count(), 1)
        self.assertContains(self.client.post(self.url, {'action': 'close', 'revision': 0}), 'Подтвердите, что выбранный склад пуст.')
        self.assertEqual(self.add_metal(6000, 5).status_code, 302)
        self.assertContains(self.add_metal(6000, 5, revision=0), 'Пересчёт изменился.')
        self.assertEqual(session.metal_counts.count(), 1)
        self.assertContains(self.client.post(self.url, {'action': 'close', 'revision': 0}), 'Пересчёт изменился.')
        session.refresh_from_db()
        self.assertEqual(session.status, 'open')
        self.assertFalse(MetalPiece.objects.exists())
        self.assertEqual(self.client.post(self.url, {'action': 'cancel'}).status_code, 400)
        session.refresh_from_db()
        self.assertEqual(session.status, 'open')
        self.assertRedirects(self.client.post(self.url, {'action': 'close', 'revision': session.revision}), self.url)
        self.assertEqual(self.goods_receipt(self.warehouse).status_code, 201)

    def test_counts_goods_sold_by_length_in_millimeters(self):
        kind = GoodsKind.objects.create(name='Тестовый кабель', unit=GoodsKind.Unit.M)
        goods = GoodsNomenclature.objects.create(kind=kind, name='Кабель для пересчёта')
        session = self.start()
        self.assertContains(self.client.get(self.url), 'Общая длина, мм')
        self.assertEqual(self.client.post(self.url, {
            'action': 'goods', 'goods-nomenclature': goods.pk, 'goods-length_mm': 1750, 'goods-revision': 0,
        }).status_code, 302)
        self.assertEqual(session.goods_counts.get().length_mm, 1750)
        self.assertRedirects(self.client.post(self.url, {'action': 'close', 'revision': 1}), self.url)
        self.assertEqual(GoodsPiece.objects.get(nomenclature=goods, warehouse=self.warehouse).length_mm, 1750)

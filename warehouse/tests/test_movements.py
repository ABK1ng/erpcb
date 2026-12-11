import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from warehouse.models import (
    GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, InventorySession, MaterialMark, MaterialType,
    MetalKind, MetalMovement, MetalNomenclature, Order, Warehouse,
)

from . import WarehouseAccountMixin


class MovementJournalTest(WarehouseAccountMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        metal_kind, _ = MetalKind.objects.get_or_create(name='Труба')
        material = MaterialType.objects.create(name='Сталь для журнала')
        mark = MaterialMark.objects.create(name='Марка журнала', material_type=material)
        pipe = MetalNomenclature.objects.create(
            kind=metal_kind, type=material, mark=mark, diameter_mm=89, thickness_mm=3,
        )
        cls.pipe = pipe
        goods_kind = GoodsKind.objects.get(name='Крепёж')
        cls.goods = GoodsNomenclature.objects.create(kind=goods_kind, name='Болт М12')
        cls.warehouse = Warehouse.objects.create(name='Склад журнала', code='journal', kind=Warehouse.Kind.MIXED)
        cls.old_warehouse = Warehouse.objects.create(
            name='Закрытый склад', code='journal-old', kind=Warehouse.Kind.GOODS, is_active=False,
        )
        cls.order = Order.objects.create(number='J-15', name='Заказ журнала')
        cls.timestamp = datetime(2026, 12, 1, 22, 30, tzinfo=timezone.utc)

        batch = uuid.uuid4()
        for length, batch_id, is_reverted in (
            (6000, batch, False), (5000, batch, False), (4000, batch, True),
            (3000, None, False), (2000, None, False),
        ):
            MetalMovement.objects.create(
                type=MetalMovement.Type.RECEIPT, nomenclature=pipe, warehouse=cls.warehouse,
                length_mm=length, user_ref=cls.employee, batch_id=batch_id, is_reverted=is_reverted,
            )
        MetalMovement.objects.update(created_at=cls.timestamp)

        goods_movement = GoodsMovement.objects.create(
            type=GoodsMovement.Type.WRITE_OFF, nomenclature=cls.goods, warehouse=cls.old_warehouse,
            quantity=3, user_ref=cls.employee, order=cls.order, comment='В работу',
        )
        GoodsMovement.objects.filter(pk=goods_movement.pk).update(created_at=cls.timestamp + timedelta(days=1))

    def test_journal_combines_categories_and_groups_batches(self):
        response = self.client.get(reverse('warehouse:movements'))
        self.assertContains(response, 'Журнал операций')
        self.assertContains(response, 'Отменено', count=1)
        self.assertContains(response, 'В работу')
        self.assertContains(response, '<i class="ti ti-circle-dotted"></i>', count=4, html=True)
        self.assertContains(response, '<i class="ti ti-nut"></i>', count=1, html=True)
        rows = list(response.context['page'])
        self.assertEqual(
            [(row['category'], row['amount'], row['unit']) for row in rows],
            [('goods', Decimal(3), 'шт'), ('metal', 2000, 'мм'), ('metal', 3000, 'мм'),
             ('metal', 4000, 'мм'), ('metal', 11000, 'мм')],
        )
        self.assertEqual(rows[-1]['piece_count'], 2)

    def test_glove_icon_is_displayed_on_goods_stock_and_movement_tables(self):
        gloves = GoodsNomenclature.objects.get(name='Перчатки')
        GoodsPiece.objects.create(nomenclature=gloves, warehouse=self.warehouse, quantity=2)
        GoodsMovement.objects.create(
            type=GoodsMovement.Type.RECEIPT, nomenclature=gloves, warehouse=self.warehouse,
            quantity=2, user_ref=self.employee,
        )
        for route in ('goods_stock_table', 'movements_table'):
            response = self.client.get(reverse(f'warehouse:{route}'), {'query': 'Перчатки'})
            self.assertContains(response, 'class="wh-glove-icon"', count=1)
            self.assertContains(response, 'Перчатки')
        response = self.client.get(reverse('warehouse:goods_movements_card_partial'))
        self.assertIn('class="wh-glove-icon"', response.json()['html'])

    def test_filters_use_local_dates_and_search_displayed_nomenclature(self):
        response = self.client.get(reverse('warehouse:movements'), {
            'category': 'metal', 'type': 'receipt', 'warehouse': self.warehouse.pk,
            'date_from': '2026-12-02', 'date_to': '2026-12-02', 'query': 'ТРУБА 89',
        })
        self.assertEqual(response.context['page'].paginator.count, 4)

        response = self.client.get(reverse('warehouse:movements'), {
            'warehouse': self.old_warehouse.pk, 'order': self.order.pk, 'type': 'write_off', 'query': 'болт м12',
        })
        row, = response.context['page']
        self.assertEqual(row['movement'].order, self.order)
        self.assertContains(response, 'Закрытый склад')

        response = self.client.get(reverse('warehouse:movements'), {'query': 'Нет такой позиции'})
        self.assertContains(response, 'Движения не найдены')

        response = self.client.get(reverse('warehouse:movements'), {
            'date_from': '2026-12-03', 'date_to': '2026-12-02',
        })
        self.assertContains(response, 'Укажите дату окончания не раньше даты начала.')
        self.assertIsNone(response.context['page'])

    def test_pagination_keeps_filters_and_orders_rows_with_matching_timestamps(self):
        GoodsMovement.objects.bulk_create([
            GoodsMovement(
                type=GoodsMovement.Type.RECEIPT, nomenclature=self.goods, warehouse=self.warehouse,
                quantity=1, user_ref=self.employee,
            )
            for _ in range(51)
        ])
        GoodsMovement.objects.update(created_at=self.timestamp)
        url = reverse('warehouse:movements')
        filters = {'category': 'goods', 'type': 'receipt'}
        first = self.client.get(url, filters)
        self.assertContains(first, '?category=goods&amp;type=receipt&amp;page=2')
        second = self.client.get(reverse('warehouse:movements_table'), {**filters, 'page': 2})
        self.assertTemplateNotUsed(second, 'warehouse/base.html')
        self.assertContains(second, f'href="{url}?category=goods&amp;type=receipt&amp;page=1"')
        self.assertEqual(len(first.context['page']), 50)
        first_ids = [row['movement_id'] for row in first.context['page']]
        last, = second.context['page']
        self.assertEqual([*first_ids, last['movement_id']], sorted(
            GoodsMovement.objects.filter(type='receipt').values_list('pk', flat=True), reverse=True,
        ))
        goods_url = reverse('warehouse:goods_movements')
        scoped_page = self.client.get(reverse('warehouse:goods_movements_table'), {'unit': 'pcs', 'page': 2})
        self.assertContains(scoped_page, f'href="{goods_url}?unit=pcs&amp;page=1"')

    def test_metal_section_matches_piece_dimensions_and_keeps_batch_totals(self):
        url = reverse('warehouse:metal_movements')
        response = self.client.get(url, {
            'category': 'goods', 'kind': self.pipe.kind_id, 'material_type': self.pipe.type_id,
            'mark': self.pipe.mark_id, 'length_from': 5900, 'length_to': 6000,
            'employee': self.employee.pk, 'status': 'active',
        })
        self.assertContains(response, 'Параметры металла')
        self.assertContains(response, reverse('warehouse:metal_movements_table'))
        self.assertContains(response, reverse('warehouse:goods_movements'))
        self.assertNotContains(response, 'name="category"')
        for heading in ('Вид металла', 'Тип материала', 'Марка'):
            self.assertContains(response, f'<th scope="col">{heading}</th>', html=True)
        for value in (self.pipe.type.name, self.pipe.mark.name):
            self.assertContains(response, f'<td>{value}</td>', html=True)
        row, = response.context['page']
        self.assertEqual((row['category'], row['amount'], row['piece_count']), ('metal', 11000, 2))
        response = self.client.get(url, {'status': 'reverted'})
        row, = response.context['page']
        self.assertTrue(row['movement'].is_reverted)

        sheet = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Лист'), type=self.pipe.type, mark=self.pipe.mark, thickness_mm=2,
        )
        session = InventorySession.objects.create(warehouse=self.warehouse, responsible=self.employee, status='closed')
        difference = MetalMovement.objects.create(
            type=MetalMovement.Type.INVENTORY_SURPLUS, inventory_session=session, nomenclature=sheet,
            warehouse=self.warehouse, length_mm=1, width_mm=1500, height_mm=3000, user_ref=self.employee,
        )
        response = self.client.get(url, {'width_mm': 1500, 'height_mm': 3000, 'source': 'inventory'})
        row, = response.context['page']
        self.assertEqual(row['movement'], difference)
        response = self.client.get(url, {'length_from': 1, 'length_to': 1})
        self.assertEqual(list(response.context['page']), [])
        partial = self.client.get(reverse('warehouse:metal_movements_table'), {'length_from': 1, 'length_to': 1})
        self.assertContains(partial, 'colspan="11"')

    def test_goods_section_filters_quantity_in_selected_unit_and_recipient(self):
        cable = GoodsNomenclature.objects.create(kind=GoodsKind.objects.get(name='Шланг'), name='Шланг тестовый')
        issued = GoodsMovement.objects.create(
            type=GoodsMovement.Type.ISSUE, nomenclature=cable, warehouse=self.warehouse,
            length_mm=1500, user_ref=self.employee, issued_to='Монтажник',
        )
        url = reverse('warehouse:goods_movements')
        response = self.client.get(url, {
            'kind': cable.kind_id, 'unit': 'm', 'amount_from': 1000, 'amount_to': 1800, 'issued_to': 'Монтажник',
        })
        self.assertContains(response, 'Параметры товара')
        row, = response.context['page']
        self.assertEqual(row['movement'], issued)
        self.assertEqual(row['unit'], 'мм')
        response = self.client.get(url, {'unit': 'pcs', 'amount_to': 2})
        self.assertEqual(list(response.context['page']), [])
        response = self.client.get(url, {'amount_from': 2})
        self.assertContains(response, 'Выберите единицу учёта для фильтра по количеству.')

    def test_metal_section_displays_and_searches_compact_sizes(self):
        profile = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Профиль'), type=self.pipe.type, mark=self.pipe.mark,
            width_mm=40, height_mm=40, thickness_mm=3,
        )
        tube = MetalNomenclature.objects.create(
            kind=self.pipe.kind, type=self.pipe.type, mark=self.pipe.mark, diameter_mm=53,
            thickness_mm=Decimal('1.50'),
        )
        for nomenclature, size in ((profile, '40x40x3'), (tube, '53x1,5')):
            MetalMovement.objects.create(
                type=MetalMovement.Type.RECEIPT, nomenclature=nomenclature, warehouse=self.warehouse,
                length_mm=6000, user_ref=self.employee,
            )
            response = self.client.get(reverse('warehouse:metal_movements_table'), {'query': size})
            self.assertContains(response, f'<span class="wh-cell-main">{size}</span>', html=True)
            row, = response.context['page']
            self.assertEqual(row['movement'].nomenclature, nomenclature)
            self.assertNotContains(response, nomenclature.name_display)

    def test_old_receipt_link_redirects_to_stock_with_receipt_form(self):
        stock_url = reverse('warehouse:metal_stock')
        receipt_url = reverse('warehouse:receipt')
        response = self.client.get(receipt_url, follow=True)
        self.assertRedirects(response, stock_url)
        self.assertContains(response, 'data-bs-target="#receiptModal"')
        self.assertNotContains(response, f'href="{receipt_url}"')

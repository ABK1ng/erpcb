from django.test import TestCase
from django.urls import reverse

from warehouse.models import MaterialMark, MaterialType, MetalKind, MetalNomenclature, MetalPiece, Warehouse

from . import WarehouseAccountMixin


class MetalStockTest(WarehouseAccountMixin, TestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        pipe_kind, _ = MetalKind.objects.get_or_create(name='Труба')
        sheet_kind, _ = MetalKind.objects.get_or_create(name='Лист')
        material = MaterialType.objects.create(name='Сталь для проверки остатков')
        mark = MaterialMark.objects.create(name='Складская марка', material_type=material)
        cls.pipe = MetalNomenclature.objects.create(
            kind=pipe_kind, type=material, mark=mark, diameter_mm=89, thickness_mm=3,
        )
        cls.sheet = MetalNomenclature.objects.create(kind=sheet_kind, type=material, mark=mark, thickness_mm=3)
        cls.first = Warehouse.objects.create(name='Склад А', code='metal-stock-a', kind=Warehouse.Kind.METAL)
        cls.second = Warehouse.objects.create(name='Склад Б', code='metal-stock-b', kind=Warehouse.Kind.METAL)
        for warehouse, length in (
            (cls.first, 6000), (cls.second, 6000), (cls.first, 1250),
            (cls.second, 1250), (cls.first, 2000), (cls.second, 500),
        ):
            MetalPiece.objects.create(nomenclature=cls.pipe, warehouse=warehouse, length_mm=length)
        MetalPiece.objects.create(nomenclature=cls.pipe, warehouse=cls.first, length_mm=0)
        MetalPiece.objects.create(nomenclature=cls.sheet, warehouse=cls.second, width_mm=1500, height_mm=3000)

    def test_page_groups_stock_by_nomenclature_and_piece_length(self):
        response = self.client.get(reverse('warehouse:metal_stock'))
        self.assertContains(response, 'Фильтры остатков')
        self.assertContains(response, 'Длина куска, мм')
        self.assertContains(response, 'Общая длина, мм')
        self.assertContains(response, '<td class="num wh-qty">12000</td>', html=True)
        self.assertTemplateUsed(response, 'warehouse/includes/_warehouse_menu.html')
        self.assertTemplateUsed(response, 'warehouse/includes/_receipt_modal.html')
        self.assertTemplateUsed(response, 'warehouse/includes/_modal_write_off_metal.html')
        self.assertContains(response, 'data-bs-target="#receiptModal"', count=1)
        self.assertContains(response, 'data-bs-target="#writeoffModal"', count=1)
        self.assertContains(response, 'data-kind="Труба" data-icon="ti-circle-dotted"', count=3)
        rows = response.context['rows']
        self.assertEqual(len(rows), 5)
        pipe_rows = [row for row in rows if row['nomenclature'] == self.pipe]
        self.assertEqual([row['length_mm'] for row in pipe_rows], [6000, 2000, 1250, 500])
        full, _, offcut, _ = pipe_rows
        self.assertTrue(full['is_full_length'])
        self.assertEqual(full['count'], 2)
        self.assertEqual(full['total_length_mm'], 12000)
        self.assertTrue(offcut['is_offcut'])
        self.assertEqual(offcut['count'], 2)
        self.assertEqual(offcut['total_length_mm'], 2500)
        self.assertEqual(offcut['warehouses'], ['Склад А', 'Склад Б'])
        sheet, = [row for row in rows if row['nomenclature'] == self.sheet]
        self.assertEqual(sheet['count'], 1)
        self.assertIsNone(sheet['length_mm'])
        self.assertIsNone(sheet['total_length_mm'])

    def test_sort_length_both_directions_with_missing_lengths_last(self):
        url = reverse('warehouse:metal_stock')
        descending = self.client.get(url, {'sort': 'length', 'direction': 'desc'})
        self.assertContains(descending, 'aria-sort="descending"')
        self.assertEqual(
            [row['length_mm'] for row in descending.context['rows']], [6000, 2000, 1250, 500, None],
        )
        ascending = self.client.get(reverse('warehouse:metal_stock_table'), {'sort': 'length', 'direction': 'asc'})
        self.assertContains(ascending, 'aria-sort="ascending"')
        self.assertEqual(
            [row['length_mm'] for row in ascending.context['rows']], [500, 1250, 2000, 6000, None],
        )

    def test_partial_filters_and_counts_only_selected_warehouse_stock(self):
        response = self.client.get(reverse('warehouse:metal_stock_table'), {
            'kind': self.pipe.kind_id,
            'material_type': self.pipe.type_id,
            'mark': self.pipe.mark_id,
            'warehouse': self.first.pk,
            'query': 'ТРУБА 89',
        })
        self.assertTemplateNotUsed(response, 'warehouse/base.html')
        self.assertContains(response, '<i class="ti ti-circle-dotted"></i>', count=3, html=True)
        rows = response.context['rows']
        self.assertEqual([row['length_mm'] for row in rows], [6000, 2000, 1250])
        self.assertTrue(all(row['nomenclature'] == self.pipe for row in rows))
        self.assertTrue(all(row['count'] == 1 and row['warehouses'] == ['Склад А'] for row in rows))
        self.assertEqual(sum(row['total_length_mm'] for row in rows), 9250)
        self.assertNotContains(response, 'Склад Б')

    def test_stock_table_reflects_receipt_and_write_off_in_previously_empty_warehouse(self):
        empty = Warehouse.objects.create(name='Новый склад', code='stock-new', kind=Warehouse.Kind.METAL)
        filters = {'warehouse': empty.pk, 'query': 'Труба'}
        stock_url = reverse('warehouse:metal_stock_table')
        self.assertEqual(self.client.get(stock_url, filters).context['rows'], [])

        received = self.client.post(reverse('warehouse:api:receipt_create'), {
            'nomenclature_id': self.pipe.pk, 'warehouse_id': empty.pk, 'length_mm': 6000,
        }, content_type='application/json')
        self.assertEqual(received.status_code, 200, received.content)
        row, = self.client.get(stock_url, filters).context['rows']
        self.assertEqual((row['length_mm'], row['count']), (6000, 1))

        write_off = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': received.json()['piece']['id'], 'cut_length_mm': 2000,
        }, content_type='application/json')
        self.assertEqual(write_off.status_code, 201, write_off.content)
        row, = self.client.get(stock_url, filters).context['rows']
        self.assertEqual((row['length_mm'], row['count']), (4000, 1))
    def test_warehouse_login_returns_to_requested_page(self):
        self.client.logout()
        self.employee.set_password('warehouse-test-password')
        self.employee.save(update_fields=['password'])
        stock_url = reverse('warehouse:metal_stock')
        login_url = reverse('login')
        response = self.client.get(stock_url, follow=True)
        self.assertRedirects(response, f'{login_url}?next={stock_url}')
        self.assertContains(response, 'Вход в ERP')
        response = self.client.post(login_url, {
            'username': self.employee.username, 'password': 'warehouse-test-password', 'next': stock_url,
        })
        self.assertRedirects(response, stock_url)

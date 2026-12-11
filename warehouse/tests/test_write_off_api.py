"""Тесты DRF-эндпоинта списания металла (POST /api/write-off/)."""

from decimal import Decimal
from django.urls import reverse
from rest_framework.test import APITestCase

from warehouse.models import (
    Warehouse, MetalKind, MaterialType, MaterialMark,
    MetalMovement, MetalNomenclature, MetalPiece, Order,
)
from warehouse.services.receipt import receive_piece

from . import WarehouseAccountMixin


class WriteOffApiTest(WarehouseAccountMixin, APITestCase):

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
        cls.kind_sheet, _ = MetalKind.objects.get_or_create(
            name='Лист',
            defaults={'min_keep_side_mm': 500,
                      'geometry_fields': ['thickness_mm', 'width_mm', 'height_mm']},
        )
        cls.nom_pipe = MetalNomenclature.objects.create(
            kind=cls.kind_pipe, type=cls.type_ss, mark=cls.mark,
            diameter_mm=Decimal('25'), thickness_mm=Decimal('3'),
            arrival_unit='m',
        )
        cls.nom_sheet = MetalNomenclature.objects.create(
            kind=cls.kind_sheet, type=cls.type_ss, mark=cls.mark,
            thickness_mm=Decimal('2'), width_mm=Decimal('1500'),
            height_mm=Decimal('3000'), arrival_unit='m',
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

    def _make_sheet(self, w=1500, h=3000):
        return receive_piece(
            nomenclature=self.nom_sheet, warehouse=self.warehouse,
            dims={'width_mm': w, 'height_mm': h}, user=self.employee,
        )

    # ---------------------------------------------------------------- погонаж
    def test_write_off_pipe_partial(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_length_mm': 2000,
            'order_id': self.order.pk,
            'comment': 'на заказ',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertFalse(data['piece_deleted'])
        self.assertEqual(data['remaining_length_mm'], 4000)
        self.assertEqual(len(data['movements']), 1)
        self.assertEqual(data['movements'][0]['type'], 'write_off')
        self.assertEqual(data['movements'][0]['length_mm'], 2000)

        piece.refresh_from_db()
        self.assertEqual(piece.length_mm, 4000)

    def test_write_off_pipe_whole_piece(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['piece_deleted'])
        self.assertEqual(data['remaining_length_mm'], None)
        self.assertEqual(len(data['movements']), 1)
        self.assertEqual(data['movements'][0]['length_mm'], 6000)
        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())

    # ---------------------------------------------------------------- лист
    def test_write_off_sheet_partial(self):
        piece = self._make_sheet(1500, 3000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_width_mm': 500,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertFalse(data['piece_deleted'])
        self.assertEqual(data['remaining_width_mm'], 1000)
        self.assertEqual(data['remaining_height_mm'], 3000)
        self.assertEqual(len(data['movements']), 1)
        self.assertEqual(data['movements'][0]['type'], 'write_off')

    def test_write_off_sheet_whole(self):
        piece = self._make_sheet(1500, 3000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        data = resp.json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['piece_deleted'])
        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())

    def test_rectangular_sheet_cut_conserves_area(self):
        piece = self._make_sheet(w=1500, h=3000)
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk,
            'cut_width_mm': 500,
            'cut_height_mm': 600,
            'order_id': self.order.pk,
            'comment': 'Отрез из угла',
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        movement = MetalMovement.objects.get(type=MetalMovement.Type.WRITE_OFF)
        self.assertEqual((movement.width_mm, movement.height_mm), (500, 600))
        self.assertEqual(movement.order, self.order)
        self.assertEqual(movement.comment, 'Отрез из угла')
        remainders = MetalPiece.objects.filter(nomenclature=self.nom_sheet, warehouse=self.warehouse)
        self.assertCountEqual(remainders.values_list('width_mm', 'height_mm'), [(1000, 3000), (500, 2400)])

    def test_sheet_write_off_by_remaining_dimensions(self):
        piece = self._make_sheet(w=1500, h=3000)
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk, 'remaining_width_mm': 1000, 'remaining_height_mm': 2400,
            'order_id': self.order.pk,
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        piece.refresh_from_db()
        self.assertEqual((piece.width_mm, piece.height_mm), (1000, 2400))
        self.assertEqual(MetalPiece.objects.filter(nomenclature=self.nom_sheet).count(), 1)
        write_offs = MetalMovement.objects.filter(type=MetalMovement.Type.WRITE_OFF, order=self.order)
        self.assertCountEqual(write_offs.values_list('width_mm', 'height_mm'), [(500, 3000), (1000, 600)])

    def test_sheet_remainder_below_threshold_goes_to_waste(self):
        piece = self._make_sheet(w=1500, h=3000)
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk, 'remaining_width_mm': 400, 'remaining_height_mm': 3000,
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())
        moves = response.json()['movements']
        self.assertCountEqual(
            [(move['type'], move['width_mm'], move['height_mm']) for move in moves],
            [('write_off', 1100, 3000), ('waste', 400, 3000)],
        )

    def test_sheet_remainder_requires_both_dimensions_and_a_real_change(self):
        piece = self._make_sheet(w=1500, h=3000)
        for dimensions in (
            {'remaining_width_mm': 1000},
            {'remaining_width_mm': 1500, 'remaining_height_mm': 3000},
            {'remaining_width_mm': 1600, 'remaining_height_mm': 2400},
        ):
            with self.subTest(dimensions=dimensions):
                response = self.client.post(reverse('warehouse:api:write_off_create'), {
                    'piece_id': piece.pk, **dimensions,
                }, format='json')
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(MetalMovement.objects.filter(type=MetalMovement.Type.WRITE_OFF).exists())

    def test_write_off_whole_piece_without_waste_threshold(self):
        self.kind_pipe.min_keep_length_mm = None
        self.kind_pipe.save(update_fields=['min_keep_length_mm'])
        piece = self._make_pipe()
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk,
        }, format='json')

        self.assertEqual(response.status_code, 201, response.content)
        self.assertFalse(MetalPiece.objects.filter(pk=piece.pk).exists())
        self.assertEqual([move['type'] for move in response.json()['movements']], ['write_off'])

    def test_zero_cut_does_not_write_off_piece(self):
        piece = self._make_pipe()
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk, 'cut_length_mm': 0,
        }, format='json')

        self.assertEqual(response.status_code, 400)
        piece.refresh_from_db()
        self.assertEqual(piece.length_mm, 6000)

    # ---------------------------------------------------------------- валидация
    def test_write_off_uses_session_user_even_when_payload_names_another_author(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_length_mm': 1000,
            'user_ref': 'другой пользователь',
        }, format='json')
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(MetalMovement.objects.get(type=MetalMovement.Type.WRITE_OFF).user_ref, self.employee)

    def test_anonymous_user_cannot_write_off(self):
        piece = self._make_pipe(6000)
        self.client.logout()
        response = self.client.post(reverse('warehouse:api:write_off_create'), {
            'piece_id': piece.pk, 'user_ref': self.employee.username,
        }, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(MetalMovement.objects.filter(type=MetalMovement.Type.WRITE_OFF).exists())

    def test_write_off_cut_exceeds_length(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_length_mm': 7000,
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('cut_length_mm', resp.json())

    def test_write_off_wrong_field_for_sheet(self):
        piece = self._make_sheet()
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_length_mm': 1000,
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('cut_length_mm', resp.json())

    def test_write_off_unknown_piece(self):
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': 999999,
            'cut_length_mm': 1000,
        }, format='json')
        self.assertEqual(resp.status_code, 400)

    def test_write_off_unknown_order(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:write_off_create')
        resp = self.client.post(url, {
            'piece_id': piece.pk,
            'cut_length_mm': 1000,
            'order_id': 999999,
        }, format='json')
        self.assertEqual(resp.status_code, 400)
        self.assertIn('order_id', resp.json())

    # ---------------------------------------------------------------- справочники
    def test_metal_kinds(self):
        url = reverse('warehouse:api:metal_kinds')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        names = [item['name'] for item in resp.json()]
        self.assertIn('Лист', names)
        self.assertIn('Труба', names)

    def test_metal_pieces(self):
        piece = self._make_pipe(6000)
        url = reverse('warehouse:api:metal_pieces')
        resp = self.client.get(url, {'nomenclature': self.nom_pipe.pk})
        self.assertEqual(resp.status_code, 200)
        items = resp.json()
        self.assertTrue(any(i['id'] == piece.pk for i in items))

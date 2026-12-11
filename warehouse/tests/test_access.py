from datetime import date
from io import BytesIO

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from PIL import Image

from custom_user.models import Employment, Position

from warehouse.models import (
    InventorySession, MaterialMark, MetalKind, MetalMovement, MetalNomenclature, MetalPiece,
    Warehouse, WarehouseAccess, WarehouseOperation as Operation,
)
from warehouse.permissions import WarehousePermissions


class WarehouseAccessTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.saw = Warehouse.objects.get(code='saw')
        cls.laser = Warehouse.objects.get(code='laser')
        cls.other = Warehouse.objects.get(code='garage')
        mark = MaterialMark.objects.get(name='AISI 304')
        cls.pipe = MetalNomenclature.objects.create(
            kind=MetalKind.objects.get(name='Труба'), type=mark.material_type, mark=mark,
            diameter_mm=87, thickness_mm=3,
        )
        cls.saw_piece, cls.laser_piece, cls.other_piece = (
            MetalPiece.objects.create(nomenclature=cls.pipe, warehouse=warehouse, length_mm=6000)
            for warehouse in (cls.saw, cls.laser, cls.other)
        )
        cls.accounts = {}
        for username, position_name in (
            ('storekeeper', 'Кладовщик'), ('chief', 'Главный кладовщик'),
            ('saw', 'Оператор пилы'), ('laser', 'Оператор лазера'), ('manager', 'Руководство'),
            ('no-position', None),
        ):
            user = get_user_model().objects.create_user(username)
            employment = Employment.objects.create(user=user, hire_date=date(2026, 1, 1))
            if position_name:
                employment.positions.add(Position.objects.get(name=position_name))
            user.refresh_from_db()
            cls.accounts[username] = user

    def test_global_roles_can_operate_including_inventory(self):
        for role in ('storekeeper', 'chief', 'manager'):
            with self.subTest(role=role):
                access = WarehousePermissions(self.accounts[role])
                for operation in Operation:
                    self.assertCountEqual(access.warehouses(operation), Warehouse.objects.all())

    def test_laser_has_asymmetric_permissions_in_api_and_journal(self):
        user = self.accounts['laser']
        self.client.force_login(user)
        kinds = {'nomenclature': self.pipe.pk}
        url = reverse('warehouse:api:metal_pieces')
        self.assertCountEqual(
            [item['id'] for item in self.client.get(url, kinds).json()], [self.saw_piece.pk, self.laser_piece.pk],
        )
        self.assertEqual(self.client.get(url, {**kinds, 'warehouse': self.other.pk}).status_code, 403)
        self.assertEqual(self.client.get(reverse('warehouse:api:metal_movements'), {'warehouse': self.saw.pk}).status_code, 403)
        self.assertEqual(self.client.get(reverse('warehouse:goods_stock')).status_code, 403)
        self.assertNotContains(self.client.get(reverse('warehouse:index')), 'Принять товар')

        receipt_url = reverse('warehouse:api:receipt_create')
        receipt = {'nomenclature_id': self.pipe.pk, 'length_mm': 6000, 'user': 'manager'}
        for warehouse, expected in ((self.saw, 403), (self.laser, 200)):
            response = self.client.post(receipt_url, {**receipt, 'warehouse_id': warehouse.pk}, content_type='application/json')
            self.assertEqual(response.status_code, expected, response.content)

        write_off_url = reverse('warehouse:api:write_off_create')
        for piece, expected in ((self.other_piece, 403), (self.saw_piece, 201)):
            response = self.client.post(write_off_url, {'piece_id': piece.pk}, content_type='application/json')
            self.assertEqual(response.status_code, expected, response.content)

        self.assertTrue(MetalPiece.objects.filter(pk=self.other_piece.pk).exists())
        self.assertEqual(MetalMovement.objects.get(type='write_off').user_ref, user)
        journal = self.client.get(reverse('warehouse:movements'))
        self.assertEqual([row['movement'].warehouse for row in journal.context['page']], [self.laser])

    def test_inventory_requires_the_opener_even_for_management(self):
        user = self.accounts['laser']
        self.client.force_login(user)
        start = reverse('warehouse:inventory_list')
        self.assertEqual(self.client.post(start, {'warehouse': self.saw.pk, 'responsible': user.pk}).status_code, 403)
        response = self.client.post(start, {'warehouse': self.laser.pk, 'responsible': user.pk})
        session = InventorySession.objects.get(warehouse=self.laser)
        url = reverse('warehouse:inventory_detail', args=[session.pk])
        self.assertRedirects(response, url)
        self.assertEqual(session.opened_by, user)

        self.client.force_login(self.accounts['manager'])
        close = {'action': 'close', 'revision': 0, 'confirm_empty': 'on'}
        self.assertNotContains(self.client.get(url, {'review': 1}), 'Закрыть и обновить остатки')
        self.assertEqual(self.client.post(url, close).status_code, 403)
        self.assertTrue(MetalPiece.objects.filter(pk=self.laser_piece.pk).exists())
        self.client.force_login(user)
        self.assertEqual(self.client.post(url, {'action': 'cancel'}).status_code, 400)
        self.assertRedirects(self.client.post(url, close), url)
        session.refresh_from_db()
        self.assertEqual(session.status, InventorySession.Status.CLOSED)

    def test_saw_scope_and_employee_without_position(self):
        access = WarehousePermissions(self.accounts['saw'])
        for operation in (Operation.RECEIVE_METAL, Operation.WRITE_OFF_METAL, Operation.INVENTORY):
            self.assertEqual(list(access.warehouses(operation)), [self.saw])
        self.client.force_login(self.accounts['no-position'])
        for route in ('index', 'metal_stock', 'inventory_list', 'api:metal_pieces'):
            self.assertEqual(self.client.get(reverse(f'warehouse:{route}')).status_code, 403)

    def test_group_permissions_cannot_be_combined_with_unrelated_scope(self):
        ungranted_position = Position.objects.create(name='Должность без права приёмки')
        WarehouseAccess.objects.create(position=ungranted_position, warehouse=self.saw, operation=Operation.RECEIVE_METAL)
        user = self.accounts['laser']
        user.current_employment.positions.add(ungranted_position)
        access = WarehousePermissions(user)
        self.assertTrue(access.allows(Operation.RECEIVE_METAL, self.laser.pk))
        self.assertFalse(access.allows(Operation.RECEIVE_METAL, self.saw.pk))

    def test_profile_shows_the_signed_in_employee(self):
        url = reverse('profile')
        self.assertRedirects(self.client.get(url), f"{reverse('login')}?next={url}")
        user = self.accounts['laser']
        user.email = 'laser-profile@example.test'
        user.save(update_fields=['email'])
        self.client.force_login(user)
        response = self.client.get(url, {'user': self.accounts['manager'].pk})
        self.assertContains(response, user.email)
        self.assertContains(response, 'Оператор лазера')
        self.assertNotContains(response, 'Доступ к складам')

    def test_profile_uploads_and_replaces_only_the_signed_in_users_avatar(self):
        url = reverse('profile')
        image_url = reverse('profile_avatar')
        self.client.force_login(self.accounts['laser'])
        self.assertContains(self.client.get(url), 'Загрузить аватарку')
        for color in ('red', 'blue'):
            image = BytesIO()
            Image.new('RGB', (20, 10), color).save(image, format='PNG')
            upload = SimpleUploadedFile('avatar.png', image.getvalue(), content_type='image/png')
            self.assertRedirects(self.client.post(url, {'avatar': upload}), url)
            response = self.client.get(image_url)
            self.assertEqual(response['Content-Type'], 'image/jpeg')
            pixel = Image.open(BytesIO(response.content)).getpixel((0, 0))
            self.assertGreater(pixel[0 if color == 'red' else 2], 240)
        self.assertContains(self.client.get(url), 'Обновить аватарку')
        self.assertContains(self.client.get(reverse('dashboard')), f'class="avatar-photo" src="{image_url}"')
        invalid = SimpleUploadedFile('avatar.png', b'invalid', content_type='image/png')
        self.assertEqual(self.client.post(url, {'avatar': invalid}).status_code, 400)
        self.client.force_login(self.accounts['manager'])
        self.assertEqual(self.client.get(image_url).status_code, 404)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'class="avatar-photo"')

    def test_admin_shows_employee_permissions_per_warehouse_and_editable_position_scopes(self):
        admin_user = get_user_model().objects.create_superuser('warehouse-admin')
        self.client.force_login(admin_user)
        user = self.accounts['laser']
        response = self.client.get(reverse('admin:custom_user_user_changelist'), {'q': user.username})
        self.assertContains(response, 'Оператор лазера')
        url = reverse('admin:custom_user_user_effective_permissions', args=[user.pk])
        response = self.client.get(url)
        self.assertContains(response, 'Доступ к складам')
        scopes = dict(response.context['warehouse_scopes'])
        self.assertEqual(scopes[Operation.RECEIVE_METAL.label], [self.laser.name])
        self.assertCountEqual(scopes[Operation.WRITE_OFF_METAL.label], [self.laser.name, self.saw.name])
        self.assertNotIn(Operation.RECEIVE_GOODS.label, scopes)

        position = Position.objects.get(name='Оператор лазера')
        position_url = reverse('admin:custom_user_position_change', args=[position.pk])
        response = self.client.get(position_url)
        self.assertContains(response, 'Доступы должностей к складам')
        inline, = response.context['inline_admin_formsets']
        self.assertEqual(inline.formset.initial_form_count(), 7)

        self.client.force_login(user)
        self.assertEqual(self.client.get(position_url).status_code, 302)

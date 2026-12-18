from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from custom_user.models import Position
from equipment.models import Equipment, EquipmentVersion
from equipment.permissions import CHIEF_DESIGNER, DEPUTY_PRODUCTION_HEAD, DESIGNER, PRODUCTION_HEAD
from equipment.tests.access_fixtures import create_position, hire
from orders.models import AreaPosition, OrderMember, ProductionOrder, TaskAssignment
from orders.services import (
    authorize_tasks, create_order, inspection_checklist, order_readiness, record_result, release_order,
    save_checklist_item, start_task,
)
from warehouse.models import GoodsMovement, GoodsPiece, Order, Warehouse

from .test_access import employee, marked_position
from .test_services import setup_data


class OrderViewsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        setup_data(cls)
        for name, role in (('head', PRODUCTION_HEAD), ('deputy', DEPUTY_PRODUCTION_HEAD),
                           ('chief', CHIEF_DESIGNER), ('designer', DESIGNER)):
            setattr(cls, name, employee(role, create_position(role)))
        cls.inspector = employee('quality', marked_position('Инспектор 7.1', 'order_role_inspector'))
        cls.keeper = employee('warehouse', marked_position('Кладовщик 7.1', 'order_role_storekeeper'))
        cls.outsider = employee('outsider', Position.objects.create(name='Сторонняя должность'))
        turner = Position.objects.create(name='Токарь 7.1')
        AreaPosition.objects.create(area=cls.area, position=turner)
        hire(cls.worker, turner)
        Equipment.objects.filter(pk=cls.equipment.pk).update(responsible_designer=cls.designer)
        cls.shipping = timezone.localdate() - timedelta(days=1)
        cls.order = create_order(actor=cls.director, number='Заказ-А', equipment_id=cls.equipment.pk,
                                 purpose='customer', customer='Закрытый заказчик',
                                 planned_shipping=cls.shipping, notes='Закрытое примечание')
        other = Equipment.objects.create(name='Другая модель', category=cls.equipment.category, created_by=cls.director)
        cls.other_version = EquipmentVersion.objects.create(equipment=other, status='approved', created_by=cls.director)
        cls.other = create_order(actor=cls.technical, number='Заказ-Б', equipment_id=other.pk, purpose='stock')
        cls.member = OrderMember.objects.create(order=cls.order, user=cls.worker)
        cls.own_task = cls.order.tasks.get(assembly__source_id=cls.child.pk)
        TaskAssignment.objects.create(task=cls.own_task, member=cls.member)
        cls.child_position = cls.order.positions.get(kind='assembly', source_id=cls.child.pk)

    def url(self, name='detail', order=None):
        return reverse(f'orders:{name}', args=[(order or self.order).pk])

    def get_section(self, section, **params):
        return self.client.get(self.url(), {'section': section, **params}, headers={'X-Orders-Fragment': 'section'})

    def create_data(self, **changes):
        return {'number': 'Новый-71', 'equipment': self.equipment.pk, 'purpose': 'stock', **changes}

    def test_catalog_scope_navigation_and_direct_access(self):
        url = reverse('orders:catalog')
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'title="Производственные заказы"')
        self.client.force_login(self.worker)
        response = self.client.get(url)
        self.assertContains(response, 'title="Производственные заказы" aria-current="true"')
        self.assertContains(response, 'Заказ-А')
        self.assertNotContains(response, 'Заказ-Б')
        self.assertEqual(self.client.get(self.url(order=self.other)).status_code, 404)
        self.assertEqual(self.client.get(self.url('edit', self.other)).status_code, 403)

    def test_search_filter_sort_and_pagination(self):
        self.client.force_login(self.director)
        url = reverse('orders:catalog')
        fragment = {'X-Orders-Fragment': 'catalog'}
        with patch('orders.views.PAGE_SIZE', 1):
            response = self.client.get(url, {'sort': 'number', 'page': 2}, headers=fragment)
        self.assertTemplateUsed(response, 'orders/_catalog_content.html')
        self.assertEqual([row['order'] for row in response.context['rows']], [self.other])
        self.assertContains(response, 'Страница 2 из 2')
        self.assertContains(response, 'sort=number')
        self.assertEqual(response.context['indicators'][-1][:2], ('Просрочено', 1))
        cases = (
            ({'q': 'зАКаз-а'}, [self.order]),
            ({'q': 'Закрытый заказчик'}, [self.order]),
            ({'q': '.*'}, []),
            ({'status': 'production'}, []),
            ({'status': 'preparation', 'purpose': 'customer', 'equipment': self.equipment.pk}, [self.order]),
            ({'status': 'wrong'}, []),
        )
        for filters, expected in cases:
            with self.subTest(filters=filters):
                response = self.client.get(url, filters, headers=fragment)
                self.assertEqual([row['order'] for row in response.context['rows']], expected)

    def test_create_uses_active_version_and_rejects_duplicate(self):
        self.client.force_login(self.technical)
        url = reverse('orders:create')
        fragment = {'X-Orders-Fragment': 'command'}
        response = self.client.get(url, headers=fragment)
        self.assertContains(response, 'order-approved-versions')
        self.assertContains(response, 'Модель')
        data = self.create_data()
        response = self.client.post(url, data, headers=fragment)
        order = ProductionOrder.objects.get(warehouse_order__number=data['number'])
        self.assertEqual(response.json()['url'], self.url(order=order))
        self.assertEqual(order.version, self.version)
        self.assertEqual(order.positions.count(), 6)
        self.assertEqual(order.tasks.count(), 2)
        response = self.client.post(url, data, headers=fragment)
        self.assertContains(response, 'Заказ с таким номером уже существует.', status_code=409)
        self.assertEqual(Order.objects.filter(number=data['number']).count(), 1)

    def test_invalid_create_and_csrf(self):
        self.client.force_login(self.director)
        url = reverse('orders:create')
        draft = EquipmentVersion.objects.create(equipment=self.equipment, number='2.0', status='draft',
                                                created_by=self.director)
        for changes in ({'purpose': 'customer'}, {'version': draft.pk}, {'version': self.other_version.pk},
                        {'status': 'production'}, {'planned_shipping': 'сломано'}, {'number': ''}):
            response = self.client.post(url, self.create_data(**changes))
            self.assertEqual(response.status_code, 422, changes)
            self.assertTrue(response.context['form'].errors)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.director)
        self.assertEqual(client.post(url, self.create_data()).status_code, 403)
        client.get(url)
        token = client.cookies['csrftoken'].value
        self.assertEqual(client.post(url, self.create_data(csrfmiddlewaretoken=token)).status_code, 302)

    def test_detail_structure_and_work_quantities(self):
        self.client.force_login(self.director)
        response = self.client.get(self.url())
        self.assertContains(response, 'Закрытый заказчик')
        self.assertContains(response, 'Основные операции')
        self.assertContains(response, 'Готовность к ОТК не подтверждена')
        percent = order_readiness(actor=self.director, order_id=self.order.pk).equipment.operation_percent
        response = self.client.get(reverse('orders:catalog'))
        self.assertEqual(next(row['progress'] for row in response.context['rows'] if row['order'] == self.order), percent)
        response = self.get_section('structure', position=self.child_position.pk)
        self.assertContains(response, 'Подузел')
        self.assertContains(response, 'Деталь')
        self.assertContains(response, '24')
        part = self.child_position.children.get(kind='part')
        response = self.get_section('structure', position=part.pk)
        self.assertContains(response, 'Операции позиции')
        self.assertContains(response, 'Участок при утверждении')
        self.assertContains(response, '350')
        self.assertContains(response, '<td>0</td>', html=True)
        foreign = self.client.get(self.url(order=self.other), {'section': 'structure', 'position': part.pk})
        self.assertEqual(foreign.status_code, 404)

    def test_catalog_real_progress_and_fixed_query_count(self):
        order = release_order(actor=self.director, order_id=self.order.pk, expected_revision=1)
        order = authorize_tasks(actor=self.head, order_id=order.pk, expected_revision=order.revision,
                                task_ids=[self.own_task.pk], permission='allowed')
        today = timezone.localdate()
        monday = today + timedelta(days=7 - today.weekday())
        start = datetime.combine(monday, time(8), timezone.get_default_timezone())
        with patch('django.utils.timezone.now', return_value=start):
            order = start_task(actor=self.worker, order_id=order.pk, expected_revision=order.revision,
                               task_id=self.own_task.pk)
            record_result(actor=self.worker, order_id=order.pk, expected_revision=order.revision,
                          task_id=self.own_task.pk, item_id=self.own_task.items.get().pk, quantity=13)
        self.client.force_login(self.director)
        url = reverse('orders:catalog')
        headers = {'X-Orders-Fragment': 'catalog'}
        with CaptureQueriesContext(connection) as single:
            response = self.client.get(url, {'status': 'production'}, headers=headers)
        self.assertEqual(response.context['rows'][0]['progress'], Decimal('50.00'))
        for index in range(4):
            create_order(actor=self.director, number=f'Доп-{index}', equipment_id=self.equipment.pk, purpose='stock')
        with CaptureQueriesContext(connection) as multiple:
            response = self.client.get(url, headers=headers)
        self.assertEqual(len(response.context['rows']), 6)
        self.assertEqual(len(single), len(multiple))

    def test_photo_is_scoped_to_visible_order(self):
        Equipment.objects.filter(pk=self.equipment.pk).update(photo='equipment/photos/test.webp')
        self.client.force_login(self.worker)
        response = self.client.get(reverse('orders:catalog'))
        url = reverse('orders:photo', args=[self.order.pk, 'thumbnail'])
        self.assertContains(response, url)
        with patch.object(Equipment._meta.get_field('photo').storage, 'open', return_value=BytesIO(b'photo')):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers['Content-Type'], 'image/webp')
            self.assertIn('private', response.headers['Cache-Control'])
            self.assertEqual(b''.join(response.streaming_content), b'photo')
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_materials_use_actual_stock_and_scope(self):
        warehouse = Warehouse.objects.create(name='Склад тестов 7.1', code='stage71', kind='mixed')
        GoodsPiece.objects.create(nomenclature=self.goods, warehouse=warehouse, length_mm=3000)
        GoodsMovement.objects.create(type='write_off', nomenclature=self.goods, length_mm=1500,
                                     warehouse=warehouse, order=self.order.warehouse_order, user_ref=self.director)
        self.client.force_login(self.director)
        response = self.get_section('materials')
        self.assertContains(response, 'Дефицит')
        self.assertContains(response, 'Нет связи со складом')
        self.assertContains(response, 'Явное распределение')
        row = next(row for row, _ in response.context['page'] if row.nomenclature_id == self.goods.pk)
        self.assertEqual((row.required, row.actual, row.stock, row.remaining, row.deficit),
                         (Decimal('15.9'), Decimal('1.5'), 3, Decimal('14.4'), Decimal('11.4')))
        self.client.force_login(self.worker)
        response = self.get_section('materials')
        self.assertNotContains(response, 'Списано всего')
        self.assertNotContains(response, 'Явное распределение')
        self.client.force_login(self.keeper)
        response = self.get_section('materials')
        self.assertContains(response, 'Данные в пределах доступа к складам')
        self.assertNotContains(response, 'Перерасход')

    def test_edit_release_convert_and_history(self):
        self.client.force_login(self.director)
        headers = {'X-Orders-Fragment': 'command'}
        response = self.client.get(self.url('release'), headers=headers)
        self.assertContains(response, 'Разрешить производство заказа')
        payload = {'revision': 1, 'planned_shipping': self.shipping.isoformat(), 'customer': 'Новый заказчик'}
        self.assertEqual(self.client.post(self.url('edit'), {**payload, 'status': 'released'}).status_code, 422)
        self.assertEqual(self.client.post(self.url('edit'), payload, headers=headers).status_code, 200)
        self.assertEqual(self.client.post(self.url('edit'), payload, headers=headers).status_code, 409)
        self.assertEqual(self.client.post(self.url('release'), {'revision': 2}, headers=headers).status_code, 200)
        self.assertEqual(self.client.post(self.url('release'), {'revision': 2}).status_code, 403)
        self.assertEqual(self.client.post(self.url('convert_to_stock'), {'revision': 3}).status_code, 422)
        self.assertEqual(self.client.post(self.url('convert_to_stock'), {'revision': 3, 'reason': 'Отказ клиента'}).status_code, 302)
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.order.purpose, self.order.customer), ('released', 'stock', ''))
        response = self.get_section('history')
        self.assertContains(response, 'Отказ клиента')
        self.assertContains(response, 'Закрытый заказчик')
        self.assertContains(response, 'Новый заказчик')

    def test_sections_and_commands_by_role(self):
        management = {'structure', 'tasks', 'materials', 'team', 'planning'}
        cases = (
            (self.director, management | {'inspection'}, True), (self.technical, management, True),
            (self.head, management | {'inspection'}, False), (self.deputy, management | {'inspection'}, False),
            (self.chief, {'structure'}, False), (self.designer, {'structure'}, False),
            (self.inspector, {'structure', 'inspection'}, False), (self.keeper, {'materials'}, False),
            (self.worker, {'structure', 'tasks', 'materials'}, False),
        )
        for user, allowed, can_edit in cases:
            with self.subTest(user=user):
                self.client.force_login(user)
                for section in management | {'inspection', 'overview', 'history'}:
                    allowed_section = section in allowed | {'overview', 'history'}
                    self.assertEqual(self.get_section(section).status_code, 200 if allowed_section else 403, section)
                for command in ('edit', 'release', 'convert_to_stock'):
                    self.assertEqual(self.client.get(self.url(command)).status_code, 200 if can_edit else 403)
                    if not can_edit:
                        self.assertEqual(self.client.post(self.url(command), {'revision': 1}).status_code, 403)
                self.assertEqual(self.client.post(reverse('orders:create'), {}).status_code, 422 if can_edit else 403)
        self.client.force_login(self.worker)
        response = self.get_section('tasks')
        self.assertEqual(list(response.context['page']), [self.own_task])
        self.assertEqual(self.client.post(self.url(), {'status': 'shipped'}).status_code, 405)
        self.client.force_login(self.designer)
        self.assertEqual(self.client.get(self.url(order=self.other)).status_code, 404)
        photo = reverse('orders:photo', args=[self.other.pk, 'full'])
        self.assertEqual(self.client.get(photo).status_code, 404)

    def test_confidential_fields_are_absent_from_responses(self):
        url = reverse('orders:catalog')
        release_order(actor=self.director, order_id=self.order.pk, expected_revision=1)
        for user in (self.worker, self.designer, self.chief):
            self.client.force_login(user)
            for response in (self.client.get(url), self.client.get(self.url()), self.get_section('history')):
                self.assertNotContains(response, 'Закрытый заказчик')
                self.assertNotContains(response, 'Закрытое примечание')
                self.assertNotContains(response, self.shipping.strftime('%d.%m.%Y'))
            result = self.client.get(url, {'q': 'Закрытый заказчик'}, headers={'X-Orders-Fragment': 'catalog'})
            self.assertFalse(result.context['rows'])
            self.assertNotContains(result, 'Просрочено')
        for user in (self.inspector, self.keeper, self.head):
            self.client.force_login(user)
            self.assertContains(self.get_section('history'), 'Закрытый заказчик')
            self.assertNotContains(self.get_section('history'), 'Закрытое примечание')

    def test_checklist_editors(self):
        for user in (self.director, self.technical, self.inspector):
            item = save_checklist_item(actor=user, text=f'Проверка {user.username}')
            self.assertTrue(inspection_checklist(actor=user).filter(pk=item.pk).exists())
        for user in (self.head, self.deputy, self.keeper, self.designer, self.worker, self.outsider):
            with self.assertRaises(PermissionDenied):
                save_checklist_item(actor=user, text='Запрещённый пункт')

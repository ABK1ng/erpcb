from datetime import timedelta
from io import StringIO

from django.core.management import call_command
from django.db.models import Sum
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from custom_user.models import User
from equipment.models import EquipmentVersion
from notifications.models import Notification
from orders.management.demo_production import STATES
from orders.management.demo_reference import MARK
from orders.models import ExternalProcessing, ProductionOrder, ReworkDetail, WorkInterval
from orders.services import OrderAccess, order_readiness
from project_chats.models import Message
from warehouse.models import FinishedEquipment, GoodsMovement, GoodsPiece, InventorySession, MetalMovement, MetalPiece


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DemoSeedTests(TestCase):
    def test_full_seed_and_repeat(self):
        existing = User.objects.create_superuser('existing', password='existing-test-secret')
        original = User.objects.values().get(pk=existing.pk)
        output = StringIO()
        call_command('seed_demo_data', stdout=output, verbosity=0)
        password = output.getvalue().split('Пароль новых аккаунтов: ')[1].strip()
        twice = StringIO()
        call_command('seed_demo_data', stdout=twice, verbosity=0)
        self.assertEqual(twice.getvalue().strip(), 'Новые записи не потребовались.')
        self.assertEqual(User.objects.values().get(pk=existing.pk), original)
        self.assertEqual(EquipmentVersion.objects.filter(status='approved').count(), 4)
        orders = ProductionOrder.objects.order_by('warehouse_order__number')
        self.assertEqual(tuple(orders.values_list('status', flat=True)), STATES)
        self.assertGreaterEqual((orders.last().created_at - orders.first().created_at).days, 85)
        self.assertEqual(ReworkDetail.objects.count(), 10)
        self.assertEqual(ExternalProcessing.objects.count(), 8)
        self.assertEqual(FinishedEquipment.objects.count(), 8)
        self.assertEqual(Message.objects.count(), 150)
        self.assertTrue(85 <= Notification.objects.count() <= 105)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

        goods = GoodsMovement.objects.filter(comment__startswith=MARK)
        metal = MetalMovement.objects.filter(comment__startswith=MARK)
        inventory = InventorySession.objects.get(status='closed')
        self.assertEqual(GoodsMovement.objects.count() + MetalMovement.objects.count(), 300)
        self.assertEqual(inventory.warehouse.goods_pieces.aggregate(total=Sum('quantity'))['total'], 20)
        self.assertEqual(inventory.warehouse.metal_pieces.aggregate(total=Sum('length_mm'))['total'], 6000)
        self.assertGreaterEqual(metal.values('nomenclature_id').distinct().count(), 30)
        for moves, stock, field in ((goods, GoodsPiece.objects, 'quantity'), (metal, MetalPiece.objects, 'length_mm')):
            for item in moves.values_list('nomenclature_id', 'warehouse_id').distinct():
                keys = dict(nomenclature_id=item[0], warehouse_id=item[1])
                receipts = moves.filter(**keys, type='receipt').aggregate(total=Sum(field))['total'] or 0
                issues = moves.filter(**keys, type='write_off').aggregate(total=Sum(field))['total'] or 0
                self.assertEqual(stock.filter(**keys).aggregate(total=Sum(field))['total'], receipts - issues)

        for order in orders.filter(status__in=('inspection', 'accepted', 'stored', 'shipped')):
            readiness = order_readiness(actor=existing, order_id=order.pk)
            self.assertEqual(readiness.equipment.operation_percent, 100)
            self.assertEqual(readiness.equipment.open_reworks, 0)

        for user in User.objects.filter(username__startswith='demo_'):
            with self.subTest(user=user.username):
                self.assertTrue(self.client.login(username=user.username, password=password))
                access = OrderAccess.for_user(user)
                for route in ('profile', 'project_chats:index', 'notifications:inbox'):
                    self.assertEqual(self.client.get(reverse(route)).status_code, 200, route)
                for route in ('orders:catalog', 'orders:calendar'):
                    expected = 403 if user.username == 'demo_management' else 200
                    self.assertEqual(self.client.get(reverse(route)).status_code, expected, route)
                management = user.username in {'demo_admin', 'demo_gd', 'demo_td', 'demo_np', 'demo_znp'}
                self.assertEqual(access.allows('analytics'), management)
                if user.username == 'demo_management':
                    route = 'warehouse:index'
                elif user.username.startswith('demo_warehouse_'):
                    route = 'warehouse:finished'
                elif user.username.startswith('demo_otk_'):
                    route = 'orders:inspection_queue'
                elif access.can_view_workspace():
                    route = 'orders:workspace'
                else:
                    route = 'equipment:catalog'
                self.assertEqual(self.client.get(reverse(route)).status_code, 200, route)
                self.client.logout()

        self.client.force_login(existing)
        day = timezone.localdate()
        period = dict(first=(day - timedelta(days=91)).isoformat(), last=day.isoformat())
        dashboard = self.client.get(reverse('orders:production_data'), {'period': 'custom', **period})
        self.assertEqual(dashboard.status_code, 200, dashboard.content)
        seconds = sum((end - start).total_seconds() for start, end in WorkInterval.objects.values_list('start', 'end'))
        self.assertGreater(seconds, 0)
        self.assertEqual(dashboard.json()['time']['seconds'], seconds)
        gantt = self.client.get(reverse('orders:calendar'), {'mode': 'gantt', **period})
        self.assertContains(gantt, 'DEMO-001')
        otk = self.client.get(reverse('orders:inspection_queue'))
        self.assertContains(otk, 'DEMO-011')
        finished = self.client.get(reverse('warehouse:finished'))
        self.assertContains(finished, 'DEMO-008')
        self.assertContains(self.client.get(reverse('warehouse:inventory_list')), inventory.warehouse.name)

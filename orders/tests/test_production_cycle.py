from datetime import datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import PermissionDenied
from django.test import TestCase
from django.urls import reverse
from openpyxl import load_workbook

from custom_user.models import Position
from equipment.models import EquipmentCategory, ProductionArea
from equipment.permissions import (
    CHIEF_DESIGNER, DESIGNER, MANAGING_DIRECTOR, PRODUCTION_HEAD, TECHNICAL_DIRECTOR,
)
from equipment.services import assembly, lifecycle, operations, parts
from equipment.services.equipment import create_equipment
from equipment.tests.access_fixtures import create_position
from notifications.models import Notification
from notifications.services import visible_notifications
from orders.models import AreaPosition, ExternalProcessing, ProductionOrder, Requirement, WorkInterval
from orders.services import (
    add_members, allocate_component, assign_tasks, assign_weekend, authorize_tasks,
    confirm_inspection_remark, correct_result, create_order, create_rework, finish_inspection,
    generate_order_work, order_materials, order_readiness, pause_task, plan_external,
    record_inspection_result, record_result, release_order, resume_task, return_external, send_external,
    start_inspection, start_overtime, start_task, submit_inspection, time_totals,
)
from orders.services.exceptions import OrderConflict, OrderServiceError
from warehouse.models import (
    FinishedEquipment, GoodsKind, GoodsMovement, GoodsNomenclature, GoodsPiece, StorageLocation,
    Warehouse, WarehouseAccess, WarehouseOperation,
)
from warehouse.services.finished_equipment import (
    move_finished_equipment, receive_finished_equipment, ship_finished_equipment,
)
from warehouse.services.goods import receive_goods, write_off_goods

from .test_access import employee, marked_position


class ProductionCycleTests(TestCase):
    def setUp(self):
        self.monday = datetime(2035, 1, 1, 7, tzinfo=ZoneInfo('Europe/Moscow'))
        self.now = self.monday
        self.enterContext(patch('django.utils.timezone.now', side_effect=lambda: self.now))
        self.director = employee('director-cycle', create_position(MANAGING_DIRECTOR))
        self.technical = employee('technical-cycle', create_position(TECHNICAL_DIRECTOR))
        self.head = employee('head-cycle', create_position(PRODUCTION_HEAD))
        self.designer = employee('designer-cycle', create_position(DESIGNER))
        self.chief = employee('chief-cycle', create_position(CHIEF_DESIGNER))
        self.inspector = employee('inspector-cycle', marked_position('Контролёр ОТК', 'order_role_inspector'))
        store = marked_position('Кладовщик цикла', 'order_role_storekeeper')
        self.keeper = employee('keeper-cycle', store)
        self.outsider = employee('outsider-cycle', Position.objects.create(name='Упаковщик'))

        laser = ProductionArea.objects.get(code='laser_cutting')
        turning = ProductionArea.objects.get(code='turning')
        fitting = ProductionArea.objects.get(code='fitting')
        operator = Position.objects.create(name='Оператор лазера цикла')
        assistant = Position.objects.create(name='Помощник оператора')
        fitter = Position.objects.create(name='Слесарь цикла')
        for position, area in ((operator, laser), (assistant, laser), (fitter, turning), (fitter, fitting)):
            AreaPosition.objects.create(position=position, area=area)
        self.one = employee('operator-cycle', operator)
        self.two = employee('assistant-cycle', assistant)
        self.fitter = employee('fitter-cycle', fitter)

        self.profile = GoodsNomenclature.objects.create(
            name='Полоса нержавеющая', kind=GoodsKind.objects.create(name='Полосы цикла', unit='m'),
        )
        self.bearing = GoodsNomenclature.objects.create(
            name='Подшипник 6204', kind=GoodsKind.objects.create(name='Подшипники цикла', unit='pcs'),
        )
        self.warehouse = Warehouse.objects.create(name='Склад опытного участка', code='CYCLE', kind='mixed',
                                                  has_locations=True)
        self.inbound = StorageLocation.objects.create(warehouse=self.warehouse, location_type='rack', code='A01')
        self.shipping = StorageLocation.objects.create(warehouse=self.warehouse, location_type='rack', code='B02')
        allowed = [WarehouseOperation.RECEIVE_GOODS, WarehouseOperation.VIEW_GOODS, WarehouseOperation.WRITE_OFF_GOODS]
        store.group.permissions.add(*Permission.objects.filter(content_type__app_label='warehouse', codename__in=allowed))
        for operation in allowed:
            WarehouseAccess.objects.create(position=store, warehouse=self.warehouse, operation=operation)

        category = EquipmentCategory.objects.create(name='Транспортное оборудование')
        self.version = create_equipment(name='Рольганг РГ-1200', category_id=category.pk, actor=self.designer)
        frame = self.compose(assembly.add_assembly, name='Несущая рама', drawing_number='РГ.01')
        self.support = self.compose(assembly.add_assembly, name='Опора ролика', parent_id=frame.pk, quantity=2)
        self.block = self.compose(assembly.add_assembly, name='Подшипниковый блок', parent_id=self.support.pk)
        self.drive = self.compose(assembly.add_assembly, name='Приводной модуль', drawing_number='РГ.02')
        for node, area, name, drawing, count, rate, description in (
            (self.support, laser, 'Косынка', 'РГ.01.01', 2, '0.500', 'Лазерный раскрой'),
            (self.block, turning, 'Втулка', 'РГ.01.02', 1, '0.250', 'Точение посадочного места'),
            (self.drive, fitting, 'Кронштейн привода', 'РГ.02.01', 1, '1.000', 'Подгонка кронштейна'),
        ):
            part = self.compose(parts.add_part, assembly_unit_id=node.pk, name=name, drawing_number=drawing,
                                quantity=count, goods_nomenclature_id=self.profile.pk,
                                material_consumption=Decimal(rate), consumption_unit='m')
            self.compose(operations.add_operation, part_id=part.pk, area_id=area.pk, work_description=description)
        for node, count in ((self.block, 1), (self.drive, 2)):
            self.compose(parts.add_component, assembly_unit_id=node.pk, goods_nomenclature_id=self.bearing.pk, quantity=count)

    def compose(self, command, actor=None, **kwargs):
        self.version.refresh_from_db()
        return command(actor=actor or self.designer, version_id=self.version.pk,
                       expected_revision=self.version.revision, **kwargs)

    def at(self, hour, minute=0, *, days=0):
        self.now = self.monday.replace(hour=hour, minute=minute) + timedelta(days=days)

    def call(self, command, actor, **kwargs):
        self.order = command(actor=actor, order_id=self.order.pk, expected_revision=self.order.revision, **kwargs)

    def url(self, name):
        return reverse(f'orders:{name}', args=[self.order.pk])

    def chat_url(self, name):
        return reverse(f'project_chats:{name}', args=[self.order.chat_id])

    def materials(self):
        return {row.nomenclature_id: row for row in order_materials(actor=self.head, order_id=self.order.pk)}

    def readiness(self):
        return order_readiness(actor=self.head, order_id=self.order.pk)

    def report(self, actor, task, quantity, **kwargs):
        self.call(record_result, actor, task_id=task.pk, item_id=task.items.get().pk, quantity=quantity, **kwargs)

    def assertTime(self, *, regular=0, overtime=0, weekend=0, **scope):
        self.assertEqual(time_totals(actor=self.head, order_id=self.order.pk, **scope), {
            kind: timedelta(minutes=value)
            for kind, value in (('regular', regular), ('overtime', overtime), ('weekend', weekend))
        })

    def prepare_order(self):
        self.assertEqual(self.version.status, 'draft')
        submitted = self.compose(lifecycle.submit_for_approval)
        self.assertEqual((submitted.status, submitted.submitted_by), ('pending', self.designer))
        approved = self.compose(lifecycle.approve_version, self.chief)
        self.assertEqual((approved.status, approved.approved_by), ('approved', self.chief))
        self.assertEqual(approved.equipment.approved_version, approved)
        self.order = create_order(actor=self.technical, number='РГ-1200/01', equipment_id=approved.equipment_id,
                                  purpose='customer', customer='Синтетический заказчик РГ',
                                  planned_shipping=self.now.date() + timedelta(days=10))
        self.assertEqual((self.order.status, self.order.version_id), ('preparation', approved.pk))
        self.assertEqual(self.order.warehouse_order.number, 'РГ-1200/01')
        self.assertEqual(self.order.equipment_name, approved.equipment_name_snapshot)
        self.assertEqual(self.order.positions.count(), 9)
        support = self.order.positions.get(name='Опора ролика')
        block = self.order.positions.get(name='Подшипниковый блок')
        self.assertEqual(block.parent, support)
        self.assertEqual(support.parent.name, 'Несущая рама')
        self.assertEqual(self.order.positions.get(drawing_number='РГ.01.01').parent, support)
        self.assertEqual(self.order.positions.get(drawing_number='РГ.01.01').requirement.quantity, Decimal('2'))
        self.assertCountEqual(self.order.tasks.values_list('assembly__name', 'area__code', 'items__planned_quantity'), [
            ('Опора ролика', 'laser_cutting', 4), ('Подшипниковый блок', 'turning', 2),
            ('Приводной модуль', 'fitting', 1),
        ])
        self.assertCountEqual(self.order.members.values_list('user_id', 'automatic'),
                              [(self.one.pk, True), (self.two.pk, True)])
        self.assertEqual(self.order.tasks.filter(assignments__isnull=False).count(), 0)
        tasks = list(self.order.tasks.values_list('pk', flat=True))
        chat = self.order.chat
        self.assertIn('РГ-1200/01', chat.title)
        self.assertCountEqual(chat.members.all(), [
            self.director, self.technical, self.head, self.designer, self.one, self.two,
        ])
        self.call(generate_order_work, self.head)
        self.assertCountEqual(self.order.tasks.values_list('pk', flat=True), tasks)
        self.assertEqual(self.order.members.count(), 2)
        self.assertEqual(self.order.chat_id, chat.pk)

        self.client.force_login(self.one)
        self.assertNotContains(self.client.get(self.url('detail')), self.order.customer)
        self.assertEqual(self.client.get(self.url('detail'), {'section': 'time'}).status_code, 403)
        self.client.force_login(self.designer)
        self.assertNotContains(self.client.get(self.url('detail')), self.order.customer)
        self.client.force_login(self.outsider)
        self.assertEqual(self.client.get(self.url('detail')).status_code, 404)
        self.assertEqual(self.client.get(self.chat_url('feed')).status_code, 404)
        self.client.force_login(self.head)
        self.assertEqual(self.client.post(self.chat_url('detail'), {'body': 'Проверить размеры опоры'},
                                          HTTP_ACCEPT='application/json').status_code, 201)
        self.client.force_login(self.fitter)
        self.assertEqual(self.client.get(self.chat_url('feed')).status_code, 404)
        self.call(add_members, self.head, user_ids=[self.fitter.pk])
        self.assertFalse(self.order.members.get(user=self.fitter).automatic)
        self.assertTrue(chat.members.filter(pk=self.fitter.pk).exists())
        self.assertContains(self.client.get(self.chat_url('feed')), 'Проверить размеры опоры')
        return self.order.tasks.get(area__code='laser_cutting')

    def supply(self):
        for goods, quantity, length, required in (
            (self.profile, None, 6000, Decimal('3.5')), (self.bearing, Decimal('6'), None, Decimal('4')),
        ):
            row = self.materials()[goods.pk]
            self.assertEqual((row.required, row.stock, row.deficit, row.actual), (required, 0, required, 0))
            receive_goods(nomenclature=goods, warehouse=self.warehouse, storage_location=None,
                          quantity=quantity, length_mm=length, user_ref=self.keeper, order=None, comment='Входной запас')
            row = self.materials()[goods.pk]
            self.assertEqual((row.stock, row.deficit), (6, 0))

    def laser_work(self, task):
        self.call(release_order, self.director)
        self.assertEqual((self.order.status, self.order.released_by), ('released', self.director))
        self.call(assign_tasks, self.head, task_ids=task.pk,
                  member_ids=list(self.order.members.filter(user__in=[self.one, self.two]).values_list('pk', flat=True)))
        self.assertCountEqual(task.assignments.values_list('member__user_id', flat=True), [self.one.pk, self.two.pk])
        with self.assertRaises(PermissionDenied):
            self.call(start_task, self.one, task_id=task.pk)
        self.assertFalse(WorkInterval.objects.exists())
        self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
        task.refresh_from_db()
        self.assertEqual(task.permission, 'allowed')
        self.at(8)
        self.call(start_task, self.one, task_id=task.pk)
        self.assertEqual((self.order.status, self.order.started_at), ('production', self.now))
        self.at(8, 10)
        self.call(start_task, self.two, task_id=task.pk)
        self.at(8, 40)
        joint = uuid4()
        self.report(self.one, task, 1, joint_id=joint)
        with self.assertRaises(OrderConflict):
            self.report(self.two, task, 1, joint_id=str(joint))
        item = task.items.get()
        result = item.results.get()
        self.assertEqual((item.completed_quantity, result.quantity), (1, 1))
        with self.assertRaises(PermissionDenied):
            self.call(correct_result, self.two, result_id=result.pk, quantity=0, reason='Чужая сдача')
        self.assertFalse(result.corrections.exists())
        progress = self.readiness()
        self.assertEqual((progress.equipment.completed_operations, progress.equipment.planned_operations), (1, 7))
        self.assertEqual(progress.positions[task.assembly_id].operation_percent, Decimal('16.67'))
        self.assertFalse(GoodsMovement.objects.filter(order=self.order.warehouse_order).exists())

        self.at(8, 50)
        self.call(pause_task, self.two, task_id=task.pk)
        self.at(9)
        self.call(pause_task, self.one, task_id=task.pk)
        self.assertTime(user_id=self.one.pk, regular=50)
        self.assertTime(user_id=self.two.pk, regular=30)
        self.at(16)
        shift = start_overtime(actor=self.one, end=time(18))
        self.assertEqual(shift.user_id, self.one.pk)
        self.call(resume_task, self.one, task_id=task.pk)
        self.at(17)
        self.report(self.one, task, 1)
        self.call(pause_task, self.one, task_id=task.pk)
        self.assertTime(task_id=task.pk, regular=80, overtime=60)
        self.call(assign_weekend, self.head, day=self.monday.date() + timedelta(days=5), start=time(8), end=time(12),
                  user_ids=[self.one.pk], task_ids=[task.pk])
        self.at(8, days=5)
        with self.assertRaises(PermissionDenied):
            self.call(resume_task, self.two, task_id=task.pk)
        self.call(resume_task, self.one, task_id=task.pk)
        self.at(9, days=5)
        self.report(self.one, task, 2)
        task.refresh_from_db()
        item = task.items.get()
        self.assertEqual((task.status, item.completed_quantity), ('completed', 4))
        self.assertCountEqual(item.results.values_list('quantity', flat=True), [1, 1, 2])
        self.assertTime(task_id=task.pk, regular=80, overtime=60, weekend=50)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

    def complete_production(self):
        self.at(7, days=7)
        for goods, quantity, length in ((self.profile, None, 4000), (self.bearing, Decimal('4'), None)):
            movement = write_off_goods(piece_id=GoodsPiece.objects.get(nomenclature=goods).pk, quantity=quantity,
                                       length_mm=length, user_ref=self.keeper, order=self.order.warehouse_order,
                                       comment='Комплектование РГ')
        rows = self.materials()
        self.assertEqual((rows[self.profile.pk].actual, rows[self.profile.pk].overrun, rows[self.profile.pk].stock),
                         (4, Decimal('0.5'), 2))
        self.assertEqual((rows[self.bearing.pk].required, rows[self.bearing.pk].actual, rows[self.bearing.pk].stock),
                         (4, 4, 2))
        requirements = list(Requirement.objects.filter(position__order=self.order, goods=self.bearing).order_by('pk'))
        self.assertCountEqual([req.position.parent.name for req in requirements],
                              ['Подшипниковый блок', 'Приводной модуль'])
        self.call(allocate_component, self.head, requirement_id=requirements[0].pk, movement_id=movement.pk, quantity=2)
        with self.assertRaises(OrderServiceError):
            self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=movement.pk, quantity=3)
        self.call(allocate_component, self.head, requirement_id=requirements[1].pk, movement_id=movement.pk, quantity=2)
        for requirement in requirements:
            self.assertEqual(self.readiness().positions[requirement.position_id].component_received, 2)
        self.assertEqual(self.materials()[self.bearing.pk].actual, 4)

        external = self.order.tasks.get(area__code='turning')
        operation = external.items.get().operation_id
        self.call(plan_external, self.technical, operation_ids=[operation])
        self.call(send_external, self.technical, operation_ids=[operation])
        self.assertEqual(self.readiness().external_counts['sent'], 1)
        with self.assertRaises(OrderServiceError):
            self.call(submit_inspection, self.head)
        self.at(9, days=7)
        self.call(return_external, self.technical, operation_ids=[operation])
        processing = ExternalProcessing.objects.get(operation_id=operation)
        self.assertEqual((processing.status, processing.sent_by, processing.returned_by),
                         ('returned', self.technical, self.technical))
        self.assertLess(processing.sent_at, processing.returned_at)
        self.assertEqual(external.items.get().completed_quantity, 2)
        self.assertFalse(external.items.get().results.exists())
        self.assertFalse(WorkInterval.objects.filter(assignment__task=external).exists())

        task = self.order.tasks.get(area__code='fitting')
        self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
        self.at(9, 10, days=7)
        self.call(start_task, self.fitter, task_id=task.pk)
        self.at(9, 40, days=7)
        self.report(self.fitter, task, 1)
        ready = self.readiness()
        self.assertTrue(ready.ready_for_inspection)
        self.assertEqual((ready.equipment.operation_percent, ready.equipment.completed_operations), (100, 7))
        self.assertTrue(all(branch.ready for branch in ready.positions.values() if branch.kind == 'assembly'))
        self.assertFalse(self.order.inspections.exists())
        self.assertEqual(self.order.status, 'production')
        return task

    def rework(self, original, description, reason='extra', **kwargs):
        self.call(create_rework, self.head, area_id=original.area_id, original_id=original.pk,
                  member_ids=[self.order.members.get(user=self.fitter).pk], description=description,
                  reason=reason, **kwargs)
        task = self.order.tasks.filter(is_rework=True).latest('pk')
        self.assertEqual((task.rework.original_id, task.rework.reason), (original.pk, reason))
        self.assertEqual(self.readiness().equipment.open_reworks, 1)
        self.assertEqual(self.readiness().positions[original.assembly_id].open_reworks, 1)
        with self.assertRaises(OrderServiceError):
            self.call(submit_inspection, self.head)
        self.call(authorize_tasks, self.head, task_ids=task.pk, permission='allowed')
        self.call(start_task, self.fitter, task_id=task.pk)
        self.now += timedelta(minutes=15 if reason == 'extra' else 20)
        self.report(self.fitter, task, 1)
        task.refresh_from_db()
        self.assertEqual(task.status, 'completed')
        self.assertEqual(self.readiness().equipment.open_reworks, 0)
        self.assertEqual(original.items.get().results.count(), 1)
        return task

    def inspect(self, original):
        self.at(10, days=7)
        self.rework(original, 'Снять заусенец с кронштейна')
        notes = 'Увеличенный зазор приводного модуля'
        for number, decision in ((1, 'returned'), (2, 'accepted')):
            self.now += timedelta(minutes=5)
            self.call(submit_inspection, self.head)
            self.assertEqual(self.order.status, 'inspection')
            attempt = self.order.inspections.get(number=number)
            self.assertEqual((attempt.submitted_by, attempt.submitted_at), (self.head, self.now))
            with self.assertRaises(PermissionDenied):
                self.call(start_inspection, self.head, inspection_id=attempt.pk)
            self.call(start_inspection, self.inspector, inspection_id=attempt.pk)
            attempt.refresh_from_db()
            self.assertTrue(attempt.checklist_snapshot)
            for index, item in enumerate(attempt.checklist_snapshot):
                failed = number == 1 and index == 0
                self.call(record_inspection_result, self.inspector, inspection_id=attempt.pk, item_id=item['id'],
                          verdict='failed' if failed else 'passed', comment=notes if failed else '')
            if number == 2:
                with self.assertRaises(OrderServiceError):
                    self.call(finish_inspection, self.inspector, inspection_id=attempt.pk, decision='accepted')
                self.call(confirm_inspection_remark, self.inspector, inspection_id=attempt.pk, remark_id=remark.pk)
                self.assertEqual(attempt.resolutions.get().remark_id, remark.pk)
            self.call(finish_inspection, self.inspector, inspection_id=attempt.pk, decision=decision)
            attempt.refresh_from_db()
            self.assertEqual((attempt.status, attempt.inspector, attempt.decided_at), (decision, self.inspector, self.now))
            self.assertEqual(attempt.results.count(), len(attempt.checklist_snapshot))
            if number == 1:
                self.assertEqual(self.order.status, 'production')
                remark = attempt.results.get(verdict='failed')
                self.assertEqual(remark.remark, notes)
                self.now += timedelta(minutes=10)
                repair = self.rework(original, 'Восстановить размер зазора', reason='inspection', remark_id=remark.pk)
                self.assertEqual(repair.rework.remark_id, remark.pk)
            else:
                self.assertFalse(attempt.results.exclude(verdict='passed').exists())
        self.assertEqual(list(self.order.inspections.order_by('number').values_list('number', 'status')),
                         [(1, 'returned'), (2, 'accepted')])
        self.assertEqual(self.order.status, 'accepted')
        self.assertEqual(self.order.tasks.filter(is_rework=True, status='completed').count(), 2)
        return attempt

    def ship(self):
        self.client.force_login(self.keeper)
        self.assertContains(self.client.get(self.chat_url('detail')), 'chat-composer')
        self.at(13, days=7)
        self.call(receive_finished_equipment, self.keeper, location_id=self.inbound.pk)
        product = FinishedEquipment.objects.get(order=self.order)
        self.assertEqual((self.order.status, product.status, product.location, product.received_by, product.received_at),
                         ('stored', 'stored', self.inbound, self.keeper, self.now))
        with self.assertRaises(OrderServiceError):
            self.call(receive_finished_equipment, self.keeper, location_id=self.inbound.pk)
        self.at(13, 10, days=7)
        self.call(move_finished_equipment, self.keeper, location_id=self.shipping.pk)
        product.refresh_from_db()
        self.assertEqual((product.status, product.location), ('stored', self.shipping))
        moved = self.order.events.get(action='finished_equipment_moved')
        self.assertEqual((moved.before['location'], moved.after['location']), (self.inbound.pk, self.shipping.pk))
        self.at(13, 20, days=7)
        self.call(ship_finished_equipment, self.keeper)
        with self.assertRaises(OrderServiceError):
            self.call(ship_finished_equipment, self.keeper)
        product.refresh_from_db()
        self.assertEqual((self.order.status, product.status, product.location, product.shipped_by, product.shipped_at),
                         ('shipped', 'shipped', self.shipping, self.keeper, self.now))
        self.assertEqual(FinishedEquipment.objects.filter(order=self.order).count(), 1)
        self.assertEqual(GoodsMovement.objects.filter(order=self.order.warehouse_order).count(), 2)
        self.assertEqual(list(self.order.events.filter(action='transition').order_by('pk').values_list(
            'after__status', flat=True,
        )), ['released', 'production', 'inspection', 'production', 'inspection', 'accepted', 'stored', 'shipped'])
        chat = self.client.get(self.chat_url('detail'))
        self.assertContains(chat, 'Переписка доступна для чтения')
        self.assertContains(chat, 'Проверить размеры опоры')
        self.assertNotContains(chat, 'chat-composer')
        self.assertEqual(self.client.post(self.chat_url('detail'), {'body': 'После отгрузки'}).status_code, 403)
        self.assertEqual(self.order.chat.messages.count(), 1)

    def verify_notifications_and_report(self, accepted):
        notifications = Notification.objects.filter(content_type=ContentType.objects.get_for_model(ProductionOrder),
                                                    object_id=self.order.pk)
        for user, event, count in (
            (self.one, 'team-added', 1), (self.fitter, 'team-added', 1), (self.one, 'released', 1),
            (self.one, 'tasks-assigned', 1), (self.inspector, 'inspection-submitted', 2),
            (self.head, 'inspection-returned', 1), (self.keeper, 'inspection-accepted', 1),
            (self.head, 'stock-received', 1), (self.head, 'shipped', 1),
        ):
            with self.subTest(event=event, user=user):
                rows = notifications.filter(recipient=user, event_type=event)
                self.assertEqual(rows.count(), count)
                self.assertEqual(set(rows.values_list('url', flat=True)), {self.url('detail')})
                self.assertEqual(visible_notifications(user).filter(pk__in=rows.values('pk')).count(), count)
        self.assertFalse(notifications.filter(recipient=self.outsider).exists())
        self.assertFalse(notifications.filter(recipient=self.one, event_type__in=['shipped', 'inspection-submitted']).exists())
        self.assertTime(regular=145, overtime=60, weekend=50)
        self.assertTime(is_rework=True, regular=35)
        self.assertFalse(WorkInterval.objects.filter(end=None).exists())

        for user in (self.one, self.designer, self.keeper, self.inspector):
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url('export_excel')).status_code, 403)
        self.client.force_login(self.head)
        response = self.client.get(self.url('export_excel'))
        self.assertEqual(response.status_code, 200)
        with BytesIO(b''.join(response.streaming_content)) as content:
            book = load_workbook(content)
            self.addCleanup(book.close)
            summary = dict(book['Общая сводка'].values)
            for label, expected in (
                ('Номер заказа', self.order.warehouse_order.number), ('Заказчик', self.order.customer),
                ('Техническая версия', self.order.version_number), ('Статус', self.order.get_status_display()),
                ('Выполнено основных операций', 7), ('План основных операций', 7),
                ('Выполнение основных операций', 1), ('Открытые доработки', 0),
                ('ОТК', accepted.get_status_display()),
                ('Фактическая дата отгрузки', self.now.replace(tzinfo=None)),
                ('Общие трудозатраты', timedelta(minutes=255)), ('Доработки', timedelta(minutes=35)),
            ):
                with self.subTest(label=label):
                    self.assertEqual(summary[label], expected)
            for name, column in (
                ('Трудозатраты по сотрудникам', 9), ('Трудозатраты по узлам', 5),
                ('Производственные участки', 7), ('Детализация заданий', 12),
            ):
                sheet = book[name]
                self.assertEqual(sheet.cell(sheet.max_row, column).value, timedelta(minutes=255), name)
            materials = {row[0]: row for row in book['Материалы и комплектующие'].values}
            self.assertEqual(materials[self.profile.name][3:9], (3.5, 4, 0, 2, 0, 0.5))
            self.assertEqual(materials[self.bearing.name][3:9], (4, 4, 0, 2, 0, 0))
            reworks = list(book['Доработки'].values)[1:-1]
            self.assertCountEqual([row[9] for row in reworks], [timedelta(minutes=15), timedelta(minutes=20)])
            self.assertIn('Увеличенный зазор', next(row[11] for row in reworks if row[11]))
            external = list(book['Сторонняя обработка'].values)[1:-1]
            self.assertEqual(len(external), 1)
            self.assertEqual(external[0][1:5], ('РГ.01.02', 'Втулка', 'Точение посадочного места', 2))
            self.assertEqual(external[0][5], ExternalProcessing.objects.get().get_status_display())

    def test_complete_production_cycle(self):
        laser = self.prepare_order()
        self.supply()
        self.laser_work(laser)
        original = self.complete_production()
        self.client.force_login(self.keeper)
        self.assertEqual(self.client.get(self.chat_url('feed')).status_code, 404)
        with self.assertRaises(OrderServiceError):
            self.call(receive_finished_equipment, self.keeper, location_id=self.inbound.pk)
        self.assertFalse(FinishedEquipment.objects.filter(order=self.order).exists())
        accepted = self.inspect(original)
        self.ship()
        self.verify_notifications_and_report(accepted)

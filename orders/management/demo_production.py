from datetime import time, timedelta
from decimal import Decimal

from django.core.management.base import CommandError
from django.db.models import Q
from django.utils import timezone

from notifications.services import notify
from orders import services as work
from orders.models import ProductionOrder, Requirement
from orders.services.daily import plan_daily
from orders.services.planning import change_plan
from orders.services.schedule import at, regular_end_from_exception
from warehouse.models import (
    GoodsMovement, GoodsPiece, InventorySession, MetalMovement, MetalPiece, Order, StorageLocation,
    Warehouse, WarehouseAccess, WarehouseOperation,
)
from warehouse.services.finished_equipment import (
    move_finished_equipment, receive_finished_equipment, ship_finished_equipment,
)
from warehouse.services.goods import receive_goods, write_off_goods
from warehouse.services.inventory import add_goods_count, add_metal_count, close_inventory, start_inventory
from warehouse.services.receipt import receive_piece
from warehouse.services.write_off import write_off_piece

from .demo_reference import MARK, MODELS, grant


AGES = (89, 83, 77, 71, 65, 59, 53, 47, 41, 35, 30, 18, 15, 11, 8, 5, 4, 3, 2, 1)
S = ProductionOrder.Status
STATES = (
    (S.SHIPPED,) * 5 + (S.STORED,) * 3 + (S.ACCEPTED,) * 2 + (S.INSPECTION,) * 2
    + (S.PRODUCTION,) * 4 + (S.RELEASED,) * 2 + (S.PREPARATION,) * 2
)
CUSTOMERS = ('Северная упаковка', 'Волжский пищекомбинат', 'УралПромСервис',
             'Балтийская логистика', 'Вектор Технологий')
MESSAGES = (
    'Запустили подготовку. Актуальная версия в карточке заказа, проверьте маршрут узла «{node}».',
    'По позиции «{part}» сверим размеры первой детали с чертежом перед запуском партии.',
    'Комплектующие заложены на четыре места крепления. При выдаче указывайте номер {number}.',
    'В календарь внесли контрольную дату {due:%d.%m}. Сообщите здесь, если появится риск переноса.',
    'Перед передачей на следующий участок промаркируйте детали по номеру чертежа.',
    'Для узла «{node}» нужен промежуточный контроль посадочных поверхностей.',
    'На ОТК передаём комплект с маркировкой. Проверяем сборку, крепёж и пробный пуск.',
    'После приёмки укажите место хранения. Отгрузочный комплект подготовим отдельно.',
)


class DemoClock:
    def __init__(self, real_now):
        self.value = real_now

    def now(self):
        return self.value

    def set(self, day, hour, minute=0):
        self.value = at(day, time(hour, minute))

    def advance(self, minutes):
        self.value += timedelta(minutes=minutes)


class DemoOrder:
    def __init__(self, index, roster, workers, location, metal_warehouse, clock, demo_ids):
        self.index = index
        self.number = f'DEMO-{index + 1:03d}'
        self.roster = roster
        self.workers = workers
        self.location = location
        self.metal_warehouse = metal_warehouse
        self.clock = clock
        self.demo_ids = demo_ids
        self.head = roster['np' if index % 2 == 0 else 'znp']
        self.technical = roster['td']
        self.keeper = roster[f'warehouse_{index % 2 + 1}']
        self.inspector = roster[f'otk_{index % 2 + 1}']
        self.notifications = []

    def collect_notification(self, **fields):
        recipients = sorted(self.demo_ids.intersection(fields.pop('recipients')))
        if recipients:
            self.notifications.append((self.clock.now(), recipients, fields))

    def deliver_notifications(self):
        # До четырёх разных событий на заказ. Варианты соответствуют реальной истории заказа.
        selected = {}
        for happened_at, recipients, fields in self.notifications:
            selected[fields['event_type']] = (happened_at, recipients, fields)
        events = list(selected.values())
        if len(events) > 4:
            events = [events[index * (len(events) - 1) // 3] for index in range(4)]
        for index, (happened_at, recipients, fields) in enumerate(events):
            self.clock.value = happened_at
            notify(recipients=[recipients[(self.index + index) % len(recipients)]], **fields)

    def call(self, service, actor=None, **fields):
        self.order = service(actor=actor or self.head, order_id=self.order.pk,
                             expected_revision=self.order.revision, **fields)

    def seed(self, version, day, work_day, today):
        model_index = self.index % len(MODELS)
        _, _, node, route = MODELS[model_index]
        target = STATES[self.index]
        purpose = 'stock' if self.index in (6, 8, 13, 18) else 'customer'
        planned_end = (max(work_day, today) if self.index >= 12 else work_day) + timedelta(days=2 + self.index % 4)
        shipping = planned_end + timedelta(days=2)
        self.clock.set(day, 7)
        self.order = work.create_order(
            actor=self.technical, number=self.number, equipment_id=version.equipment_id, version_id=version.pk,
            purpose=purpose, customer='' if purpose == 'stock' else CUSTOMERS[self.index % len(CUSTOMERS)],
            planned_shipping=shipping if purpose == 'customer' else None,
            notes=f'{MARK} {node}. Проверка комплектности, контроль размеров и пробный пуск.',
        )
        tasks = list(self.order.tasks.select_related('area').order_by('pk'))
        self.call(change_plan, targets=['order', *(f'task:{task.pk}' for task in tasks)],
                  planned_start=work_day, planned_end=planned_end)
        members = {}
        for task in tasks:
            candidates = self.workers[task.area.code]
            members[task.pk] = candidates if self.index >= 16 else [candidates[self.index // 4 % len(candidates)]]
        users = {user.pk for people in members.values() for user in people}
        assign = users - set(self.order.members.values_list('user_id', flat=True))
        if assign:
            self.call(work.add_members, user_ids=assign)
        assignments = []
        for task in tasks:
            member_ids = list(self.order.members.filter(user__in=members[task.pk]).values_list('pk', flat=True))
            self.call(work.assign_tasks, task_ids=task.pk, member_ids=member_ids)
            assignments.extend(task.assignments.values_list('pk', flat=True))
        self.call(plan_daily, day=work_day if self.index < 16 else today + timedelta(days=self.index % 3),
                  assignment_ids=assignments, planned=True)
        self.messages(version.equipment.responsible_designer, node, route[0][1], shipping)
        if target == S.PREPARATION:
            return

        self.call(work.release_order, self.technical)
        machining = next(task for task in tasks if task.area.code in ('turning', 'milling'))
        external = self.index in (0, 1, 2, 3, 4, 5, 12, 16)
        operation_ids = [machining.items.get().operation_id]
        internal = [task for task in tasks if not external or task != machining]
        self.call(work.authorize_tasks, task_ids=[task.pk for task in internal], permission='allowed')
        if external:
            self.call(work.plan_external, self.technical, operation_ids=operation_ids)
        if target == S.RELEASED:
            return

        self.clock.set(work_day, 7, 5)
        if external:
            self.call(work.send_external, self.technical, operation_ids=operation_ids)
        self.supply()
        self.clock.set(work_day, 8, 32)
        if target == S.PRODUCTION:
            self.complete(internal[0], members[internal[0].pk][0], quantity=1)
            return

        for index, task in enumerate(internal):
            self.clock.set(work_day, 8 + index, 32)
            self.complete(task, members[task.pk][0])
        self.clock.set(work_day, 11)
        if external:
            self.call(work.return_external, self.technical, operation_ids=operation_ids)
        original = internal[-1]
        worker = members[original.pk][0]
        if self.index in (0, 3, 6, 9):
            remark = self.inspect('returned')
            self.rework(original, worker, remark)
            self.inspect('accepted', previous=remark)
        else:
            if self.index < 10:
                self.rework(original, worker)
            self.inspect(None if target == S.INSPECTION else 'accepted')
        if target in (S.STORED, S.SHIPPED):
            self.clock.set(work_day, 13)
            self.call(receive_finished_equipment, self.keeper, location_id=self.location.pk)
            if target == S.SHIPPED:
                other = StorageLocation.objects.filter(
                    warehouse=self.location.warehouse, is_active=True, location_type='shelf',
                    parent__is_active=True, parent__parent__is_active=True,
                ).exclude(pk=self.location.pk).order_by('pk').first()
                if other:
                    self.clock.advance(10)
                    self.call(move_finished_equipment, self.keeper, location_id=other.pk)
                self.clock.advance(15)
                self.call(ship_finished_equipment, self.keeper)

    def messages(self, designer, node, part, due):
        authors = (self.head, designer, self.technical, self.roster['znp'], self.roster['gd'])
        for index, message in enumerate(MESSAGES[:8 if self.index < 10 else 7]):
            self.clock.advance(3)
            author = authors[index % len(authors)]
            work.OrderAccess.for_user(author).require('chat', self.order.pk)
            self.order.chat.messages.create(
                author=author, body=message.format(node=node, part=part, number=self.number, due=due),
            )
        type(self.order.chat).objects.filter(pk=self.order.chat_id).update(updated_at=timezone.now())
        self.order.chat.readcursor_set.get_or_create(
            user=self.head, defaults={'message_id': self.order.chat.messages.latest('pk').pk},
        )

    def supply(self):
        requirements = Requirement.objects.filter(position__order=self.order)
        material = requirements.filter(metal__isnull=False).first()
        metal = MetalPiece.objects.filter(
            nomenclature_id=material.metal_id, warehouse=self.metal_warehouse,
            created_by=self.roster['warehouse_1'], length_mm__gte=3000,
        ).order_by('pk').first()
        if metal is None:
            raise CommandError(f'Для {self.number} нет подходящего остатка металла.')
        write_off_piece(piece=metal, remaining={'length_mm': metal.length_mm - 1500}, user=self.keeper,
                        order=self.order.warehouse_order, comment=f'{MARK} Заготовки {self.number}')
        component = requirements.get(position__kind='component')
        lot = GoodsPiece.objects.filter(
            nomenclature_id=component.goods_id, warehouse=self.location.warehouse,
            created_by=self.roster['warehouse_1'], quantity__gte=component.quantity,
        ).order_by('pk').first()
        if lot is None:
            raise CommandError(f'Для {self.number} нет подходящего остатка комплектующих.')
        movement = write_off_goods(
            piece_id=lot.pk, quantity=component.quantity, length_mm=None, user_ref=self.keeper,
            order=self.order.warehouse_order, comment=f'{MARK} Комплектование {self.number}',
        )
        self.call(work.allocate_component, requirement_id=component.pk, movement_id=movement.pk,
                  quantity=component.quantity)

    def complete(self, task, worker, *, quantity=None):
        item = task.items.get()
        self.call(work.start_task, worker, task_id=task.pk)
        self.clock.advance(12 + self.index % 5)
        self.call(work.record_result, worker, task_id=task.pk, item_id=item.pk,
                  quantity=quantity or item.planned_quantity)
        if quantity is not None and quantity < item.planned_quantity:
            self.call(work.pause_task, worker, task_id=task.pk)

    def inspect(self, decision, previous=None):
        self.clock.advance(5)
        self.call(work.submit_inspection)
        attempt = self.order.inspections.latest('number')
        self.call(work.start_inspection, self.inspector, inspection_id=attempt.pk)
        attempt.refresh_from_db()
        if decision is None:
            self.call(work.record_inspection_result, self.inspector, inspection_id=attempt.pk,
                      item_id=attempt.checklist_snapshot[0]['id'], verdict='passed')
            return
        for index, item in enumerate(attempt.checklist_snapshot):
            failed = decision == 'returned' and index == 0
            self.call(work.record_inspection_result, self.inspector, inspection_id=attempt.pk, item_id=item['id'],
                      verdict='failed' if failed else 'passed',
                      comment='Подогнать крепление до контрольного размера по чертежу.' if failed else '')
        if previous:
            self.call(work.confirm_inspection_remark, self.inspector, inspection_id=attempt.pk, remark_id=previous.pk)
        self.clock.advance(7)
        self.call(work.finish_inspection, self.inspector, inspection_id=attempt.pk, decision=decision)
        if decision == 'returned':
            return attempt.results.get(verdict='failed')

    def rework(self, task, worker, remark=None):
        self.clock.advance(4)
        fields = {'remark_id': remark.pk} if remark else {}
        self.call(
            work.create_rework, area_id=task.area_id, original_id=task.pk,
            member_ids=[self.order.members.get(user=worker).pk],
            description='Подогнать крепление по замечанию ОТК.' if remark else 'Снять заусенцы и проверить кромку.',
            reason='inspection' if remark else 'extra', **fields,
        )
        repair = self.order.tasks.filter(is_rework=True).latest('pk')
        self.call(work.authorize_tasks, task_ids=repair.pk, permission='allowed')
        self.complete(repair, worker)


def work_day_after(first, exceptions):
    for offset in range(15):
        day = first + timedelta(days=offset)
        end = regular_end_from_exception(day, exceptions.get(day))
        if end and end.time() >= time(13, 30):
            return day
    raise CommandError(f'В производственном календаре нет подходящей смены после {first}.')


def seed_inventory(goods, metal, keeper, clock, today):
    warehouse = Warehouse.objects.filter(code='garage', kind='mixed', is_active=True).first()
    if warehouse is None:
        return None
    sessions = InventorySession.objects.filter(warehouse=warehouse)
    existing = sessions.filter(opened_by=keeper, responsible=keeper).first()
    if existing:
        return existing
    # Закрытие пересчёта заменяет остатки. Сценарий разрешён только на пустом складе.
    if sessions.exists() or warehouse.goods_pieces.exists() or warehouse.metal_pieces.exists():
        return None
    job = keeper.current_positions.get()
    operation = WarehouseOperation.INVENTORY
    grant(job, 'warehouse', 'warehouseaccess', {operation})
    WarehouseAccess.objects.get_or_create(position=job, warehouse=warehouse, operation=operation)
    clock.set(today - timedelta(days=1), 14)
    session = start_inventory(warehouse.pk, keeper, opened_by=keeper)
    for item, quantity in zip(goods[:2], (Decimal(12), Decimal(8))):
        add_goods_count(session, revision=session.revision, nomenclature=item, storage_location=None,
                        quantity=quantity, length_mm=None)
    add_metal_count(session, revision=session.revision, nomenclature=metal[0], storage_location=None,
                    count=2, length_mm=3000, width_mm=None, height_mm=None)
    clock.advance(50)
    close_inventory(session, session.revision, user=keeper)
    return session


def fill_stock_journals(goods, metal, location, warehouse, keeper, clock, today, inventory):
    marked = Q(comment__startswith=MARK)
    if inventory:
        marked |= Q(inventory_session=inventory)
    count = MetalMovement.objects.filter(marked).count() + GoodsMovement.objects.filter(marked).count()
    for index in range(count, 300):
        clock.set(today - timedelta(days=1 + (299 - index) % 89), 14)
        label = f'{MARK} Пополнение {index + 1:03d}'
        if index % 2 == 0:
            receive_goods(nomenclature=goods[index % len(goods)], warehouse=location.warehouse,
                          storage_location=location, quantity=Decimal(12 + index % 7), length_mm=None,
                          user_ref=keeper, order=None, comment=label)
        else:
            receive_piece(nomenclature=metal[index % len(metal)], warehouse=warehouse,
                          dims={'length_mm': 3000 + index % 7 * 500}, user=keeper, comment=label)


def already_seeded(number):
    existing = Order.objects.filter(number=number).first()
    if existing is None:
        return False
    order = getattr(existing, 'production_order', None)
    if order is None or not order.notes.startswith(MARK):
        raise CommandError(f'Номер {number} уже занят существующим заказом.')
    return True

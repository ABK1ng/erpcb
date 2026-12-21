from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Permission
from django.core.management.base import CommandError

from custom_user.models import Employment, Position, User
from equipment.models import Equipment, EquipmentCategory, ProductionArea
from equipment.permissions import ROLE_MARKERS, ROLE_NAMES, ROLE_PERMISSIONS
from equipment.services import assembly, lifecycle, operations, parts
from equipment.services.equipment import create_equipment
from orders.models import AreaPosition
from warehouse.models import (
    GoodsKind, GoodsNomenclature, InventorySession, MaterialMark,
    MetalKind, MetalNomenclature, StorageLocation, Warehouse, WarehouseAccess, WarehouseOperation,
)
from warehouse.permissions import WarehousePermissions
from warehouse.services.goods import receive_goods
from warehouse.services.receipt import receive_piece


MARK = 'ERP Demo •'
MANAGERS = {
    'managing-director': 'gd', 'technical-director': 'td', 'chief-designer': 'gk',
    'production-head': 'np', 'deputy-production-head': 'znp', 'designer': 'constructor',
}
TRADES = (
    ('saw', 'Оператор пилы', 'оператор ленточной пилы', 2, ('preparation',)),
    ('laser', 'Оператор лазера', 'оператор лазера', 1, ('laser_cutting',)),
    ('bender', 'Оператор гибочного станка', 'оператор гибочного станка', 1, ('bending',)),
    ('tube', 'Оператор трубореза', 'оператор трубореза', 1, ('tube_cutting',)),
    ('turner', 'Токарь', 'токарь', 2, ('turning',)),
    ('miller', 'Фрезеровщик', 'фрезеровщик', 2, ('milling',)),
    ('welder', 'Сварщик', 'сварщик', 3, ('welding',)),
    ('fitter', 'Слесарь', 'слесарь', 4, ('fitting', 'assembly')),
    ('electrician', 'Электромонтажник', 'электромонтажник', 2, ('electrical',)),
)
MODELS = (
    ('ФЭМ-250', 'ФЭМ.250', 'Модуль фасовки', (
        ('preparation', 'Стойка', 'Нарезка заготовок'),
        ('turning', 'Вал дозатора', 'Точение шеек вала'),
        ('electrical', 'Монтажная планка', 'Монтаж датчика дозатора'),
    )),
    ('СР-02-05', 'СР.02.05', 'Приводной модуль', (
        ('laser_cutting', 'Фланец', 'Лазерный раскрой фланца'),
        ('milling', 'Корпус подшипника', 'Фрезерование плоскости'),
        ('welding', 'Опора двигателя', 'Сварка опорной площадки'),
    )),
    ('СР-03-06', 'СР.03.06', 'Направляющий модуль', (
        ('tube_cutting', 'Поперечина', 'Резка трубных заготовок'),
        ('turning', 'Ролик', 'Обработка поверхности ролика'),
        ('fitting', 'Кронштейн', 'Подгонка направляющей'),
    )),
    ('РГ-1200', 'РГ.1200', 'Роликовая секция', (
        ('bending', 'Защитный кожух', 'Гибка защитного кожуха'),
        ('milling', 'Плита редуктора', 'Фрезерование крепёжных пазов'),
        ('assembly', 'Опора роликов', 'Сборка и регулировка опоры'),
    )),
)
CATALOG = (
    ('Подшипник', 'Подшипник 62{:02d}-2RS', range(25)),
    ('Датчик', 'Датчик индуктивный ИД-{:02d}', range(1, 26)),
    ('Крепёж', 'Болт М8×{:02d} A2', range(10, 60, 2)),
    ('Пневмофитинг', 'Фитинг цанговый ПФ-{:02d}', range(1, 26)),
)


def grant(position, app, model, codes):
    permissions = list(Permission.objects.filter(
        content_type__app_label=app, content_type__model=model, codename__in=codes,
    ))
    if len(permissions) != len(codes):
        raise CommandError(f'Не найдены разрешения {app}.{model}. Проверьте миграции.')
    position.group.permissions.add(*permissions)


def accounts(password, hired, areas, goods_warehouse, metal_warehouse):
    roster = {}
    workers = defaultdict(list)
    by_position = defaultdict(list)
    created = []

    def position(name):
        return Position.objects.get_or_create(name=name)[0]

    def account(key, label, role, *, admin=False):
        login = f'demo_{key}'
        user = User.objects.filter(username=login).first()
        if user is None:
            create = User.objects.create_superuser if admin else User.objects.create_user
            user = create(login, password=password, first_name=f'Тестовый {label}')
            employment = Employment.objects.create(user=user, hire_date=hired, comment=MARK)
            employment.positions.add(role)
            user.refresh_from_db()
            created.append((user, role.name))
        elif not user.is_active or user.is_superuser != admin or not user.current_positions.filter(pk=role.pk).exists():
            raise CommandError(f'Логин {login} уже занят аккаунтом с другой ролью.')
        roster[key] = user
        by_position[role.pk].append(user)
        return user

    account('admin', 'администратор', position('Администратор'), admin=True)
    for role, key in MANAGERS.items():
        title = ROLE_NAMES[role]
        job = position(title)
        grant(job, 'equipment', 'equipment', ROLE_PERMISSIONS[role] | {ROLE_MARKERS[role]})
        if key == 'constructor':
            for number in (1, 2):
                account(f'{key}_{number}', f'{title.lower()} {number}', job)
        else:
            account(key, title.lower(), job)

    for job_name, logins in (
        ('Кладовщик', (('warehouse_1', 'кладовщик 1'), ('warehouse_2', 'кладовщик 2'))),
        ('Главный кладовщик', (('warehouse_lead', 'главный кладовщик'),)),
        ('Контролёр ОТК', (('otk_1', 'контролёр ОТК 1'), ('otk_2', 'контролёр ОТК 2'))),
    ):
        job = position(job_name)
        inspection = job_name == 'Контролёр ОТК'
        marker = 'order_role_inspector' if inspection else 'order_role_storekeeper'
        grant(job, 'orders', 'productionorder', {marker})
        if not inspection:
            W = WarehouseOperation
            for warehouse, codes in (
                (goods_warehouse, {W.VIEW_GOODS, W.RECEIVE_GOODS, W.WRITE_OFF_GOODS, W.JOURNAL_GOODS}),
                (metal_warehouse, {W.VIEW_METAL, W.RECEIVE_METAL, W.WRITE_OFF_METAL, W.JOURNAL_METAL}),
            ):
                grant(job, 'warehouse', 'warehouseaccess', codes)
                for code in sorted(codes):
                    if not WarehouseAccess.objects.filter(position=job, operation=code, warehouse=None).exists():
                        WarehouseAccess.objects.get_or_create(position=job, operation=code, warehouse=warehouse)
        for key, label in logins:
            account(key, label, job)

    for key, title, label, count, codes in TRADES:
        job = position(title)
        for code in codes:
            AreaPosition.objects.get_or_create(position=job, area=areas[code])
        for number in range(1, count + 1):
            suffix = f' {number}' if count > 1 else ''
            login = f'{key}_{number}' if count > 1 else key
            account(login, label + suffix, job)
    for link in AreaPosition.objects.filter(area__is_active=True).exclude(area__code='outsourcing').select_related(
        'position', 'area',
    ).order_by('position_id', 'pk'):
        if link.position_id not in by_position:
            account(f'worker_{link.position_id}', link.position.name.lower(), link.position)
        workers[link.area.code].extend(by_position[link.position_id])
    for job in Position.objects.exclude(pk__in=by_position).order_by('pk'):
        key = 'management' if job.name == 'Руководство' else f'position_{job.pk}'
        label = 'сотрудник руководства' if job.name == 'Руководство' else job.name.lower()
        account(key, label, job)
    return roster, workers, created


def stock_sites():
    blocked = InventorySession.objects.filter(status=InventorySession.Status.OPEN).values('warehouse_id')
    available = Warehouse.objects.filter(is_active=True).exclude(pk__in=blocked)
    metal = available.filter(code='saw').first() or available.filter(kind__in=('metal', 'mixed')).first()
    shelves = StorageLocation.objects.filter(
        warehouse__in=available.filter(has_locations=True, kind__in=('goods', 'mixed')),
        location_type='shelf', is_active=True, parent__is_active=True, parent__parent__is_active=True,
    ).select_related('warehouse').order_by('pk')
    location = shelves.filter(warehouse__code='main').first() or shelves.first()
    if metal is None or location is None:
        raise CommandError('Для наполнения требуются доступные склады металла и товаров с полкой.')
    return metal, location


def catalog():
    goods = []
    missing = max(0, 100 - GoodsNomenclature.objects.count())
    for kind_name, pattern, values in CATALOG:
        for value in values:
            item = GoodsNomenclature.objects.filter(kind__name=kind_name, name=pattern.format(value)).first()
            if item is None and missing:
                kind, _ = GoodsKind.objects.get_or_create(
                    name=kind_name, defaults={'unit': 'pcs', 'is_returnable': False},
                )
                if kind.unit != 'pcs' or kind.is_returnable:
                    raise CommandError(f'Вид товара «{kind_name}» не подходит для покупных комплектующих.')
                item = GoodsNomenclature.objects.create(kind=kind, name=pattern.format(value))
                missing -= 1
            if item is not None:
                goods.append(item)
    other = GoodsNomenclature.objects.filter(kind__unit='pcs', kind__is_returnable=False).exclude(
        pk__in=[item.pk for item in goods],
    )
    goods.extend(other.order_by('pk')[:max(0, 100 - len(goods))])
    if len(goods) < 4:
        raise CommandError('Недостаточно покупных комплектующих в штуках.')

    metal = list(MetalNomenclature.objects.filter(arrival_unit='m').exclude(kind__name='Лист').select_related(
        'kind', 'mark',
    ).order_by('pk')[:30])
    kind = MetalKind.objects.get(name='Круг')
    mark = MaterialMark.objects.get(name='AISI 304')
    for diameter in range(6, 126, 2):
        if len(metal) >= 30:
            break
        item, _ = MetalNomenclature.objects.get_or_create(
            kind=kind, mark=mark, type=mark.material_type, diameter_mm=diameter,
            thickness_mm=None, width_mm=None, height_mm=None, defaults={'arrival_unit': 'm'},
        )
        if item.arrival_unit == 'm' and item not in metal:
            metal.append(item)
    return goods, metal


def seed_initial_stock(goods, metals, location, metal_warehouse, keeper, clock, start):
    for index, item in enumerate(goods[:100]):
        clock.set(start + timedelta(days=0 if index < 4 else index * 89 // 100), 7)
        label = f'{MARK} Закупка {index + 1:03d}'
        if not item.movements.filter(comment=label).exists():
            receive_goods(
                nomenclature=item, warehouse=location.warehouse, storage_location=location,
                quantity=Decimal(80 + index % 5 * 10), length_mm=None, user_ref=keeper, order=None, comment=label,
            )
    for index, item in enumerate(metals):
        clock.set(start + timedelta(days=0 if index < 4 else index * 58 // 30), 7)
        label = f'{MARK} Металл {index + 1:02d}'
        if not item.movements.filter(comment=label).exists():
            WarehousePermissions(keeper).require(WarehouseOperation.RECEIVE_METAL, metal_warehouse.pk)
            receive_piece(nomenclature=item, warehouse=metal_warehouse, dims={'length_mm': 12000},
                          user=keeper, comment=label)


def versions(roster, areas, goods, metal):
    category, _ = EquipmentCategory.objects.get_or_create(name='Производственное оборудование')
    result = []
    for index, (name, drawing, node, route) in enumerate(MODELS):
        designer = roster[f'constructor_{1 + index % 2}']
        equipment = Equipment.objects.filter(name=name).first()
        if equipment:
            version = equipment.approved_version
            if version is None or not version.description.startswith(MARK):
                raise CommandError(f'Шаблон «{name}» уже существует. Требуется свободное имя для тестового состава.')
            result.append(version)
            continue
        version = create_equipment(
            name=name, category_id=category.pk, actor=designer,
            description=f'{MARK} {node} для производственной линии. Контроль размеров, сборка и пробный пуск.',
        )

        def change(service, actor=designer, **fields):
            version.refresh_from_db()
            return service(version_id=version.pk, expected_revision=version.revision, actor=actor, **fields)

        unit = change(assembly.add_assembly, name=node, drawing_number=f'{drawing}.00')
        for number, (area, part_name, work) in enumerate(route, 1):
            part = change(
                parts.add_part, name=part_name, assembly_unit_id=unit.pk, quantity=2,
                drawing_number=f'{drawing}.{number:02d}', metal_nomenclature_id=metal[index].pk,
                material_consumption=Decimal('0.250'), consumption_unit='m',
            )
            change(operations.add_operation, part_id=part.pk, area_id=areas[area].pk, work_description=work)
        change(parts.add_component, assembly_unit_id=unit.pk, goods_nomenclature_id=goods[index].pk, quantity=4)
        change(lifecycle.submit_for_approval)
        result.append(change(lifecycle.approve_version, actor=roster['gk']))
    return result

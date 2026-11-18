from decimal import Decimal

from django.db import migrations


def seed(apps, schema_editor):
    Warehouse = apps.get_model('warehouse', 'Warehouse')
    StorageLocation = apps.get_model('warehouse', 'StorageLocation')
    MetalKind = apps.get_model('warehouse', 'MetalKind')
    GoodsKind = apps.get_model('warehouse', 'GoodsKind')
    MaterialType = apps.get_model('warehouse', 'MaterialType')
    MaterialMark = apps.get_model('warehouse', 'MaterialMark')
    Order = apps.get_model('warehouse', 'Order')

    # ---------- Склады ----------
    warehouses = {
        'laser':   {'name': 'Лазер',    'kind': 'metal', 'has_locations': True},
        'saw':     {'name': 'Пила',     'kind': 'metal', 'has_locations': False},
        'main':    {'name': 'Основной', 'kind': 'goods', 'has_locations': True},
        'garage':  {'name': 'Гараж',    'kind': 'mixed', 'has_locations': False},
        'rack':    {'name': 'Стеллаж',  'kind': 'goods', 'has_locations': True},
    }
    wh = {}
    for code, data in warehouses.items():
        obj, _ = Warehouse.objects.get_or_create(code=code, defaults=data)
        wh[code] = obj

    # ---------- Виды металла ----------
    metal_kinds = {
        'Лист':         {'min_keep_side_mm': 500,
                         'geometry_fields': ['thickness_mm']},
        'Труба':        {'min_keep_length_mm': 1000,
                         'geometry_fields': ['diameter_mm', 'thickness_mm']},
        'Профиль':      {'min_keep_length_mm': 1000,
                         'geometry_fields': ['width_mm', 'height_mm', 'thickness_mm']},
        'Круг':         {'min_keep_length_mm': 100,
                         'geometry_fields': ['diameter_mm']},
        'Квадрат':      {'min_keep_length_mm': 100,
                         'geometry_fields': ['width_mm', 'height_mm']},
        'Шестигранник': {'min_keep_length_mm': 100,
                         'geometry_fields': ['width_mm']},
        'Уголок':       {'min_keep_length_mm': 1000,
                         'geometry_fields': ['width_mm', 'height_mm', 'thickness_mm']},
    }
    for name, defaults in metal_kinds.items():
        MetalKind.objects.get_or_create(name=name, defaults=defaults)

    # ---------- Виды товара ----------
    goods_kinds = {
        'Крепёж':     {'unit': 'pcs', 'is_returnable': False},
        'Датчик':     {'unit': 'pcs', 'is_returnable': False},
        'Шланг':      {'unit': 'm',   'is_returnable': False},
        'Инструмент': {'unit': 'pcs', 'is_returnable': True},
    }
    for name, defaults in goods_kinds.items():
        GoodsKind.objects.get_or_create(name=name, defaults=defaults)

    # ---------- Типы материала ----------
    # ВНИМАНИЕ: запятая между 'Бронза' и 'Пластик'!
    types = {}
    for name in ['Нержавейка', 'Сталь', 'Алюминий', 'Бронза', 'Пластик']:
        obj, _ = MaterialType.objects.get_or_create(name=name)
        types[name] = obj

    # ---------- Марки ----------
    marks = [
        ('AISI 304',   'Нержавейка', Decimal('7.930')),
        ('AISI 316',   'Нержавейка', Decimal('8.000')),
        ('40Х',        'Сталь',      Decimal('7.850')),
        ('АМГ-6',      'Алюминий',   Decimal('2.700')),
        ('БрАЖ',       'Бронза',     Decimal('8.800')),
        ('PE1000',     'Пластик',    None),
        ('ZEDEX',      'Пластик',    None),
        ('Фторопласт', 'Пластик',    None),
        ('ПОМ-Ц',      'Пластик',    None),
    ]
    for name, type_name, density in marks:
        MaterialMark.objects.get_or_create(
            name=name,
            defaults={
                'material_type': types[type_name],
                'density_g_cm3': density,
            },
        )

    # ---------- Системный заказ ----------
    Order.objects.get_or_create(
        number='PRODUCTION',
        defaults={'name': 'Нужды производства', 'is_system': True},
    )

    # ---------- Локации лазера ----------
    laser = wh['laser']
    for r in ('1', '2'):
        rack, _ = StorageLocation.objects.get_or_create(
            warehouse=laser, parent=None, code=r,
            defaults={'location_type': 'rack', 'name': f'Стеллаж {r}'},
        )
        for s in ('1', '2'):
            section, _ = StorageLocation.objects.get_or_create(
                warehouse=laser, parent=rack, code=s,
                defaults={'location_type': 'section', 'name': f'Секция {s}'},
            )
            for sh in ('1', '2', '3'):
                StorageLocation.objects.get_or_create(
                    warehouse=laser, parent=section, code=sh,
                    defaults={'location_type': 'shelf', 'name': f'Полка {sh}'},
                )

    # ---------- Локации основного склада ----------
    main = wh['main']
    for r in ('1', '2', '3'):
        rack, _ = StorageLocation.objects.get_or_create(
            warehouse=main, parent=None, code=r,
            defaults={'location_type': 'rack', 'name': f'Стеллаж {r}'},
        )
        for s in ('1', '2'):
            section, _ = StorageLocation.objects.get_or_create(
                warehouse=main, parent=rack, code=s,
                defaults={'location_type': 'section', 'name': f'Секция {s}'},
            )
            for sh in ('1', '2', '3', '4'):
                StorageLocation.objects.get_or_create(
                    warehouse=main, parent=section, code=sh,
                    defaults={'location_type': 'shelf', 'name': f'Полка {sh}'},
                )


class Migration(migrations.Migration):

    dependencies = [
        ('warehouse', '0006_seed_reference_data'),
    ]

    operations = [
        migrations.RunPython(seed, migrations.RunPython.noop),
    ]
from django.db import migrations


METAL_AT_OWN_WAREHOUSE = (
    'view_metal_stock', 'view_metal_journal', 'receive_metal', 'write_off_metal', 'conduct_inventory',
)
LASER_AT_SAW = ('view_metal_stock', 'write_off_metal')


def configure_positions(apps, schema_editor):
    using = schema_editor.connection.alias
    positions = apps.get_model('custom_user', 'Position').objects.using(using)
    groups = apps.get_model('auth', 'Group').objects.using(using)
    content_types = apps.get_model('contenttypes', 'ContentType').objects.using(using)
    permissions = apps.get_model('auth', 'Permission').objects.using(using)
    warehouses = apps.get_model('warehouse', 'Warehouse').objects.using(using)
    access_model = apps.get_model('warehouse', 'WarehouseAccess')
    access = access_model.objects.using(using)

    # post_migrate создаёт права после выполнения миграций, поэтому добавляем их здесь.
    content_type, _ = content_types.get_or_create(app_label='warehouse', model='warehouseaccess')
    rights = {}
    for code, label in access_model._meta.permissions:
        rights[code], _ = permissions.get_or_create(content_type=content_type, codename=code, defaults={'name': label})

    saw = warehouses.get(code='saw')
    laser = warehouses.get(code='laser')
    configurations = (
        ('Кладовщик', ((None, tuple(rights)),)),
        ('Главный кладовщик', ()),
        ('Оператор пилы', ((saw, METAL_AT_OWN_WAREHOUSE),)),
        ('Оператор лазера', ((laser, METAL_AT_OWN_WAREHOUSE), (saw, LASER_AT_SAW))),
        ('Руководство', ((None, tuple(rights)),)),
    )
    storekeeper = None
    for name, scopes in configurations:
        parent = storekeeper if name == 'Главный кладовщик' else None
        position, _ = positions.get_or_create(name=name, defaults={'parent': parent})
        if name == 'Кладовщик':
            storekeeper = position
        if position.group_id is None:
            # Свободную одноимённую группу не присваиваем должности автоматически.
            position.group = groups.create(name=name)
            position.save(update_fields=['group'], using=using)
        group = position.group
        for warehouse, operations in scopes:
            group.permissions.add(*(rights[operation] for operation in operations))
            for operation in operations:
                access.get_or_create(position=position, warehouse=warehouse, operation=operation)


class Migration(migrations.Migration):
    dependencies = [
        ('warehouse', '0014_inventorysession_warehouse_open_inventory_has_author'),
    ]

    operations = [
        migrations.RunPython(configure_positions, migrations.RunPython.noop),
    ]

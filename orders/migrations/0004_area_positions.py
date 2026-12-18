from django.db import migrations


def seed_area_positions(apps, schema_editor):
    alias = schema_editor.connection.alias
    positions = apps.get_model('custom_user', 'Position').objects.using(alias)
    areas = apps.get_model('equipment', 'ProductionArea').objects.using(alias)
    links = apps.get_model('orders', 'AreaPosition').objects.using(alias)
    for name, code in (('Оператор лазера', 'laser_cutting'), ('Оператор пилы', 'preparation')):
        position = positions.filter(name=name).first()
        area = areas.filter(code=code).first()
        if position and area:
            links.get_or_create(position_id=position.pk, area_id=area.pk)


class Migration(migrations.Migration):
    dependencies = [('orders', '0003_order_roles')]
    operations = [migrations.RunPython(seed_area_positions, migrations.RunPython.noop)]

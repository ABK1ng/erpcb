from django.db import migrations


AREAS = (
    ('preparation', 'Заготовительный участок'),
    ('laser_cutting', 'Лазерная резка'),
    ('bending', 'Гибка'),
    ('tube_cutting', 'Труборез'),
    ('turning', 'Токарный участок'),
    ('milling', 'Фрезерный участок'),
    ('fitting', 'Слесарный участок'),
    ('welding', 'Сварочный участок'),
    ('assembly', 'Сборочный участок'),
    ('electrical', 'Электромонтаж'),
    ('outsourcing', 'Изготовление на стороне'),
)


def seed_production_areas(apps, schema_editor):
    areas = apps.get_model('equipment', 'ProductionArea').objects.using(schema_editor.connection.alias)
    for display_order, (code, name) in enumerate(AREAS, start=1):
        areas.get_or_create(code=code, defaults={'name': name, 'display_order': display_order * 10})


class Migration(migrations.Migration):
    dependencies = [('equipment', '0001_initial')]

    operations = [
        # При откате данных участки могли быть уже переименованы или использованы.
        migrations.RunPython(seed_production_areas, migrations.RunPython.noop),
    ]

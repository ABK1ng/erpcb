from django.db import migrations


def add_sample_goods(apps, schema_editor):
    kind_model = apps.get_model('warehouse', 'GoodsKind')
    nomenclature_model = apps.get_model('warehouse', 'GoodsNomenclature')
    alias = schema_editor.connection.alias
    for name, names in (
        ('Средства защиты', ('Перчатки',)),
        ('Абразивы', (
            'Доводные диски',
            'Диск лепестковый шлифовальный P60',
            'Диск лепестковый шлифовальный P80',
        )),
    ):
        kind, _ = kind_model.objects.using(alias).get_or_create(
            name=name, defaults={'unit': 'pcs', 'is_returnable': False},
        )
        for title in names:
            if not nomenclature_model.objects.using(alias).filter(kind=kind, name=title, spec=None).exists():
                nomenclature_model.objects.using(alias).create(kind=kind, name=title)


class Migration(migrations.Migration):
    dependencies = [('warehouse', '0008_metalmovement_batch_id')]
    operations = [migrations.RunPython(add_sample_goods, migrations.RunPython.noop)]

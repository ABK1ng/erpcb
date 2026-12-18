from django.db import migrations


def seed_aisi_304_grade_match(apps, schema_editor):
    database = schema_editor.connection.alias
    matches = apps.get_model('warehouse', 'MaterialGradeMatch').objects.using(database)
    source_key = '08X18H10'
    # Архивная запись тоже отражает решение пользователя.
    if matches.filter(source_key=source_key).exists():
        return

    marks = apps.get_model('warehouse', 'MaterialMark').objects.using(database)
    target = marks.select_related('material_type').filter(name='AISI 304').first()
    if target is None:
        return

    match, created = matches.get_or_create(
        source_key=source_key,
        is_active=True,
        defaults={
            'source_grade': '08Х18Н10',
            'source_type_id': target.material_type_id,
            'target_mark_id': target.pk,
            'comment': 'Подтверждённое соответствие для складской классификации.',
        },
    )
    if created:
        changes = apps.get_model('warehouse', 'MaterialGradeMatchChange').objects.using(database)
        changes.create(
            match_id=match.pk,
            actor_name='Начальное заполнение справочника',
            action='create',
            after={
                'source_grade': match.source_grade,
                'target_mark': target.name,
                'source_type': target.material_type.name,
                'comment': match.comment,
                'is_active': match.is_active,
            },
        )


class Migration(migrations.Migration):
    dependencies = [('warehouse', '0016_material_grade_matches')]
    # При откате пользователь мог уже отредактировать это правило.
    operations = [migrations.RunPython(seed_aisi_304_grade_match, migrations.RunPython.noop)]

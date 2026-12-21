from django.conf import settings
from django.db import migrations, models


EMPLOYEE_FIELDS = (
    ("goodsmovement", "user_ref", False),
    ("goodspiece", "created_by", True),
    ("inventorysession", "responsible", False),
    ("metalmovement", "user_ref", False),
    ("metalpiece", "created_by", True),
)


def link_employee_accounts(apps, schema_editor):
    using = schema_editor.connection.alias
    user_model = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    user_ids = dict(user_model.objects.using(using).values_list("username", "pk"))
    changes, unresolved = [], []
    # Сопоставляем только точные логины. Не создаём аккаунты по свободному тексту.
    for model_name, field, optional in EMPLOYEE_FIELDS:
        rows = apps.get_model("warehouse", model_name).objects.using(using)
        legacy_field = f"{field}_legacy"
        values = rows.order_by().values_list(legacy_field, flat=True).distinct()
        for value in values:
            if optional and not (value or "").strip():
                continue
            if value not in user_ids:
                unresolved.append(f"{model_name}.{field}={value!r}")
            else:
                changes.append((rows.filter(**{legacy_field: value}), field, user_ids[value]))
    if unresolved:
        details = ", ".join(unresolved[:10])
        raise RuntimeError(
            f"Не удалось сопоставить {len(unresolved)} текстовых значений с логинами: {details}. "
            "Сопоставьте авторов с существующими аккаунтами и повторите миграцию."
        )
    for rows, field, user_id in changes:
        rows.update(**{f"{field}_id": user_id})


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0010_inventory_counts"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RenameField("goodsmovement", "user_ref", "user_ref_legacy"),
        migrations.AlterField(
            "goodsmovement", "user_ref_legacy", models.CharField(max_length=150, null=True),
        ),
        migrations.AddField(
            "goodsmovement", "user_ref", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                null=True, blank=True,
                related_name="goods_movements", verbose_name="сотрудник",
            ),
        ),
        migrations.RenameField("goodspiece", "created_by", "created_by_legacy"),
        migrations.AlterField(
            "goodspiece", "created_by_legacy", models.CharField(max_length=150, null=True, blank=True),
        ),
        migrations.AddField(
            "goodspiece", "created_by", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                null=True, blank=True,
                related_name="created_goods_pieces", verbose_name="создал",
            ),
        ),
        migrations.RenameField("inventorysession", "responsible", "responsible_legacy"),
        migrations.AlterField(
            "inventorysession", "responsible_legacy", models.CharField(max_length=150, null=True),
        ),
        migrations.AddField(
            "inventorysession", "responsible", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                null=True, blank=True,
                related_name="responsible_inventory_sessions", verbose_name="ответственный",
            ),
        ),
        migrations.RenameField("metalmovement", "user_ref", "user_ref_legacy"),
        migrations.AlterField(
            "metalmovement", "user_ref_legacy", models.CharField(max_length=150, null=True),
        ),
        migrations.AddField(
            "metalmovement", "user_ref", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                null=True, blank=True,
                related_name="metal_movements", verbose_name="сотрудник",
            ),
        ),
        migrations.RenameField("metalpiece", "created_by", "created_by_legacy"),
        migrations.AlterField(
            "metalpiece", "created_by_legacy", models.CharField(max_length=150, null=True, blank=True),
        ),
        migrations.AddField(
            "metalpiece", "created_by", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                null=True, blank=True,
                related_name="created_metal_pieces", verbose_name="создал",
            ),
        ),
        migrations.RunPython(link_employee_accounts, migrations.RunPython.noop),
    ]

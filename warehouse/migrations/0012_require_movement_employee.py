from django.conf import settings
from django.db import migrations, models


def restore_employee_logins(apps, schema_editor):
    using = schema_editor.connection.alias
    user_model = apps.get_model(*settings.AUTH_USER_MODEL.split("."))
    logins = dict(user_model.objects.using(using).values_list("pk", "username"))
    for model_name, field in (
        ("goodsmovement", "user_ref"),
        ("goodspiece", "created_by"),
        ("inventorysession", "responsible"),
        ("metalmovement", "user_ref"),
        ("metalpiece", "created_by"),
    ):
        rows = apps.get_model("warehouse", model_name).objects.using(using)
        legacy_field = f"{field}_legacy"
        rows.filter(**{f"{field}__isnull": True}).update(**{legacy_field: ""})
        ids = rows.exclude(**{f"{field}__isnull": True}).order_by().values_list(f"{field}_id", flat=True).distinct()
        for user_id in ids:
            rows.filter(**{f"{field}_id": user_id}).update(**{legacy_field: logins[user_id]})


class Migration(migrations.Migration):
    dependencies = [
        ("warehouse", "0011_link_employee_accounts"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, restore_employee_logins),
        migrations.RemoveField("goodsmovement", "user_ref_legacy"),
        migrations.AlterField(
            "goodsmovement", "user_ref", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                related_name="goods_movements", verbose_name="сотрудник",
            ),
        ),
        migrations.RemoveField("goodspiece", "created_by_legacy"),
        migrations.RemoveField("inventorysession", "responsible_legacy"),
        migrations.AlterField(
            "inventorysession", "responsible", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                related_name="responsible_inventory_sessions", verbose_name="ответственный",
            ),
        ),
        migrations.RemoveField("metalmovement", "user_ref_legacy"),
        migrations.AlterField(
            "metalmovement", "user_ref", models.ForeignKey(
                settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                related_name="metal_movements", verbose_name="сотрудник",
            ),
        ),
        migrations.RemoveField("metalpiece", "created_by_legacy"),
    ]

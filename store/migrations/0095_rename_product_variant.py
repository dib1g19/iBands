from importlib import import_module

from django.db import migrations, models


# PostgreSQL tracks the trigger tables by ID, but the two packing functions
# also refer to the table by name in their queries and TG_TABLE_NAME checks.
old_guards = import_module("store.migrations.0093_retire_catalog_codes").old_functions.replace(
    "physical_item_id", "inventory_item_id"
)


def rename_permissions(apps, schema_editor, old, new):
    permissions = apps.get_model("auth", "Permission").objects.using(schema_editor.connection.alias)
    for action in ("add", "change", "delete", "view"):
        permissions.filter(
            content_type__app_label="store", content_type__model__in=(old, new), codename=f"{action}_{old}"
        ).update(codename=f"{action}_{new}", name=f"Can {action} Product variant")


def forwards(apps, schema_editor):
    rename_permissions(apps, schema_editor, "productitem", "productvariant")


def backwards(apps, schema_editor):
    rename_permissions(apps, schema_editor, "productvariant", "productitem")


class Migration(migrations.Migration):
    dependencies = [("store", "0094_rename_inventory_item")]
    operations = [
        migrations.RenameModel("ProductItem", "ProductVariant"),
        migrations.RenameIndex("productvariant", "store_produ_product_fdc448_idx", "store_produ_product_95e101_idx"),
        migrations.RenameIndex("productvariant", "store_produ_product_af3479_idx", "store_produ_product_a7e46e_idx"),
        migrations.AlterField(
            model_name="productvariant", name="device_models",
            field=models.ManyToManyField(blank=True, related_name="product_variants", to="store.devicemodel"),
        ),
        migrations.RunSQL(old_guards.replace("store_productitem", "store_productvariant"), old_guards),
        migrations.RunPython(forwards, backwards),
    ]

from django.db import migrations


def rename_permissions(apps, schema_editor, old, new):
    permissions = apps.get_model("auth", "Permission").objects.using(schema_editor.connection.alias)
    for action in ("add", "change", "delete", "view"):
        permissions.filter(
            content_type__app_label="store", content_type__model__in=("physicalitem", "inventoryitem"),
            codename=f"{action}_{old}item",
        ).update(codename=f"{action}_{new}item", name=f"Can {action} {new} item")


def forwards(apps, schema_editor):
    rename_permissions(apps, schema_editor, "physical", "inventory")


def backwards(apps, schema_editor):
    rename_permissions(apps, schema_editor, "inventory", "physical")


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("store", "0093_retire_catalog_codes"),
    ]
    operations = [
        migrations.RenameModel("PhysicalItem", "InventoryItem"),
        migrations.RunPython(forwards, backwards),
    ]

from django.db import migrations


def check_corrections_transferred(apps, schema_editor):
    # The transferred movements keep stable references for the later Free Sample Report import:
    # uuid5(NAMESPACE_URL, f"ibands/FreeSampleReport/Stock Correction/{iso_date}/{order_type}/{item_no}").
    rows = apps.get_model("store", "BoughtHistoryRow").objects.using(schema_editor.connection.alias)
    if rows.filter(correction__isnull=False).exists():
        raise RuntimeError(
            "Reconcile the posted Bought corrections with the Free Sample Report before removing their links."
        )


class Migration(migrations.Migration):
    dependencies = [("store", "0097_bought_report")]

    operations = [
        migrations.RunPython(check_corrections_transferred, migrations.RunPython.noop),
        migrations.RemoveField(model_name="boughthistoryrow", name="correction"),
    ]

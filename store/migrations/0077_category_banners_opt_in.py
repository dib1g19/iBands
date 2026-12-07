from django.db import migrations, models


def disable_existing_banners(apps, schema_editor):
    category = apps.get_model("store", "Category")
    category.objects.using(schema_editor.connection.alias).filter(show_banner=True).update(show_banner=False)


class Migration(migrations.Migration):
    dependencies = [("store", "0076_category_family_option_label")]

    operations = [
        migrations.AlterField(
            model_name="category",
            name="show_banner",
            field=models.BooleanField(default=False, verbose_name="Показвай банера в категория"),
        ),
        migrations.RunPython(disable_existing_banners, migrations.RunPython.noop),
    ]

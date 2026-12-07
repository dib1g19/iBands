from django.db import migrations, models


def preserve_named_family_text(apps, schema_editor):
    categories = apps.get_model("store", "Category").objects.using(schema_editor.connection.alias)
    categories.filter(is_color_family=True).exclude(family_option_label="").update(family_option_display="text")


class Migration(migrations.Migration):
    dependencies = [("store", "0077_category_banners_opt_in")]

    operations = [
        migrations.AddField(
            model_name="category",
            name="family_option_display",
            field=models.CharField(
                max_length=6, choices=[("photos", "Photos"), ("text", "Text")], default="photos", db_default="photos",
                help_text="How options appear on this family's product pages.",
            ),
        ),
        migrations.RunPython(preserve_named_family_text, migrations.RunPython.noop),
    ]

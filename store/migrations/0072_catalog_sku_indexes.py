from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models
from django.db.models.functions import Upper


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("store", "0071_catalog_search_tokens")]

    operations = [
        migrations.RunSQL("SET lock_timeout = '2s'", "RESET lock_timeout"),
        migrations.RunSQL("SET statement_timeout = '60s'", "RESET statement_timeout"),
        AddIndexConcurrently(
            model_name="product",
            index=models.Index(Upper("sku"), name="product_upper_sku_idx"),
        ),
        AddIndexConcurrently(
            model_name="productitem",
            index=models.Index(Upper("sku"), name="productitem_upper_sku_idx"),
        ),
        AddIndexConcurrently(
            model_name="product",
            index=models.Index(
                fields=["category", "slug", "sku"], condition=models.Q(status="published"),
                name="product_public_path_idx",
            ),
        ),
        migrations.RunSQL("RESET statement_timeout", "SET statement_timeout = '60s'"),
        migrations.RunSQL("RESET lock_timeout", "SET lock_timeout = '2s'"),
    ]

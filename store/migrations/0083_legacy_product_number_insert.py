from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("store", "0082_inventory_numbers")]
    operations = [
        # Workers from before the inventory release insert a SKU without a Product No.
        migrations.RunSQL(
            """
            CREATE FUNCTION store_default_product_number() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                NEW.product_no := NEW.sku;
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER store_product_number_from_legacy_sku BEFORE INSERT ON store_product
            FOR EACH ROW WHEN (NEW.product_no IS NULL)
            EXECUTE FUNCTION store_default_product_number();
            """,
            """
            DROP TRIGGER store_product_number_from_legacy_sku ON store_product;
            DROP FUNCTION store_default_product_number();
            """,
        ),
    ]

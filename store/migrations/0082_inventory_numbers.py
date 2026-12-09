from collections import Counter

from django.db import migrations, models


def populate_product_numbers(apps, schema_editor):
    products = apps.get_model("store", "Product").objects.using(schema_editor.connection.alias)
    rows = list(products.only("id", "sku").order_by("id"))
    prefixes = Counter(row.sku.partition(" - ")[0].strip() for row in rows)
    # Reserve existing codes so shortening one SKU cannot take another product's number.
    existing = {row.sku for row in rows}
    for row in rows:
        number = row.sku.partition(" - ")[0].strip()
        row.product_no = number if number and prefixes[number] == 1 and number not in existing else row.sku
    products.bulk_update(rows, ["product_no"], batch_size=500)


# Check the final state so the admin can move a number from a parent to its first
# variant (or back) in the same transaction. Stock updates do not fire these triggers.
GUARDS = """
CREATE FUNCTION store_check_inventory_number() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parent_id bigint;
    number text;
BEGIN
    IF TG_TABLE_NAME = 'store_product' THEN
        SELECT id, item_no INTO parent_id, number FROM store_product WHERE id = NEW.id;
    ELSE
        SELECT product_id, sku INTO parent_id, number FROM store_productitem WHERE id = NEW.id;
    END IF;
    IF parent_id IS NULL THEN RETURN NULL; END IF;
    PERFORM id FROM store_product WHERE id = parent_id FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM store_product WHERE id = parent_id AND NULLIF(item_no, '') IS NOT NULL)
       AND EXISTS (SELECT 1 FROM store_productitem WHERE product_id = parent_id) THEN
        RAISE EXCEPTION 'Enter the Item No. on each variant for this product.' USING ERRCODE = '23514';
    END IF;
    IF NULLIF(number, '') IS NOT NULL THEN
        PERFORM pg_advisory_xact_lock(hashtextextended('store inventory item:' || number, 0));
        IF EXISTS (SELECT 1 FROM store_product WHERE item_no = number)
           AND EXISTS (SELECT 1 FROM store_productitem WHERE sku = number) THEN
            RAISE EXCEPTION 'Item No. is already assigned.' USING ERRCODE = '23505';
        END IF;
    END IF;
    RETURN NULL;
END;
$$;
CREATE CONSTRAINT TRIGGER store_product_inventory_guard AFTER INSERT OR UPDATE OF item_no ON store_product
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION store_check_inventory_number();
CREATE CONSTRAINT TRIGGER store_variant_inventory_guard AFTER INSERT OR UPDATE OF product_id, sku ON store_productitem
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION store_check_inventory_number();
"""


class Migration(migrations.Migration):
    dependencies = [("store", "0081_remember_card_shipping_reward")]
    operations = [
        migrations.AddField("product", "product_no", models.CharField("Product No.", max_length=50, null=True)),
        migrations.AddField("product", "item_no", models.CharField(
            "Item No.", max_length=64, unique=True, null=True, blank=True,
            help_text="For a product sold without variants. Otherwise enter an Item No. on each product item.",
        )),
        migrations.AlterField("productitem", "sku", models.CharField(
            "Item No.", max_length=64, unique=True, null=True, blank=True,
        )),
        migrations.RunPython(populate_product_numbers, migrations.RunPython.noop),
        migrations.AlterField("product", "product_no", models.CharField("Product No.", max_length=50, unique=True)),
        migrations.RunSQL(GUARDS, """
            DROP TRIGGER store_variant_inventory_guard ON store_productitem;
            DROP TRIGGER store_product_inventory_guard ON store_product;
            DROP FUNCTION store_check_inventory_number();
        """),
    ]

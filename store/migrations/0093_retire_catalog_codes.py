from importlib import import_module

import django.db.models.functions.text
from django.db import migrations, models


previous = import_module("store.migrations.0092_catalog_inventory_fields")
product_guards = import_module("store.migrations.0087_bundle_packing").bundle_guard
variant_guards = import_module("store.migrations.0088_variant_bundle_packing").Migration.operations[-1].sql

# Keep the original indexed foreign keys and rename them once both workers and
# the database agree. PostgreSQL updates column references in trigger events,
# but PL/pgSQL statements inside trigger functions must be updated explicitly.
PREPARE = """
SET LOCAL lock_timeout = '3s';
LOCK TABLE store_product, store_productitem IN ACCESS EXCLUSIVE MODE;
SET CONSTRAINTS ALL IMMEDIATE;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM store_product WHERE physical_item_id IS DISTINCT FROM inventory_item_id)
       OR EXISTS (SELECT 1 FROM store_productitem WHERE physical_item_id IS DISTINCT FROM inventory_item_id)
    THEN RAISE EXCEPTION 'Inventory links differ. Stop the catalog migration.'; END IF;
END $$;
""" + previous.COPY_CODES + """
DROP TRIGGER store_product_number_from_legacy_sku ON store_product;
DROP FUNCTION store_default_product_number();
DROP TRIGGER sync_inventory_link ON store_product;
DROP TRIGGER sync_inventory_link ON store_productitem;
DROP FUNCTION store_sync_inventory_link();
DROP TRIGGER store_product_inventory_guard ON store_product;
DROP TRIGGER store_variant_packing_guard ON store_productitem;
ALTER TABLE store_product DROP COLUMN inventory_item_id;
ALTER TABLE store_productitem DROP COLUMN inventory_item_id;
"""


def function_definition(sql):
    definition = sql.strip().split("CREATE CONSTRAINT TRIGGER", 1)[0]
    return definition.replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")


old_functions = function_definition(product_guards) + function_definition(variant_guards)
GUARDS = old_functions.replace("physical_item_id", "inventory_item_id") + """
CREATE CONSTRAINT TRIGGER store_product_inventory_guard AFTER INSERT OR UPDATE OF inventory_item_id ON store_product
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION store_check_inventory_number();
CREATE CONSTRAINT TRIGGER store_variant_packing_guard AFTER INSERT OR UPDATE OF inventory_item_id ON store_productitem
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION store_check_variant_packing();
"""

# 0092 kept the original codes in the alias table and allowed a NULL SKU.
RESTORE = """
SET CONSTRAINTS ALL IMMEDIATE;
UPDATE store_product p SET sku = a.code FROM store_catalogcodealias a
WHERE a.product_id = p.id AND NOT a.was_item_no;
UPDATE store_product p SET item_no = a.code FROM store_catalogcodealias a
WHERE a.product_id = p.id AND a.was_item_no;
UPDATE store_productitem v SET sku = a.code FROM store_catalogcodealias a
WHERE a.variant_id = v.id;
""" + old_functions + previous.BRIDGE + import_module("store.migrations.0083_legacy_product_number_insert").Migration.operations[0].sql


class Migration(migrations.Migration):
    dependencies = [("store", "0092_catalog_inventory_fields")]
    operations = [
        migrations.SeparateDatabaseAndState(state_operations=[
            migrations.AlterField(model_name="product", name="sku",
                                  field=models.CharField(max_length=50, unique=True, null=True, verbose_name="SKU")),
        ]),
        migrations.RunSQL(PREPARE, RESTORE),
        migrations.AlterModelOptions(
            name='product',
            options={'ordering': ['product_no'], 'verbose_name_plural': 'Products'},
        ),
        migrations.RemoveIndex(
            model_name='product',
            name='product_upper_sku_idx',
        ),
        migrations.RemoveIndex(
            model_name='product',
            name='product_public_path_idx',
        ),
        migrations.RemoveIndex(
            model_name='productitem',
            name='productitem_upper_sku_idx',
        ),
        migrations.RenameField(
            model_name='product',
            old_name='physical_item',
            new_name='inventory_item',
        ),
        migrations.RenameField(
            model_name='productitem',
            old_name='physical_item',
            new_name='inventory_item',
        ),
        migrations.RemoveField(
            model_name='product',
            name='item_no',
        ),
        migrations.RemoveField(
            model_name='product',
            name='sku',
        ),
        migrations.RemoveField(
            model_name='productitem',
            name='sku',
        ),
        migrations.AddIndex(
            model_name='product',
            index=models.Index(django.db.models.functions.text.Upper('product_no'), name='product_upper_no_idx'),
        ),
        migrations.AddIndex(
            model_name='product',
            index=models.Index(condition=models.Q(('status', 'published')), fields=['category', 'slug', 'id'], name='product_public_path_idx'),
        ),
        # PostgreSQL keeps the trigger events attached when their columns are
        # renamed back. RESTORE reinstates their original function bodies.
        migrations.RunSQL(GUARDS, migrations.RunSQL.noop),
    ]

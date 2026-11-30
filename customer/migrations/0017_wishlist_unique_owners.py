from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("customer", "0016_pickup")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '2s'", migrations.RunSQL.noop),
        migrations.RunSQL("SET LOCAL statement_timeout = '30s'", migrations.RunSQL.noop),
        migrations.RunSQL(
            "LOCK TABLE customer_wishlist IN SHARE ROW EXCLUSIVE MODE",
            migrations.RunSQL.noop,
        ),
        migrations.RunSQL(
            """
            DELETE FROM customer_wishlist AS duplicate
            USING (
                SELECT id, row_number() OVER (
                    PARTITION BY user_id, CASE WHEN user_id IS NULL THEN wishlist_id END, product_id
                    ORDER BY id
                ) AS ordinal
                FROM customer_wishlist
                WHERE user_id IS NOT NULL OR wishlist_id IS NOT NULL
            ) AS ranked
            WHERE duplicate.id = ranked.id AND ranked.ordinal > 1
            """,
            migrations.RunSQL.noop,
        ),
        migrations.AddConstraint(
            model_name="wishlist",
            constraint=models.UniqueConstraint(fields=("user", "product"), name="wishlist_user_product_uniq"),
        ),
        migrations.AddConstraint(
            model_name="wishlist",
            constraint=models.UniqueConstraint(
                fields=("wishlist_id", "product"), condition=models.Q(user__isnull=True),
                name="wishlist_guest_product_uniq",
            ),
        ),
    ]

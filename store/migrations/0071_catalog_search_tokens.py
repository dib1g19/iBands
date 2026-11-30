from django.contrib.postgres.search import SearchVector, SearchVectorField
from django.db import migrations, models
from django.db.models import F, Func, TextField, Value
from django.db.models.functions import Lower


BULGARIAN_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЍ"


def search_tokens(field):
    source = F(field)
    if field == "description":
        source = Func(
            source, Value(r'<!--(.|\n)*?-->|<([^\"\x27>]|"[^"]*"|\x27[^\x27]*\x27)*>'),
            Value(" "), Value("g"), function="REGEXP_REPLACE",
        )
        source = Func(
            source, Value("&(nbsp|#160|#x[aA]0);|\u00a0"), Value(" "), Value("g"),
            function="REGEXP_REPLACE",
        )
    nfc = Func(source, template="NORMALIZE(%(expressions)s, NFC)")
    cyrillic = Func(nfc, Value(BULGARIAN_UPPER), Value(BULGARIAN_UPPER.lower()), function="TRANSLATE")
    units = Func(
        Lower(cyrillic), Value(r"(?<=[0-9])[[:space:]]*(мм|mm)(?![[:alnum:]_А-Яа-яЍѝ])"),
        Value(" mm"), Value("g"), function="REGEXP_REPLACE", output_field=TextField(),
    )
    spaced = Func(units, Value(r"[[:space:]]+"), Value(" "), Value("g"),
                  function="REGEXP_REPLACE", output_field=TextField())
    model_names = Func(spaced, Value(r"\mwatch series (?=[0-9])"), Value("watch "), Value("g"),
                function="REGEXP_REPLACE", output_field=TextField())
    return models.GeneratedField(
        db_persist=True, expression=SearchVector(model_names, config="simple"),
        output_field=SearchVectorField(),
    )


def add_vectors(apps, schema_editor):
    # PostgreSQL rewrites the table once when both stored columns share one ALTER.
    product = apps.get_model("store", "Product")
    clauses = []
    params = []
    for name, source in (("catalog_description_tokens", "description"), ("catalog_title_tokens", "name")):
        field = search_tokens(source)
        field.contribute_to_class(product, name)
        expression, values = field.generated_sql(schema_editor.connection)
        params.extend(values)
        column = schema_editor.quote_name(name)
        clauses.append(f"ADD COLUMN {column} tsvector GENERATED ALWAYS AS ({expression}) STORED")
    table = schema_editor.quote_name(product._meta.db_table)
    schema_editor.execute(f"ALTER TABLE {table} " + ", ".join(clauses), params)


def remove_vectors(apps, schema_editor):
    schema_editor.execute("SET LOCAL lock_timeout = '2s'")
    schema_editor.execute(
        'ALTER TABLE "store_product" DROP COLUMN "catalog_description_tokens", DROP COLUMN "catalog_title_tokens"'
    )


class Migration(migrations.Migration):
    dependencies = [("store", "0070_pickup")]

    operations = [
        migrations.RunSQL("SET LOCAL lock_timeout = '2s'", migrations.RunSQL.noop),
        migrations.RunSQL("SET LOCAL statement_timeout = '30s'", migrations.RunSQL.noop),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunPython(add_vectors, remove_vectors),
            ],
            state_operations=[
                migrations.AddField(
                    model_name="product",
                    name="catalog_description_tokens",
                    field=search_tokens("description"),
                ),
                migrations.AddField(
                    model_name="product",
                    name="catalog_title_tokens",
                    field=search_tokens("name"),
                ),
            ],
        ),
    ]

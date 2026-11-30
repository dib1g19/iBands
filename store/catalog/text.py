from django.db.models import F, Func, TextField, Value
from django.db.models.functions import Lower

BULGARIAN_UPPER = "АБВГДЕЖЗИЙКЛМНОПРСТУФХЦЧШЩЪЬЮЯЍ"


def search_text(field, *, keep_series=False):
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
    if keep_series:
        return spaced
    return Func(spaced, Value(r"\mwatch series (?=[0-9])"), Value("watch "), Value("g"),
                function="REGEXP_REPLACE", output_field=TextField())

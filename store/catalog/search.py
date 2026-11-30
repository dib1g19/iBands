import re
from unicodedata import normalize

from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db.models import Case, Exists, F, Func, OuterRef, Q, Subquery, TextField, Value, When

from store.catalog.text import search_text
from store.models import Product, ProductItem

ALIASES = (
    ("каишка", "каишки", "kaishka", "strap", "straps", "band", "bands"),
    ("силикон", "силиконов", "силиконова", "силиконови", "silicone"),
    ("apple", "aple"),
)
UNITS = r"(?<=[0-9])\s*(?:мм|mm)\b"
TOKEN = re.compile(r"[^\W_]+")
STOP_WORDS = {"за", "for", "на", "the"}
MODEL = re.compile(
    r"\b(?:iphone|(?:apple |galaxy )?watch|galaxy) (?:series |s)?\d+\b(?! mm\b)"
    r"(?: (?:pro|max|plus|mini|ultra|se|fe|classic)\b)*"
)
SMARTWATCH_MODEL = re.compile(r"\bv\d+\+? (?:pro|max|plus|ultra)(?: (?:pro|max|plus|ultra))*\b")


def folded(text):
    text = normalize("NFC", text).lower()
    text = re.sub(r"\bwatch series (?=[0-9])", "watch ", text)
    return " ".join(re.sub(UNITS, " mm", text).split())


def tokens(text):
    return tuple(dict.fromkeys(word for word in TOKEN.findall(folded(text)) if word not in STOP_WORDS))


def sku_lookup(query):
    ids = Product.objects.filter(sku__iexact=query).order_by().values("pk").union(
        ProductItem.objects.filter(sku__iexact=query).order_by().values("product_id"),
        all=True,
    )
    return Q(pk__in=ids)


def device_tokens(field, *, keep_series=False):
    # PostgreSQL can index a slash-separated generation list as one token.
    words = Func(search_text(field, keep_series=keep_series), Value("/"), Value(" "),
                 function="REPLACE", output_field=TextField())
    return SearchVector(words, config="simple")


def search_products(products, query, taxonomy, *, prefix=False, rank=False, suggest_devices=False):
    words = tokens(query)
    sku = sku_lookup(query)
    products = products.annotate(suggested_device=Value(None, output_field=TextField()))
    if not words:
        return products.filter(sku).annotate(search_rank=Value(0))
    products = products.alias(
        search_name=search_text("name"),
        search_title=F("catalog_title_tokens"),
    )
    if not prefix:
        products = products.alias(search_description=F("catalog_description_tokens"))

    category_words = {
        pk: set(tokens(" ".join(taxonomy.categories[item].title for item in branch)))
        for pk, branch in taxonomy.ancestors.items()
    }
    matches = Q()
    strong = Q()
    device_terms = None
    for index, word in enumerate(words):
        variants = next((group for group in ALIASES if word in group), (word,))
        partial = word.isalpha() and index == len(words) - 1 and len(word) >= (2 if prefix else 4)
        term = SearchQuery(variants[0], config="simple")
        for variant in variants[1:]:
            term |= SearchQuery(variant, config="simple")
        if partial:
            term |= SearchQuery(f"{word}:*", config="simple", search_type="raw")
        category_ids = [
            pk for pk, names in category_words.items()
            if names.intersection(variants) or (partial and any(name.startswith(word) for name in names))
        ]
        direct = Q(search_title=term) | Q(category_id__in=category_ids)
        device_terms = term if device_terms is None else device_terms & term
        if not prefix:
            direct |= Q(Exists(ProductItem.objects.filter(
                product_id=OuterRef("pk"),
            ).alias(device_text=device_tokens("device_models__name")).filter(
                device_text=term,
            )))
        strong &= direct
        matches &= direct if prefix else direct | Q(search_description=term)
    normalized = folded(query)
    model = MODEL.search(normalized) or SMARTWATCH_MODEL.search(normalized)
    if model and not prefix:
        phrase = model.group()
        literal = re.escape(phrase).replace(r"\ ", " ")
        suffix = "pro|max|plus|mini|ultra|se|fe|classic|mm"
        pattern = rf"\m{literal}\M(?! ({suffix})\M)"
        category_ids = [
            pk for pk, branch in taxonomy.ancestors.items()
            if re.search(rf"\b{literal}\b(?! ({suffix})\b)",
                         folded(" ".join(taxonomy.categories[item].title for item in branch)))
        ]
        products = products.alias(search_body=search_text("description"))
        device_pattern = pattern
        watch = re.fullmatch(r"(?:apple )?watch (\d+)", phrase)
        if watch:
            # Verified device names can list several generations before a shared case size.
            series = rf"\mseries (?:[0-9]+/)*{watch[1]}(?:/[0-9]+|/se2?)*\M"
            size = re.search(r"\b\d+ mm\b", normalized)
            if size:
                device_pattern = rf"(?:{pattern}|{series}) {size[0]}\M"
            else:
                device_pattern = rf"{pattern}|{series}(?= [0-9]+ mm\M|$)"
        device = ProductItem.objects.filter(product_id=OuterRef("pk")).alias(
            device_text=search_text("device_models__name"),
        ).filter(device_text__regex=device_pattern)
        description = Q(search_body__regex=pattern) & Q(
            search_description=SearchQuery(phrase, config="simple", search_type="phrase"),
        )
        matches &= Q(search_name__regex=pattern) | description | Q(category_id__in=category_ids) | Q(Exists(device))
    if suggest_devices:
        devices = ProductItem.device_models.through.objects.filter(
            productitem__product_id=OuterRef("pk"),
        ).alias(
            device_tokens=device_tokens("devicemodel__name"),
            device_label_tokens=device_tokens("devicemodel__name", keep_series=True),
        ).filter(Q(device_tokens=device_terms) | Q(device_label_tokens=device_terms)).order_by("devicemodel__sort_order", "devicemodel__name")
        products = products.annotate(suggested_device=Subquery(devices.values("devicemodel__name")[:1]))
        matches |= Q(suggested_device__isnull=False)
    products = products.filter(sku | matches)
    if rank:
        products = products.annotate(search_rank=Case(
            When(sku, then=0),
            When(search_name=normalized, then=1),
            When(search_name__startswith=normalized, then=2),
            When(strong, then=3),
            default=4,
        ))
    return products

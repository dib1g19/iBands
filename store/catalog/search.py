import re
from unicodedata import normalize

from django.contrib.postgres.search import SearchQuery, SearchVector
from django.db.models import BigIntegerField, Case, Exists, F, Func, Min, OuterRef, Q, TextField, Value, When

from store.catalog.queries import COLORS, ITEM_DEVICES, matching_items
from store.catalog.text import search_text
from store.models import Color, DeviceModel, Product, ProductVariant

ALIASES = (
    # Product types used in listing titles and categories.
    ("каишка", "каишки", "kaishka", "kaishki", "strap", "straps", "band", "bands"),
    ("калъф", "калъфи", "калъфче", "калъфчета", "kalaf", "kaluf", "kalfi", "kalafche", "kalfche", "case", "cases"),
    ("протектор", "протектори", "protektor", "protektori", "protector", "protectors"),
    ("екран", "екрани", "ekran", "screen", "screens"),
    ("фолио", "фолиа", "folio", "film", "films"),
    ("кабел", "кабели", "kabel", "kabeli", "cable", "cables"),
    ("зарядно", "зарядни", "zaryadno", "zariadno", "zariadni", "charger", "chargers"),
    ("безжичен", "безжична", "безжично", "безжични", "wireless"),
    ("портфейл", "портфейли", "portfeil", "wallet", "wallets"),
    # Materials and finishes are separate from product types.
    ("силикон", "силиконов", "силиконова", "силиконово", "силиконови", "silikon", "silikonova", "silikonovi", "silicone"),
    ("кожа", "кожен", "кожена", "кожено", "кожени", "kozha", "kozhena", "kozheni", "leather"),
    ("найлон", "найлонов", "найлонова", "найлоново", "найлонови", "naylon", "naylonova", "nylon"),
    ("текстил", "текстилен", "текстилна", "текстилно", "текстилни", "tekstilni", "textile", "textiles"),
    ("стомана", "стоманен", "стоманена", "стоманено", "стоманени", "stomana", "steel"),
    ("неръждаем", "неръждаема", "неръждаемо", "неръждаеми", "nerazhdaema", "stainless"),
    ("титан", "титанов", "титанова", "титаново", "титанови", "titanov", "titanium"),
    ("стъкло", "стъклен", "стъклена", "стъклено", "стъклени", "staklo", "staklen", "glass"),
    ("apple", "aple"),
)
COLOUR_ALIASES = (
    ("черен", "черна", "черно", "черни", "cheren", "cherna", "black"),
    ("бял", "бяла", "бяло", "бели", "byal", "byala", "white"),
    ("син", "синя", "синьо", "сини", "sinya", "sinyo", "blue"),
    ("сив", "сива", "сиво", "сиви", "siv", "siva", "gray", "grey"),
    ("червен", "червена", "червено", "червени", "cherven", "chervena", "red"),
    ("зелен", "зелена", "зелено", "зелени", "zelen", "zelena", "green"),
    ("розов", "розова", "розово", "розови", "rozov", "rozova", "pink"),
    ("жълт", "жълта", "жълто", "жълти", "zhalt", "zhalta", "yellow"),
    ("оранжев", "оранжева", "оранжево", "оранжеви", "oranzhev", "orange"),
    ("кафяв", "кафява", "кафяво", "кафяви", "kafyav", "brown"),
    ("лилав", "лилава", "лилаво", "лилави", "lilav", "purple"),
    ("бежов", "бежова", "бежово", "бежови", "bezhov", "beige"),
    ("сребрист", "сребриста", "сребристо", "сребристи", "сребърен", "сребърна", "srebrist", "silver"),
    ("златист", "златиста", "златисто", "златисти", "zlatist", "gold"),
    ("прозрачен", "прозрачна", "прозрачно", "прозрачни", "prozrachen", "clear", "transparent"),
)
ALIASES += COLOUR_ALIASES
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
    ids = Product.objects.filter(product_no__iexact=query).order_by().values("pk").union(
        Product.objects.filter(former_codes__code__iexact=query).order_by().values("pk"),
        ProductVariant.objects.filter(former_codes__code__iexact=query).order_by().values("product_id"),
        ProductVariant.objects.filter(inventory_item__item_no__iexact=query).order_by().values("product_id"),
        Product.objects.filter(inventory_item__item_no__iexact=query).order_by().values("pk"),
        all=True,
    )
    return Q(pk__in=ids)


def device_tokens(field, *, keep_series=False):
    # PostgreSQL can index a slash-separated generation list as one token.
    words = Func(search_text(field, keep_series=keep_series), Value("/"), Value(" "),
                 function="REPLACE", output_field=TextField())
    return SearchVector(words, config="simple")


def search_terms(words, *, prefix):
    for index, word in enumerate(words):
        variants = next((group for group in ALIASES if word in group), (word,))
        partial = word.isalpha() and index == len(words) - 1 and len(word) >= (2 if prefix else 4)
        if len(variants) > 1:
            # Keep each group of catalog words in one PostgreSQL expression.
            alternatives = (*variants, f"{word}:*") if partial else variants
            term = SearchQuery(" | ".join(alternatives), config="simple", search_type="raw")
        else:
            term = SearchQuery(word, config="simple")
            if partial:
                term |= SearchQuery(f"{word}:*", config="simple", search_type="raw")
        yield word, variants, partial, term


def search_products(products, query, taxonomy, *, prefix=False, rank=False):
    words = tokens(query)
    sku = sku_lookup(query)
    if not words:
        return products.filter(sku).annotate(search_rank=Value(0))
    products = products.alias(
        search_name=search_text("name"),
        search_title=F("catalog_title_tokens"),
    )
    if not prefix:
        products = products.alias(search_description=F("catalog_description_tokens"))
        device_models = DeviceModel.objects.alias(device_text=device_tokens("name"))

    category_words = {
        pk: set(tokens(" ".join(taxonomy.categories[item].title for item in branch)))
        for pk, branch in taxonomy.ancestors.items()
    }
    matches = Q()
    strong = Q()
    families = {pk for pk in taxonomy.paths if taxonomy.categories[pk].is_color_family}
    palette = {
        pk: set(tokens(" ".join(names)))
        for pk, *names in Color.objects.values_list("pk", "name_en", "name_bg", "group__name_en", "group__name_bg")
    } if families else {}
    colour_results = set()
    for word, variants, partial, term in search_terms(words, prefix=prefix):
        category_ids = [
            pk for pk, names in category_words.items()
            if names.intersection(variants) or (partial and any(name.startswith(word) for name in names))
        ]
        direct = Q(search_title=term) | Q(category_id__in=category_ids)
        colour_ids = [pk for pk, names in palette.items() if names.intersection(variants)
                      or (partial and any(name.startswith(word) for name in names))]
        # A family name such as Rose Gold may itself contain a colour word.
        shade_families = families.difference(category_ids)
        if shade_families and (colour_ids or variants in COLOUR_ALIASES):
            assigned = Q(pk__in=COLORS.objects.filter(color_id__in=colour_ids).values("product_id"))
            in_family = Q(category_id__in=shade_families)
            direct |= in_family & assigned
            matches &= ~in_family | assigned | Q(search_title=term)
            colour_results.update(shade_families)
        if not prefix:
            # Match device names before joining the variants that share them.
            device_ids = device_models.filter(device_text=term).values("pk")
            direct |= Q(pk__in=ITEM_DEVICES.objects.filter(
                devicemodel_id__in=device_ids,
            ).values("productvariant__product_id"))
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
        device = ProductVariant.objects.filter(product_id=OuterRef("pk")).alias(
            device_text=search_text("device_models__name"),
        ).filter(device_text__regex=device_pattern)
        description = Q(search_body__regex=pattern) & Q(
            search_description=SearchQuery(phrase, config="simple", search_type="phrase"),
        )
        matches &= Q(search_name__regex=pattern) | description | Q(category_id__in=category_ids) | Q(Exists(device))
    products = products.filter(sku | matches)
    if colour_results and not prefix:
        products = products.annotate(matched_colour=Q(category_id__in=colour_results))
    if rank:
        products = products.annotate(search_rank=Case(
            When(sku, then=0),
            When(search_name=normalized, then=1),
            When(search_name__startswith=normalized, then=2),
            When(strong, then=3),
            default=4,
        ))
    return products


def suggestion_candidates(products, state, taxonomy):
    # Group repeated product labels before limiting candidates. Query device names
    # independently so a model shared by many SKUs cannot crowd out other models.
    results = search_products(products, state.q, taxonomy, prefix=True, rank=True).values_list(
        "name", "category_id",
    ).annotate(rank=Min("search_rank"), first_product_no=Min("product_no")).order_by()
    device_query = None
    for _, _, _, term in search_terms(tokens(state.q), prefix=True):
        device_query = term if device_query is None else device_query & term
    if device_query is not None:
        items = matching_items(state).filter(product_id__in=products.values("pk"))
        devices = DeviceModel.objects.alias(
            device_text=device_tokens("name"),
            device_label=device_tokens("name", keep_series=True),
        ).filter(
            Q(device_text=device_query) | Q(device_label=device_query),
            Exists(ITEM_DEVICES.objects.filter(devicemodel_id=OuterRef("pk"), productvariant__in=items)),
        )
        if state.device:
            devices = devices.filter(pk__in=state.device)
        results = results.union(devices.annotate(
            category_id=Value(None, output_field=BigIntegerField()),
            rank=Value(3), first_product_no=Value(""),
        ).values_list("name", "category_id", "rank", "first_product_no").order_by(), all=True)
    return results.order_by("rank", "first_product_no", "name", "category_id")[:40]

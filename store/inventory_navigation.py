import re

from django.contrib.postgres.aggregates import ArrayAgg
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Substr

from store.models import BundleComponent, InventoryShortcut, InventoryItem, Product, ProductVariant


COLUMNS = {"make": "Make", "item_type": "Type", "color": "Color", "size": "Size"}


def excel_shortcuts(grid):
    """Read the section headings and their family columns, stopping before the workbook legend."""
    labels = {}
    if not grid:
        return labels
    prefix = None
    for column, value in enumerate(grid[0]):
        heading = str(value or "").strip()
        section = re.fullmatch(r"([1-9])00\s*[-–]\s*(.+)", heading)
        if not prefix and not section:
            continue
        if heading and not section:
            break
        if section:
            prefix = section[1]
            labels[prefix] = section[2].strip()
        for row in grid[1:]:
            if column >= len(row):
                continue
            family = re.fullmatch(r"([1-9][0-9]{2})\s*[-–]\s*(.+)", str(row[column] or "").strip())
            if family and family[1].startswith(prefix):
                labels.setdefault(family[1], family[2].strip())
    return labels


def save_shortcuts(labels):
    InventoryShortcut.objects.bulk_create(
        [InventoryShortcut(prefix=prefix, label=label) for prefix, label in labels.items()],
        update_conflicts=True, unique_fields=["prefix"], update_fields=["label"],
    )


def browse_inventory(params):
    rows = InventoryItem.objects.all()
    families = sorted(code for code in rows.order_by().values_list(Substr("group_no", 1, 3), flat=True).distinct()
                      if re.fullmatch(r"[1-9][0-9]{2}", code))
    labels = dict(InventoryShortcut.objects.values_list("prefix", "label"))
    sections = sorted({code[0] for code in families})
    section = params.get("section", "")
    family = params.get("family", "")
    if family in families:
        section = family[0]
    else:
        family = ""
    if section not in sections:
        section = ""
    if section:
        rows = rows.filter(group_no__startswith=family or section)

    query = params.get("q", "").strip()
    if query:
        rows = rows.filter(Q(item_no__icontains=query) | Q(group_no__icontains=query) | Q(description__icontains=query) |
                           Q(make__icontains=query) | Q(item_type__icontains=query) | Q(color__icontains=query) |
                           Q(size__icontains=query))
    linked = params.get("linked", "")
    if linked in ("yes", "no"):
        has_link = (Exists(Product.objects.filter(inventory_item_id=OuterRef("pk"))) |
                    Exists(ProductVariant.objects.filter(inventory_item_id=OuterRef("pk"))) |
                    Exists(BundleComponent.objects.filter(item_id=OuterRef("pk"))))
        rows = rows.filter(has_link if linked == "yes" else ~has_link)

    # Each menu shows the values available after applying the other column filters.
    active = {field: params[field] for field in COLUMNS if params.get(field)}
    options = rows.aggregate(**{
        field + "_options": ArrayAgg(field, distinct=True, filter=~Q(**{field: ""}) & Q(**{
            key: value for key, value in active.items() if key != field
        })) for field in COLUMNS
    })
    menus = []
    for field, label in COLUMNS.items():
        values = set(options[field + "_options"] or [])
        if field in active:
            values.add(active[field])
        menus.append((field, label, active.get(field, ""), sorted(values, key=lambda v: (v.casefold(), v))))
    return rows.filter(**active).order_by("group_no", "item_no"), {
        "sections": [(code, labels.get(code, "")) for code in sections],
        "families": [(code, labels.get(code, "")) for code in families if section and code.startswith(section)],
        "section": section, "family": family, "menus": menus, "linked": linked,
        "has_filters": bool(section or active or linked or query),
    }

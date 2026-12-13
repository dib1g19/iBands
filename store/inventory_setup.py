"""Set up a product from the Inventory List rows sharing its Product No.."""
from collections import defaultdict

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse

from store.inventory_review import model_key, size_key
from store.models import DeviceModel, PhysicalItem, Product, ProductItem, Size


def variant_label(variant):
    names = [str(d) for d in variant.device_models.all()]
    if variant.size_id:
        names.append(str(variant.size))
    return " · ".join(names) or f"Variant #{variant.pk}"


def suggested_models(item, devices):
    """Only preselect a model group when every Excel fit has one catalog match."""
    parts = [part.strip() for part in item.size.split("|")]
    if not all(parts):
        return []
    by_name = defaultdict(set)
    for pk, label in devices:
        key = model_key(label, item.make)
        by_name[key].add(pk)
        if item.make.casefold() == "samsung" and label.casefold().startswith("samsung galaxy "):
            by_name[key.removeprefix("galaxy")].add(pk)
    models = set()
    for part in parts:
        matches = by_name[model_key(part, item.make)]
        if len(matches) != 1:
            return []
        models.update(matches)
    return sorted(models)


def setup_form(items, product, simple, variants, data):
    form = forms.Form(data)
    if not product:
        common = [getattr(items[0], attr) for attr in ("make", "item_type", "color")
                  if len({getattr(item, attr) for item in items}) == 1]
        title = items[0].description if simple else " ".join(filter(None, common))
        form.fields["title"] = forms.CharField(label="Draft product name", max_length=255, initial=title)
    if simple:
        return form, [(items[0], [])]
    sizes = list(Size.objects.values_list("pk", "name"))
    devices = list(DeviceModel.objects.values_list("pk", "name"))
    sizes_only = bool(variants) and all(not v.device_models.all() for v in variants)
    models_only = bool(variants) and all(not v.size_id for v in variants)
    rows = []
    for item in items:
        size, models = f"size_{item.pk}", f"models_{item.pk}"
        size_matches = [pk for pk, label in sizes if size_key(label) == size_key(item.size)]
        fits = suggested_models(item, devices)
        # One Excel column can describe a size or a device. Leave ambiguous values for staff.
        use_size = not models_only and (not fits or sizes_only)
        use_models = not sizes_only and (not size_matches or models_only)
        form.fields[size] = forms.TypedChoiceField(label="Size", choices=[("", "—"), *sizes], coerce=int,
            empty_value=None, required=False, initial=size_matches[0] if use_size and len(size_matches) == 1 else None)
        form.fields[models] = forms.TypedMultipleChoiceField(label="Compatible models", choices=devices, coerce=int,
            required=False, initial=fits if use_models else [])
        rows.append((item, [form[size], form[models]]))
    return form, rows


def plan_variants(items, variants, data, request, editor):
    existing = defaultdict(list)
    previous_codes = {}
    shapes = set()
    for variant in variants:
        if variant.sku:
            previous_codes[variant.sku.casefold()] = variant
        models = [d.pk for d in variant.device_models.all()]
        shapes.add((bool(variant.size_id), bool(models)))
        for model in models or [None]:
            existing[variant.size_id, model].append(variant)
    planned = []
    claimed = {}
    for item in items:
        size, models = data[f"size_{item.pk}"], sorted(set(data[f"models_{item.pk}"]))
        if not size and not models:
            raise ValidationError(f"{item.item_no}: select a size or at least one compatible model.")
        shape = (bool(size), bool(models))
        if shapes and shapes != {shape}:
            raise ValidationError(f"{item.item_no}: use the same variant fields (size, model, or both) across this product.")
        shapes.add(shape)
        overlaps = set()
        for model in models or [None]:
            key = (size, model)
            if key in claimed:
                raise ValidationError(f"{item.item_no}: this size and model overlaps with {claimed[key]}.")
            claimed[key] = item.item_no
            overlaps.update(existing[key])
        target = None
        if overlaps:
            target = next(iter(overlaps))
            if (len(overlaps) != 1 or target.physical_item_id or
                    sorted(d.pk for d in target.device_models.all()) != models or
                    (target.sku and target.sku.casefold() != item.item_no.casefold())):
                raise ValidationError(f"{item.item_no}: this selection overlaps an existing variant. Review the variant on the product.")
            if not editor.has_change_permission(request, target):
                raise PermissionDenied
        previous = previous_codes.get(item.item_no.casefold())
        if previous and previous != target:
            raise ValidationError(f"{item.item_no}: an existing variant already uses this code. Review its size or models on the product.")
        if not target and not editor.has_add_permission(request):
            raise PermissionDenied
        planned.append((item, target, size, models))
    return planned


def product_setup(site, request):
    try:
        with transaction.atomic():
            return _product_setup(site, request)
    except ValidationError as exc:
        messages.error(request, " ".join(exc.messages))
    except (signing.BadSignature, IntegrityError):
        messages.error(request, "The preview or product changed. Open Set up product again.")
    return HttpResponseRedirect(request.get_full_path())


def _product_setup(site, request):
    post = request.POST
    group = post.get("group", "")
    stage = post.get("stage", "start")
    if not group or stage not in ("start", "edit", "preview", "save"):
        raise ValidationError("Select Set up product beside an inventory row.")
    saving = stage == "save"
    items_qs = PhysicalItem.objects.filter(group_no=group)
    products = Product.objects.filter(product_no=group)
    if saving:
        items_qs = items_qs.select_for_update()
        products = products.select_for_update()
    items = list(items_qs.order_by("pk"))
    if not items:
        raise ValidationError(f"No inventory items have Product No. {group}.")
    product = products.first()
    product_admin = site.get_model_admin(Product)
    if not (product_admin.has_change_permission(request, product) if product else product_admin.has_add_permission(request)):
        raise PermissionDenied
    ctx = {**site.each_context(request), "title": "Set up product", "group": group, "product": product}

    def render():
        return TemplateResponse(request, "admin/inventory_setup.html", ctx)

    variants = []
    if product:
        qs = product.items.select_related("size", "physical_item").prefetch_related("device_models").order_by("pk")
        variants = list(qs.select_for_update(of=("self",)) if saving else qs)
        if product.is_mystery_box or product.bundle_components.exists() or product.items.filter(bundle_components__isnull=False).exists():
            ctx["notice"] = "Manage the packing instructions for this product and its variants on the product page."
            return render()
    else:
        conflict = Product.objects.filter(sku=group).first()
        if conflict:
            ctx.update(product=conflict, notice="An existing product uses this inventory row’s Product No. as its previous website code. Review its Product No. before creating a draft.")
            return render()

    mapped = {v.physical_item_id for v in variants}
    original = product.physical_item if product else None
    if original and variants:
        ctx["notice"] = "This product has an Item No. on both the product and its variants. Review the product before adding variants."
        return render()
    pending = [i for i in items if i.pk not in mapped and i != original]
    ctx["linked"] = [(v.physical_item, variant_label(v)) for v in variants if v.physical_item_id]
    if not pending:
        if original:
            ctx["linked"].append((original, "On product"))
        ctx["notice"] = "All inventory items in this group are already linked."
        return render()
    if product and not variants and not original and product.item_no and not any(
        item.item_no.casefold() == product.item_no.casefold() for item in items
    ):
        ctx["notice"] = "The product has a previous website Item No. outside this group. Confirm its inventory link on the product first."
        return render()
    if original:
        pending.insert(0, original)
        ctx["original"] = original
    simple = len(pending) == 1 and not variants
    form, rows = setup_form(pending, product, simple, variants, None if stage == "start" else post)
    ctx.update(form=form, rows=rows, simple=simple)
    signer = signing.Signer(salt=f"store.product_setup.{request.user.pk}")
    if original and original not in items:
        items.append(original)
    state = {f"Item {i.item_no}": [i.pk, i.group_no, i.make, i.item_type, i.color, i.size, i.description] for i in items}
    state["Product " + group] = [product.pk, product.name, product.physical_item_id, product.item_no, product.status] if product else None
    for v in variants:
        state[f"Variant #{v.pk}"] = [v.physical_item_id, v.sku, v.size_id, sorted(d.pk for d in v.device_models.all())]
    ctx["state"] = signer.sign_object(state, compress=True)
    if stage != "start":
        old = signer.unsign_object(post.get("state", ""))
        for key in old.keys() | state.keys():
            if key not in old or key not in state or old[key] != state[key]:
                raise ValidationError(f"{key} changed. Open Set up product again to review this group.")
    if stage in ("start", "edit") or not form.is_valid():
        return render()
    editor = site.get_model_admin(ProductItem)
    try:
        planned = [(pending[0], None, None, [])] if simple else plan_variants(pending, variants, form.cleaned_data, request, editor)
    except ValidationError as exc:
        form.add_error(None, exc)
        return render()
    preview = []
    for (item, target, size, models), (_, fields) in zip(planned, rows):
        labels = []
        if size:
            labels.append(dict(fields[0].field.choices)[size])
        if models:
            model_names = dict(fields[1].field.choices)
            labels.extend(model_names[pk] for pk in models)
        action = "Link to product" if simple else "Link existing variant" if target else "Create variant"
        preview.append((item, action, " · ".join(labels)))
    approval = [state, form.cleaned_data, [[i.pk, action, label] for i, action, label in preview]]
    if not saving:
        ctx.update(preview=preview, approval=signer.sign_object(approval, compress=True))
        return render()
    if signer.unsign_object(post.get("approval", "")) != approval:
        raise ValidationError("The selections differ from the preview. Preview the changes again.")
    if not product:
        product = Product.objects.create(product_no=group, name=form.cleaned_data["title"], status="disabled",
                                         physical_item=pending[0] if simple else None)
        product_admin.log_addition(request, product, "Created draft from Inventory List.")
    elif simple or original:
        Product.objects.filter(pk=product.pk).update(physical_item=pending[0] if simple else None)
        product_admin.log_change(request, product, f"Linked product {group} to inventory Item No. {pending[0].item_no}."
                                 if simple else f"Moved inventory Item No. {original.item_no} to its own variant.")
    if not simple:
        for item, variant, size, models in planned:
            if variant:
                ProductItem.objects.filter(pk=variant.pk).update(physical_item=item)
                editor.log_change(request, variant, f"Linked product {group} to inventory Item No. {item.item_no}.")
            else:
                variant = ProductItem.objects.create(product=product, physical_item=item, size_id=size)
                variant.device_models.set(models)
                editor.log_addition(request, variant, f"Added variant for {item.item_no}.")
    messages.success(request, f"Saved inventory setup for Product No. {group}.")
    return HttpResponseRedirect(reverse("admin:store_product_change", args=[product.pk]))

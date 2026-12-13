"""Staff-initiated catalog changes from Inventory List. Imports never enter this workflow."""
from itertools import chain

from django import forms
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils.html import format_html

from store.models import DeviceModel, PhysicalItem, Product, ProductItem, Size


ACTIONS = {"link": "Link to product", "add": "Add variants", "draft": "Create draft product"}
ROW_LIMIT = 50


def allowed_actions(user):
    return {
        "link": user.has_perm("store.change_product") or user.has_perm("store.change_productitem"),
        "add": user.has_perms(("store.change_product", "store.add_productitem")),
        "draft": user.has_perm("store.add_product"),
    }


def choice_label(variant):
    names = [str(d) for d in variant.device_models.all()]
    if variant.size_id:
        names.append(str(variant.size))
    return " · ".join(names) or f"Variant #{variant.pk}"


def product_link(product):
    return format_html('<a href="{}">{}</a>', reverse("admin:store_product_change", args=[product.pk]), product)


def selected_items(ids, lock):
    key = forms.IntegerField(min_value=1, max_value=2**63 - 1)
    if not 1 <= len(ids) <= ROW_LIMIT:
        raise ValidationError("Select between one and 50 inventory rows on this page.")
    ids = [key.clean(pk) for pk in ids]
    items = PhysicalItem.objects.order_by("pk")
    if lock:
        items = items.select_for_update()
    items = list(items.filter(pk__in=ids))
    if len(items) != len(ids):
        raise ValidationError("The selection changed. Select the inventory rows again.")
    return items


def form_for_choices(action, items, variants, data):
    groups = {item.group_no for item in items}
    initial = {}
    form = forms.Form(data)
    if action == "draft":
        initial["number"] = next(iter(groups)) if len(groups) == 1 else ""
        initial["title"] = items[0].description if len(items) == 1 else " ".join(
            getattr(items[0], attr) for attr in ("make", "item_type", "color")
            if len({getattr(item, attr) for item in items}) == 1
        ).strip()
        form.fields["number"] = forms.CharField(label="Product No.", max_length=50)
        form.fields["title"] = forms.CharField(label="Product name", max_length=255)
    sizes = list(Size.objects.values_list("pk", "name")) if action != "link" else []
    devices = list(DeviceModel.objects.values_list("pk", "name")) if action != "link" else []
    options = [(v.pk, choice_label(v)) for v in variants]
    rows = []
    for item in items:
        fields = []
        if action == "link" and variants:
            name = f"variant_{item.pk}"
            form.fields[name] = forms.ChoiceField(label="Product variant", choices=[("", "Choose a variant"), *options])
            fields.append(form[name])
        elif action != "link":
            size, models = f"size_{item.pk}", f"models_{item.pk}"
            form.fields[size] = forms.ChoiceField(label="Size", choices=[("", "—"), *sizes], required=False)
            form.fields[models] = forms.MultipleChoiceField(label="Compatible models", choices=devices, required=False)
            initial[size] = next((pk for pk, label in sizes if label.casefold() == item.size.casefold()), "")
            fields.extend((form[size], form[models]))
        rows.append((item, fields))
    form.initial.update(initial)
    return form, rows


def review_choices(action, items, product, variants, data, request, site):
    """Validate the entire batch before any catalog write."""
    by_id = {v.pk: v for v in variants}
    shapes = {(bool(v.size_id), bool(v.device_models.all())) for v in variants}
    occupied = {(v.size_id, d): choice_label(v) for v in variants
                for d in ([m.pk for m in v.device_models.all()] or [None])}
    targets = set()
    rows = []
    for item in items:
        if action == "link":
            target = by_id[int(data[f"variant_{item.pk}"])] if variants else product
            if not site.get_model_admin(type(target)).has_change_permission(request, target):
                raise PermissionDenied
            if target.pk in targets or target.physical_item_id not in (None, item.pk) or target.bundle_components.exists():
                raise ValidationError(f"{item.item_no}: this product or variant is already assigned. Review its packing items.")
            targets.add(target.pk)
            rows.append((item, target, None, []))
            continue
        size = data[f"size_{item.pk}"]
        models = sorted({int(pk) for pk in data[f"models_{item.pk}"]})
        size = int(size) if size else None
        if not size and not models:
            if action != "draft" or len(items) > 1:
                raise ValidationError(f"{item.item_no}: select a customer-facing size or at least one model.")
        elif not site.get_model_admin(ProductItem).has_add_permission(request):
            raise PermissionDenied
        shape = (bool(size), bool(models))
        if shapes and shapes != {shape}:
            raise ValidationError(f"{item.item_no}: use the same variant fields (size, model, or both) across this product.")
        shapes.add(shape)
        for model in models or [None]:
            key = (size, model)
            if key in occupied:
                raise ValidationError(f"{item.item_no}: this size and model overlaps with {occupied[key]}.")
            occupied[key] = item.item_no
        rows.append((item, None, size, models))
    return rows


def save_choices(site, request, action, product, rows, data):
    if action == "draft":
        product = Product.objects.create(product_no=data["number"], name=data["title"], status="disabled")
        site.get_model_admin(Product).log_addition(request, product, "Created draft from Inventory List.")
    elif action == "add" and product.physical_item_id:
        # The original item is included in the preview as its own variant.
        Product.objects.filter(pk=product.pk).update(physical_item=None)
    for item, target, size, models in rows:
        if action != "link" and (size or models):
            variant = ProductItem.objects.create(product=product, physical_item=item, size_id=size)
            variant.device_models.set(models)
            site.get_model_admin(ProductItem).log_addition(request, variant, f"Added variant for {item.item_no}.")
        else:
            target = target or product
            if target.physical_item_id != item.pk:
                type(target).objects.filter(pk=target.pk).update(physical_item=item)
                site.get_model_admin(type(target)).log_change(
                    request, target, f"Linked product {product.product_no} to inventory Item No. {item.item_no}.")
    return product


def listing_action(site, request):
    try:
        with transaction.atomic():
            return _listing_action(site, request)
    except (ValidationError, signing.BadSignature, IntegrityError) as exc:
        if isinstance(exc, ValidationError):
            message = " ".join(exc.messages)
        else:
            message = "The selection or product changed. Reopen the action and check the preview."
        messages.error(request, message)
        return HttpResponseRedirect(request.get_full_path())


def _listing_action(site, request):
    post = request.POST
    action = post.get("action")
    if not allowed_actions(request.user).get(action):
        raise PermissionDenied
    stage = post.get("stage", "start")
    if stage not in ("start", "configure", "edit", "preview", "save"):
        raise ValidationError("Reopen the inventory action.")
    saving = stage == "save"
    ids = post.getlist("inventory")
    number = post.get("listing", "").strip()
    ctx = {**site.each_context(request), "title": ACTIONS[action], "action": action,
           "listing": number}

    def render():
        return TemplateResponse(request, "admin/inventory_listing_action.html", ctx)

    product = None
    variants = []
    if action != "draft":
        products = Product.objects.order_by("product_no")
        if number:
            lookup = products.select_for_update() if saving else products
            product = lookup.filter(product_no=number).first()
        if not product:
            ctx["items"] = selected_items(ids, False)
            ctx["choose_listing"] = True
            ctx["listings"] = products.values_list("product_no", "name")
            if number:
                messages.error(request, f"No product has Product No. {number}.")
            return render()
        ctx["product"] = product
        if action == "add" and (not site.get_model_admin(Product).has_change_permission(request, product)
                                or not site.get_model_admin(ProductItem).has_add_permission(request)):
            raise PermissionDenied
        if product.is_mystery_box or product.bundle_components.exists():
            raise ValidationError(f"{product.product_no}: manage the packing instructions on the product.")
        variants_qs = product.items.select_related("size").prefetch_related("device_models").order_by("pk")
        variants = list(variants_qs.select_for_update(of=("self",)) if saving else variants_qs)
    items = selected_items(ids, saving)
    ctx["items"] = list(items)
    if product:
        if action == "link" and not variants and len(items) > 1:
            raise ValidationError("This product takes one Item No. Select one inventory row.")
        if action == "add" and product.physical_item_id:
            original = product.physical_item
            if original not in items:
                items = [original, *items]
            ctx["original"] = original
    form, rows = form_for_choices(
        action, items, variants, post if stage in ("edit", "preview", "save") else None,
    )
    ctx.update(form=form, rows=rows)
    # Bind the preview to the identities and packing details staff saw.
    signer = signing.Signer(salt=f"store.inventory-action.{request.user.pk}.{action}")
    state = {f"Item {i.item_no}": [i.pk, i.group_no, i.make, i.item_type, i.color, i.size, i.description] for i in items}
    if product:
        state["Product " + number] = [product.pk, product.name, product.physical_item_id, product.status]
        for v in variants:
            state[f"{number} · {choice_label(v)} (#{v.pk})"] = [v.physical_item_id, v.size_id, [m.pk for m in v.device_models.all()]]
    ctx["state"] = signer.sign_object(state, compress=True)
    if stage in ("preview", "save"):
        old = signer.unsign_object(post.get("state", ""))
        for key in chain(old, state):
            if old.get(key) != state.get(key):
                raise ValidationError(f"{key} changed. Select the rows again to see the current values.")
    if action == "draft":
        proposed = str(form["number"].value() or "").strip()
        conflict = Product.objects.filter(Q(product_no=proposed) | Q(sku=proposed)).first() if proposed else None
        ctx["conflict"] = conflict
        if conflict and form.is_bound:
            form.add_error("number", "This number is in use. Open the existing product or enter another Product No.")
    if stage == "edit" or not form.is_valid():
        return render()
    try:
        planned = review_choices(action, items, product, variants, form.cleaned_data, request, site)
    except ValidationError as exc:
        form.add_error(None, exc)
        return render()
    preview = []
    for (item, target, size, models), (_, fields) in zip(planned, rows):
        if target:
            label = choice_label(target) if variants else "Standard"
        else:
            selected = dict(fields[0].field.choices).get(size, "")
            model_labels = dict(fields[1].field.choices)
            label = " · ".join(filter(None, [selected, *(model_labels[k] for k in models)])) or "Standard"
        preview.append((item, label))
    approval = {"state": state, "values": form.cleaned_data, "choices": [label for _, label in preview]}
    if saving:
        if signer.unsign_object(post.get("approval", "")) != approval:
            raise ValidationError("These selections differ from the preview. Preview them again before saving.")
        product = save_choices(site, request, action, product, planned, form.cleaned_data)
        messages.success(request, format_html("{} saved. {}", ACTIONS[action], product_link(product)))
        return HttpResponseRedirect(request.get_full_path())
    ctx.update(preview=preview, approval=signer.sign_object(approval, compress=True))
    return render()

from django.core.paginator import Paginator
from django.core.cache import cache
from django.conf import settings
from decimal import Decimal, ROUND_FLOOR
import requests
import hashlib
import time


def session_cart(request):
    from store.models import Cart

    cart_id = request.session.get("cart_id")
    if not cart_id:
        return Cart.objects.none()
    user = request.user if request.user.is_authenticated else None
    return Cart.objects.filter(cart_id=cart_id, user=user)


def paginate_queryset(request, queryset, per_page):
    paginator = Paginator(queryset, per_page)
    page_number = request.GET.get("page")
    return paginator.get_page(page_number)


def _safe_cache_incr(key, amount=1):
    try:
        return cache.incr(key, amount)
    except ValueError:
        cache.set(key, amount, timeout=None)
    except Exception:
        pass


def increment_500_error_count(is_bot=None, ip=None):
    _safe_cache_incr("custom_500_error_count")

    if is_bot is not None and ip is not None:
        if is_bot:
            _safe_cache_incr("custom_500_bot_error_count")
            key_unique = "custom_500_bot_error_unique_ips"
        else:
            _safe_cache_incr("custom_500_user_error_count")
            key_unique = "custom_500_user_error_unique_ips"
        try:
            redis = cache.client.get_client(write=True)
            redis.sadd(key_unique, ip)
        except Exception:
            pass


def get_500_error_stats():
    defaults = {
        "total": 0,
        "user": 0,
        "bot": 0,
        "user_unique": 0,
        "bot_unique": 0,
    }
    try:
        redis = cache.client.get_client(write=True)
        return {
            "total": int(cache.get("custom_500_error_count") or 0),
            "user": int(cache.get("custom_500_user_error_count") or 0),
            "bot": int(cache.get("custom_500_bot_error_count") or 0),
            "user_unique": redis.scard("custom_500_user_error_unique_ips") or 0,
            "bot_unique": redis.scard("custom_500_bot_error_unique_ips") or 0,
        }
    except Exception:
        return defaults


def floor_to_cent(amount):
    """Round down to 2 decimals (e.g., 9.995 -> 9.99). Returns Decimal."""
    try:
        dec = Decimal(str(amount))
    except Exception:
        return amount
    return dec.quantize(Decimal("0.01"), rounding=ROUND_FLOOR)


# --- Cart/Order promo allocation helpers ---
def compute_paid_units_allocation(product, items):
    """
    Given a product and a list of items (each: {"id": any, "qty": int, "price": Decimal/float}),
    return a dict of item_id -> paid_units using group-level Buy X Get Y promo.

    Allocation policy: paid units are assigned to the most expensive units first,
    so free units effectively apply to the cheapest items.
    """
    try:
        from decimal import Decimal as _D
        norm_items = []
        total_qty = 0
        for it in items:
            qty = max(0, int(it.get("qty", 0) or 0))
            price = _D(str(it.get("price", 0) or 0))
            norm_items.append({"id": it.get("id"), "qty": qty, "price": price})
            total_qty += qty

        if hasattr(product, "has_active_promo") and product.has_active_promo():
            try:
                paid_total = int(product.compute_promo_paid_units(total_qty))
            except Exception:
                paid_total = total_qty
        else:
            paid_total = total_qty

        # Sort by unit price descending so the cheaper units become free
        norm_items.sort(key=lambda r: (r["price"], r["qty"]), reverse=True)
        allocation = {it["id"]: 0 for it in norm_items}
        remaining = paid_total
        for it in norm_items:
            if remaining <= 0:
                break
            take = min(it["qty"], remaining)
            allocation[it["id"]] = take
            remaining -= take
        return allocation
    except Exception:
        # Fallback: charge everything to be safe
        return {it.get("id"): int(it.get("qty", 0) or 0) for it in (items or [])}


def recalc_cart_group_promos(cart_qs):
    """
    Recalculate sub_total for all Cart items in the queryset by grouping items
    per product and allocating paid units across variants (sizes/models).
    """
    try:
        # Group items by product id
        by_product = {}
        for ci in cart_qs.select_related("product"):  # ensure product present
            key = getattr(ci.product, "id", None)
            if key is None:
                # Skip lines without product
                continue
            by_product.setdefault(key, {"product": ci.product, "lines": []})
            by_product[key]["lines"].append(ci)

        for _, group in by_product.items():
            product = group["product"]
            lines = group["lines"]
            item_specs = [
                {"id": line.id, "qty": int(getattr(line, "qty", 0) or 0), "price": getattr(line, "price", 0) or 0}
                for line in lines
            ]
            allocation = compute_paid_units_allocation(product, item_specs)
            for line in lines:
                paid_units = int(allocation.get(line.id, getattr(line, "qty", 0) or 0))
                unit_price = Decimal(str(getattr(line, "price", 0) or 0))
                line.sub_total = floor_to_cent(unit_price * Decimal(paid_units))
                line.save(update_fields=["sub_total"])
    except Exception:
        # Best-effort only; don't crash
        return


def econt_request(url, payload):
    response = requests.post(
        url,
        json=payload or {},
        timeout=20,
        headers={"Authorization": settings.ECONT_PRIVATE_KEY, "Content-Type": "application/json"},
    )
    try:
        data = response.json()
    except ValueError:
        response.raise_for_status()
        raise
    if response.status_code >= 400 or (isinstance(data, dict) and data.get("type")):
        raise requests.HTTPError((data.get("message") if isinstance(data, dict) else "") or response.reason)
    return data


# --- Speedy v1 JSON-credential endpoints ---
def speedy_v1_find_sites(name: str, country_id: int = 100):
    url = getattr(settings, "SPEEDY_API_BASE", "https://api.speedy.bg") + "/v1/location/site"
    payload = {
        "userName": settings.SPEEDY_USERNAME,
        "password": settings.SPEEDY_PASSWORD,
        "countryId": country_id,
        "name": name,
    }
    r = requests.post(url, json=payload, timeout=12, headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def speedy_v1_find_offices(site_id: int):
    url = getattr(settings, "SPEEDY_API_BASE", "https://api.speedy.bg") + "/v1/location/office"
    payload = {
        "userName": settings.SPEEDY_USERNAME,
        "password": settings.SPEEDY_PASSWORD,
        "siteId": int(site_id),
    }
    r = requests.post(url, json=payload, timeout=12, headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def speedy_v1_calculate(calculation_request: dict):
    url = getattr(settings, "SPEEDY_API_BASE", "https://api.speedy.bg") + "/v1/calculate"
    # v1/calculate expects a flat payload (not nested under calculationRequest)
    # Build a robust payload using provided fields, with sane defaults
    payer = calculation_request.get("payer") or "RECIPIENT"
    documents = bool(calculation_request.get("documents", False))
    palletized = bool(calculation_request.get("palletized", False))

    # Derive content (parcelsCount + totalWeight) from either content or parcels
    content_in = calculation_request.get("content") or {}
    parcels = calculation_request.get("parcels") or []
    total_weight = None
    if isinstance(content_in, dict):
        total_weight = content_in.get("totalWeight")
    if (total_weight is None) and parcels:
        try:
            total_weight = sum(float(p.get("weight", 0)) for p in parcels)
        except Exception:
            total_weight = None
    if total_weight is None:
        total_weight = 0.1
    try:
        total_weight = max(0.01, round(float(total_weight), 3))
    except Exception:
        total_weight = 0.1

    parcels_count = 1
    try:
        parcels_count = int(content_in.get("parcelsCount") or 1)
    except Exception:
        parcels_count = 1

    # Service: preserve any provided fields (e.g., additionalServices.cod) and ensure serviceIds array
    service_in = calculation_request.get("service") or {}
    service_ids = service_in.get("serviceIds")
    if not service_ids:
        default_service_id = getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None)
        if default_service_id:
            service_ids = [int(default_service_id)]
    service_payload = dict(service_in) if isinstance(service_in, dict) else {}
    if service_ids:
        service_payload["serviceIds"] = service_ids

    recipient = calculation_request.get("recipient") or {}
    sender_in = calculation_request.get("sender") or None

    payment_in = calculation_request.get("payment") or {}
    if not payment_in:
        payer_code = "RECIPIENT" if str(payer).upper() == "RECIPIENT" else "SENDER"
        payment_in = {
            "courierServicePayer": payer_code,
            "declaredValuePayer": payer_code,
        }

    payload = {
        "userName": settings.SPEEDY_USERNAME,
        "password": settings.SPEEDY_PASSWORD,
        "language": "BG",
        "payer": payer,
        "documents": documents,
        "palletized": palletized,
        "recipient": recipient,
        "payment": payment_in,
        "content": {
            "parcelsCount": parcels_count,
            "totalWeight": total_weight,
            # Keep package if provided in input content
            **({"package": content_in.get("package")} if isinstance(content_in, dict) and content_in.get("package") else {}),
        },
        **({"service": service_payload} if service_payload else {}),
    }
    if sender_in:
        payload["sender"] = sender_in

    r = requests.post(url, json=payload, timeout=15, headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def speedy_v1_create_shipment(shipment_request: dict):
    url = getattr(settings, "SPEEDY_API_BASE", "https://api.speedy.bg") + "/v1/shipment"
    payload = {
        "userName": settings.SPEEDY_USERNAME,
        "password": settings.SPEEDY_PASSWORD,
        # v1/shipment expects top-level fields, not nested under 'shipment'
        **shipment_request,
    }
    r = requests.post(url, json=payload, timeout=15, headers={"Content-Type": "application/json", "Accept": "application/json"})
    r.raise_for_status()
    return r.json()


def pigeon_request(method, path, payload=None, params=None):
    base = getattr(settings, "PIGEON_API_BASE", "https://api.pigeonexpress.com/v1").rstrip("/")
    headers = {
        "X-API-Key": settings.PIGEON_API_KEY,
        "X-API-Secret": settings.PIGEON_API_SECRET,
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "ibands-checkout/1.0",
    }
    response = requests.request(method, base + path, json=payload, params=params, headers=headers, timeout=15)
    if response.status_code >= 500:
        response.raise_for_status()
    try:
        return response.json()
    except ValueError:
        response.raise_for_status()
        return {}


def pigeon_pickup():
    office_id = str(getattr(settings, "PIGEON_PICKUP_OFFICE_ID", "") or "")
    if office_id.isdigit():
        return {"pickup_type": "office", "pickup_office_id": int(office_id)}
    sender = pigeon_sender()
    if not sender:
        return None
    return {
        "pickup_type": "address",
        "sender_address_id": sender.get("id"),
        "pickup_address": sender.get("pickup_address") or {},
    }


def pigeon_sender():
    """Default saved pickup address. Calculate needs the address; create can use its id."""
    from django.core.cache import cache

    cached = cache.get("pigeon_sender")
    if cached:
        return cached
    body = pigeon_request("GET", "/addresses")
    rows = (body or {}).get("data") or []
    wanted = str(getattr(settings, "PIGEON_SENDER_ADDRESS_ID", "") or "")
    chosen = None
    for row in rows:
        if wanted and str(row.get("id")) == wanted:
            chosen = row
            break
        if row.get("is_default") and chosen is None:
            chosen = row
    if chosen is None and rows:
        chosen = rows[0]
    if not chosen:
        return None
    address = chosen.get("address") or {}
    sender = {
        "id": chosen.get("id"),
        "pickup_address": {
            key: address.get(key)
            for key in ("city_id", "street_id", "street_number", "postal_code")
            if address.get(key) not in (None, "")
        },
    }
    cache.set("pigeon_sender", sender, 60 * 60)
    return sender


def pigeon_package(order):
    weight = 0.0
    for item in order.order_items.all():
        try:
            weight += 0.1 * float(item.qty or 0)
        except (TypeError, ValueError):
            continue
    # shortcut: one 20×15×5 cm box for every order, use product sizes if a parcel is refused for size
    return {"weight": max(0.1, round(weight or 0.1, 3)), "length": 20, "width": 15, "height": 5}


# --- Meta Conversions API ---
def _sha256_lower(value: str) -> str:
    try:
        return hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()
    except Exception:
        return ""


def send_meta_purchase_event(order, request=None):
    """
    Send a server-side Purchase event to Meta Conversions API.
    Uses FACEBOOK_PIXEL_ID and FACEBOOK_CAPI_ACCESS_TOKEN from settings.
    If request is provided, include client_user_agent and client_ip_address.
    Deduplicate by using order.payment_id as event_id if available, else order.order_id.
    """
    pixel_id = getattr(settings, "FACEBOOK_PIXEL_ID", None)
    token = getattr(settings, "FACEBOOK_CAPI_ACCESS_TOKEN", None)
    if not pixel_id or not token:
        return None

    try:
        url = f"https://graph.facebook.com/v20.0/{pixel_id}/events"
        event_id = (getattr(order, "payment_id", None) or order.order_id) and str(getattr(order, "payment_id", None) or order.order_id)

        # Build user_data
        email = getattr(order.address, "email", None) or (getattr(order.customer, "email", None) if getattr(order, "customer", None) else None)
        user_data = {
            "em": [_sha256_lower(email)] if email else [],
        }
        if request is not None:
            user_data["client_user_agent"] = request.META.get("HTTP_USER_AGENT", "")
            # Prefer XFF if present
            xff = request.META.get("HTTP_X_FORWARDED_FOR")
            client_ip = xff.split(",")[0].strip() if xff else request.META.get("REMOTE_ADDR", "")
            user_data["client_ip_address"] = client_ip

        # Build custom_data
        try:
            order_items = list(order.order_items.all())
        except Exception:
            order_items = []
        contents = []
        content_ids = []
        for it in order_items:
            sku = getattr(it.product, "sku", None) or str(it.product_id)
            content_ids.append(str(sku))
            try:
                price_float = float(it.price)
            except Exception:
                price_float = None
            contents.append({
                "id": str(sku),
                "quantity": int(getattr(it, "qty", 1) or 1),
                **({"item_price": price_float} if price_float is not None else {}),
            })

        try:
            total_value = float(order.total)
        except Exception:
            total_value = None

        custom_data = {
            "currency": "EUR",
            **({"value": total_value} if total_value is not None else {}),
            **({"content_ids": content_ids} if content_ids else {}),
            **({"contents": contents} if contents else {}),
            "content_type": "product",
            "order_id": str(order.order_id),
        }

        payload = {
            "data": [
                {
                    "event_name": "Purchase",
                    "event_time": int(time.time()),
                    "action_source": "website",
                    "event_id": event_id,
                    "user_data": user_data,
                    "custom_data": custom_data,
                }
            ]
        }

        if request is not None:
            try:
                payload["data"][0]["event_source_url"] = request.build_absolute_uri()
            except Exception:
                pass

        # Test Events support via env or query param
        test_code = getattr(settings, "FACEBOOK_CAPI_TEST_CODE", None)
        if request is not None:
            override = request.GET.get("fb_test") or request.POST.get("fb_test")
            if override:
                test_code = override
        if test_code:
            payload["test_event_code"] = str(test_code)

        resp = requests.post(url, params={"access_token": token}, json=payload, timeout=8)
        return resp.json() if hasattr(resp, "json") else None
    except Exception:
        return None

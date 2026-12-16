from django.core.cache import cache
from django.core import signing
from django.http import Http404, HttpResponseBadRequest, JsonResponse
from django.shortcuts import redirect, render
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.contrib import messages
from django.db import IntegrityError, connection, models, transaction
from django.conf import settings
from django.urls import reverse
from django.template.loader import render_to_string
from datetime import datetime as dt_datetime, timedelta as dt_timedelta
import calendar as pycal
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
from secrets import token_hex
import re
from urllib.parse import urlencode
from uuid import NAMESPACE_URL, uuid4, uuid5
from .models import Category, Product, BandOfTheWeek, SpinEntry, Coupon, SpinPrize, SpinMilestone, SpinMilestoneAward
from django.contrib.auth.views import redirect_to_login
from django.contrib.auth.decorators import login_required
from django.utils import timezone
import random
import logging
import stripe
from store.utils import (
    discount_percentage,
    paginate_queryset,
    session_cart,
    econt_request,
    speedy_v1_find_sites,
    speedy_v1_find_offices,
    speedy_v1_calculate,
    speedy_v1_create_shipment,
    pigeon_package,
    pigeon_pickup,
    pigeon_request,
    send_meta_purchase_event,
    recalc_cart_group_promos,
)
from store import models as store_models
from customer import models as customer_models
from userauths import forms as userauths_forms
from userauths import models as userauths_models
from customer.utils import get_user_wishlist_products, get_order_for_customer
from store.emails import delivery_payment_url, send_contact_notification_email, send_order_notification_email
from store.catalog.queries import family_cards, public_products
from store.catalog.taxonomy import Taxonomy
from store.inventory import (PurchaseOptions, UnavailableSelection, cart_quantity_limits, product_cart_context,
                             order_packing, product_variants, purchase_lines, record_packing_codes, validate_order_stock)
from store.location import PICKUP_ADDRESS, PICKUP_CITY, STORE_PHONE
from store.prizes import (
    FREE_SHIPPING_THRESHOLD,
    apply_mystery_box_prizes,
    apply_quoted_shipping,
    claim_paid_shipping_reward,
    goods_after_coupon,
    issue_milestone_award,
    mystery_gift_shortfall,
    mystery_milestone_shortfall,
    office_shipping_offer,
    order_ladder,
    quoted_shipping,
    reserve_shipping_reward,
    redeem_prizes,
    sync_order_milestones,
)
from django.db.models import Q
from store.error_log import record_server_error
from store.stripe_webhooks import ATTEMPT_METADATA_KEY, expire_checkout_attempt
import json
import requests
from django.views.decorators.http import require_GET, require_POST, require_http_methods
from django.http import HttpResponse
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)
STRIPE_CURRENCY = "eur"
SHIPPING_QUOTE_SALT = "store.shipping-quote"
SHIPPING_QUOTE_MAX_AGE = 15 * 60

def _generate_halloween_bats(count: int):
    paths = ["", "bat-path-b", "bat-path-c", "bat-path-d", "bat-path-e"]
    sizes = ["", "bat-sm", "bat-lg"]
    colors = ["orange", "amber", "tanger", "red"]
    bats = []
    for _ in range(int(count)):
        top_px = random.randint(6, 30)
        start_pct = -random.randint(20, 50)
        speed_s = round(random.uniform(10.5, 16.0), 1)
        delay_s = round(-random.uniform(0.2, 8.0), 1)
        amp_y_px = random.randint(8, 14)
        rot_deg = random.randint(4, 9)
        cls = ["bat-fly"]
        p = random.choice(paths)
        if p:
            cls.append(p)
        s = random.choices(sizes, weights=[6, 3, 2], k=1)[0]
        if s:
            cls.append(s)
        c = random.choice(colors)
        if c:
            cls.append(c)
        bats.append({
            "classes": " ".join(cls),
            "top": top_px,
            "startPct": start_pct,
            "speed": speed_s,
            "delay": delay_s,
            "ampY": amp_y_px,
            "rot": rot_deg,
        })
    return bats

def _generate_valentine_hearts(count: int):
    paths = ["", "heart-path-b", "heart-path-c", "heart-path-d"]
    sizes = ["", "heart-sm", "heart-lg"]
    colors = ["rose", "pink", "fuchsia", "red"]
    hearts = []
    for _ in range(int(count)):
        top_px = random.randint(6, 32)
        start_pct = -random.randint(20, 50)
        speed_s = round(random.uniform(11.0, 16.5), 1)
        delay_s = round(-random.uniform(0.2, 8.0), 1)
        amp_y_px = random.randint(8, 14)
        rot_deg = random.randint(5, 12)
        cls = ["heart-fly"]
        p = random.choice(paths)
        if p:
            cls.append(p)
        s = random.choices(sizes, weights=[6, 3, 2], k=1)[0]
        if s:
            cls.append(s)
        c = random.choice(colors)
        if c:
            cls.append(c)
        hearts.append({
            "classes": " ".join(cls),
            "top": top_px,
            "startPct": start_pct,
            "speed": speed_s,
            "delay": delay_s,
            "ampY": amp_y_px,
            "rot": rot_deg,
        })
    return hearts

def econt_item_prices(order):
    """Line totals for the Econt request, with the coupon spread across paid lines.

    Stored line prices stay the checkout snapshot. The last paid line absorbs
    any rounding so the sent prices add up to the merchandise total after the coupon.
    """
    items = list(order.order_items.all())
    original = {item.pk: store_models.Order.as_money(item.sub_total) for item in items}
    payable = store_models.Order.as_money(order.sub_total) - store_models.Order.as_money(order.saved)
    if payable < Decimal("0.00"):
        payable = Decimal("0.00")
    paid = [item for item in items if original[item.pk] > 0]
    goods = sum((original[item.pk] for item in paid), Decimal("0.00"))
    if not paid or payable == goods:
        return original

    prices = dict(original)
    remaining = payable
    for index, item in enumerate(paid):
        if index == len(paid) - 1:
            price = remaining
        else:
            price = store_models.Order.as_money(original[item.pk] / goods * payable)
            if price > remaining:
                price = remaining
            remaining -= price
        prices[item.pk] = price
    return prices


def send_order_to_econt(order):
    url = settings.ECONT_UPDATE_ORDER_ENDPOINT
    headers = {
        "Content-Type": "application/json",
        "Authorization": settings.ECONT_PRIVATE_KEY,
        "X-ID-Shop": str(settings.ECONT_SHOP_ID),
    }
    sent_prices = econt_item_prices(order)
    items = []
    for item in order.order_items.all():
        items.append({
            "name": item.product.name,
            "SKU": item.listing_no or item.product.product_no,
            "count": item.qty,
            "totalPrice": float(sent_prices[item.pk]),
            "totalWeight": float(getattr(item.product, "weight", 0.1)) * item.qty,
        })
    address = order.address
    data = {
        "id": "",
        "orderNumber": order.order_id,
        "status": "pending",
        "orderSum": float(order.total),
        "cod": float(order.total) if order.payment_method in ["cash_on_delivery"] else 0,
        "currency": "EUR",
        "payAfterAccept": True,
        "payAfterTest": False,
        "shipmentDescription": f"iBands.bg поръчка #{order.order_id}",
        "customerInfo": {
            "name": address.name,
            "phone": address.phone,
            "email": address.email,
            "countryCode": "BG",
            "cityName": address.city,
            "postCode": address.post_code,
            "officeCode": address.office_code,
            "address": address.address,
            "face": address.face,
        },
        "items": items,
    }
    response = requests.post(url, headers=headers, json=data, timeout=10)
    if response.status_code == 200:
        try:
            resp_json = response.json()
        except Exception:
            print("ECONT updateOrder: failed to parse JSON. Raw:", getattr(response, "text", "")[:500])
            return None

        # Now, call the createAWB endpoint to generate the AWB/label
        create_awb_url = url.replace("OrdersService.updateOrder", "OrdersService.createAWB")
        try:
            awb_response = requests.post(create_awb_url, headers=headers, json=data, timeout=10)
            if awb_response.status_code == 200:
                try:
                    awb_json = awb_response.json()
                except Exception:
                    print("ECONT createAWB: failed to parse JSON. Raw:", getattr(awb_response, "text", "")[:500])
                    return None
                shipment_number = awb_json.get("shipmentNumber")
                if shipment_number:
                    order.tracking_id = shipment_number
                    order.save(update_fields=["tracking_id"])
                else:
                    print("ECONT createAWB: success status but missing shipmentNumber. Payload:", str(awb_json)[:500])
                return awb_json
            else:
                print("ECONT createAWB failed:", awb_response.status_code, getattr(awb_response, "text", "")[:500])
        except Exception as e:
            print("ECONT createAWB exception:", e)
        return None
    else:
        print("ECONT updateOrder failed:", response.status_code, getattr(response, "text", "")[:500])
        return None


def send_order_to_speedy(order):
    address = order.address
    total_weight = 0.0
    for item in order.order_items.all():
        try:
            total_weight += 0.1 * float(item.qty)
        except Exception:
            continue

    # Note: Calculation endpoint path may vary; we attempt direct shipment creation.
    service_id = None

    # Build recipient details using cached Speedy options (site_id/office_id)
    from django.core.cache import cache
    cached_opts = cache.get(f"speedy_opts_{order.order_id}") or {}
    site_id_cached = getattr(address, "site_id", None) or cached_opts.get("site_id")
    office_id_cached = cached_opts.get("office_id")

    contact_person = getattr(address, "face", "") or ""
    is_private = not bool(contact_person.strip())

    # Decide office vs address
    pickup_office_id = None
    if getattr(address, "office_code", None) and str(address.office_code).isdigit():
        pickup_office_id = int(address.office_code)
    elif office_id_cached and str(office_id_cached).isdigit():
        pickup_office_id = int(office_id_cached)

    # Minimal recipient for calculation
    recipient_for_calc = {"privatePerson": is_private}
    if pickup_office_id:
        recipient_for_calc["pickupOfficeId"] = pickup_office_id
    else:
        addr_loc = {"countryId": 100}
        city_name = getattr(address, "city", "") or ""
        if site_id_cached and str(site_id_cached).isdigit():
            addr_loc["siteId"] = int(site_id_cached)
        elif city_name:
            addr_loc["siteName"] = city_name
        addr_lines = {}
        if getattr(address, "address", None):
            addr_lines["address"] = address.address
        recipient_for_calc["addressLocation"] = addr_loc
        if addr_lines:
            recipient_for_calc["address"] = addr_lines

    # Try to calculate to obtain serviceId
    try:
        custom_contents = cached_opts.get("speedy_contents")
        # Derive parcels from cart: quantity * 0.1 kg per item, count fixed to 1
        parcels = [{"weight": max(0.01, round(total_weight, 3) or 0.1)}]

        # Determine payer (free shipping -> SENDER pays, else COD->RECIPIENT, card->SENDER)
        try:
            free_shipping = (Decimal(str(order.shipping or 0)) == Decimal("0.00"))
        except Exception:
            free_shipping = False
        is_cod = (order.payment_method == "cash_on_delivery")
        payer_code = "SENDER" if free_shipping else ("RECIPIENT" if is_cod else "SENDER")

        calc_req = {
            "payer": payer_code,
            "documents": False,
            "palletized": False,
            "parcels": parcels or [{"weight": round(total_weight, 3) or 0.1}],
            "recipient": recipient_for_calc,
        }
        if getattr(settings, "SPEEDY_DROPOFF_OFFICE_ID", None):
            calc_req["sender"] = {"dropoffOfficeId": int(settings.SPEEDY_DROPOFF_OFFICE_ID)}
        calc_resp = speedy_v1_calculate(calc_req)
        # Extract serviceId or fallback to default
        if isinstance(calc_resp, dict):
            calcs = calc_resp.get("calculations") or calc_resp.get("services") or []
            if calcs:
                first = calcs[0]
                service_id = first.get("serviceId") or (first.get("service") or {}).get("id") or first.get("id")
        if not service_id:
            try:
                service_id = int(getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None) or 0) or None
            except Exception:
                service_id = getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None)
    except Exception as e:
        print("Speedy calc exception:", e)
        if not service_id:
            try:
                service_id = int(getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None) or 0) or None
            except Exception:
                service_id = getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None)

    # Build payload per example structure
    is_cod = (order.payment_method == "cash_on_delivery")
    try:
        free_shipping = (Decimal(str(order.shipping or 0)) == Decimal("0.00"))
    except Exception:
        free_shipping = False
    payer_code = "SENDER" if free_shipping else ("RECIPIENT" if is_cod else "SENDER")
    # Compute merchandise-only COD amount: sub_total minus saved discounts, never below zero
    try:
        goods_total = round2(Decimal(str(order.sub_total or 0)) - Decimal(str(order.saved or 0)))
        if goods_total < Decimal("0.00"):
            goods_total = Decimal("0.00")
    except Exception:
        goods_total = Decimal(str(order.sub_total or 0))
    shipment_request = {
        "language": "BG",
        "service": {
            "serviceId": service_id or getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None),
            "additionalServices": {
                **(({"cod": {"amount": float(goods_total), "processingType": "CASH"}}) if is_cod else {}),
            },
            "autoAdjustPickupDate": True,
        },
        "content": {
            "parcelsCount": 1,
            "totalWeight": float(sum(p.get("weight", 0) for p in parcels)),
            "contents": custom_contents or f"iBands.bg поръчка #{order.order_id}",
            "package": "BOX",
        },
        "payment": {
            "courierServicePayer": payer_code,
            "declaredValuePayer": payer_code,
        },
        "sender": ({"dropoffOfficeId": int(settings.SPEEDY_DROPOFF_OFFICE_ID)}
                   if getattr(settings, "SPEEDY_DROPOFF_OFFICE_ID", None) else {}),
        "recipient": {
            "phone1": {"number": (getattr(address, "phone", "") or "")},
            "clientName": getattr(address, "name", "") or "",
            "email": getattr(address, "email", "") or "",
            "privatePerson": is_private,
            **({"contactName": contact_person} if not is_private else {}),
            **({"pickupOfficeId": pickup_office_id} if pickup_office_id else {}),
        },
        "ref1": f"ORDER {order.order_id}",
    }
    # Attach Options Before Payment (OBPD) with configured option (OPEN/TEST) under service.additionalServices.obpd
    try:
        _return_service_id = service_id or int(getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", 0) or 0) or None
    except Exception:
        _return_service_id = getattr(settings, "SPEEDY_DEFAULT_SERVICE_ID", None)
    # Use configurable OBPD option: OPEN (default) or TEST (for "test before payment")
    obpd_option = str(getattr(settings, "SPEEDY_OBPD_OPTION", "OPEN")).upper()
    if obpd_option not in {"OPEN", "TEST"}:
        obpd_option = "OPEN"
    obp_block = {
        "option": obpd_option,
        "returnShipmentPayer": "SENDER",
    }
    if _return_service_id:
        try:
            obp_block["returnShipmentServiceId"] = int(_return_service_id)
        except Exception:
            pass
    # Ensure additionalServices exists and add obpd
    if "additionalServices" not in shipment_request["service"] or not isinstance(shipment_request["service"].get("additionalServices"), dict):
        shipment_request["service"]["additionalServices"] = {}
    shipment_request["service"]["additionalServices"]["obpd"] = obp_block
    # For address delivery, add address (single block) as before
    if "pickupOfficeId" not in shipment_request["recipient"]:
        addr = {"countryId": 100}
        city_name = getattr(address, "city", "") or ""
        if site_id_cached and str(site_id_cached).isdigit():
            addr["siteId"] = int(site_id_cached)
        elif city_name:
            addr["siteName"] = city_name
        addr_line = (getattr(address, "address", None) or "").strip()
        if addr_line:
            addr["address"] = addr_line
        shipment_request["recipient"]["address"] = addr
    if order.payment_method == "cash_on_delivery":
        shipment_request["cod"] = {
            "amount": float(goods_total),
            "currency": "EUR",
        }

    try:
        resp_json = speedy_v1_create_shipment(shipment_request)
        shipment_number = resp_json.get("shipmentNumber") or resp_json.get("id") or resp_json.get("shipmentId")
        # If OBPD TEST is not allowed (e.g., automats), retry with OPEN then without OBPD
        if not shipment_number and isinstance(resp_json, dict) and resp_json.get("error"):
            try:
                err_block = resp_json.get("error") or {}
                err_text = f"{err_block.get('message', '')} {err_block.get('name', '')} {err_block.get('component', '')}".lower()
            except Exception:
                err_text = ""
            obpd_in_payload = isinstance(shipment_request.get("service", {}).get("additionalServices", {}).get("obpd"), dict)
            attempted_test = obpd_option == "TEST"
            mentions_obpd = ("obpd" in err_text) or ("options before payment" in err_text) or ("optionsbeforepayment" in err_text) or ("test" in err_text)
            if obpd_in_payload and (attempted_test or mentions_obpd):
                # 1) Retry with OPEN
                shipment_request_open = json.loads(json.dumps(shipment_request))
                try:
                    shipment_request_open["service"]["additionalServices"]["obpd"]["option"] = "OPEN"
                except Exception:
                    shipment_request_open = None
                if shipment_request_open:
                    resp_json = speedy_v1_create_shipment(shipment_request_open)
                    shipment_number = resp_json.get("shipmentNumber") or resp_json.get("id") or resp_json.get("shipmentId")
                # 2) Retry without OBPD if still no number and still looks related
                if not shipment_number and isinstance(resp_json, dict):
                    try:
                        err_block2 = resp_json.get("error") or {}
                        err_text2 = f"{err_block2.get('message', '')} {err_block2.get('name', '')} {err_block2.get('component', '')}".lower()
                    except Exception:
                        err_text2 = ""
                    if ("obpd" in err_text2) or ("options before payment" in err_text2) or ("optionsbeforepayment" in err_text2) or (attempted_test and not shipment_number):
                        shipment_request_no_obpd = json.loads(json.dumps(shipment_request))
                        try:
                            shipment_request_no_obpd["service"]["additionalServices"].pop("obpd", None)
                        except Exception:
                            pass
                        resp_json = speedy_v1_create_shipment(shipment_request_no_obpd)
                        shipment_number = resp_json.get("shipmentNumber") or resp_json.get("id") or resp_json.get("shipmentId")
        if not shipment_number and isinstance(resp_json, dict) and resp_json.get("error") and "recipient.address" in str(resp_json.get("error", {}).get("component", "")):
            # Fallback: retry with streetName/streetNo if possible
            try:
                rec = shipment_request.get("recipient", {})
                if "pickupOfficeId" not in rec and isinstance(rec.get("address"), dict):
                    addr_block = rec["address"]
                    line = (addr_block.get("address") or "").strip()
                    if line:
                        parts = line.rsplit(' ', 1)
                        if len(parts) == 2 and any(ch.isdigit() for ch in parts[1]):
                            # Build a new address dict with streetName/streetNo
                            new_addr = {k: v for k, v in addr_block.items() if k != "address"}
                            new_addr["streetName"] = parts[0]
                            new_addr["streetNo"] = parts[1]
                            shipment_request_retry = dict(shipment_request)
                            shipment_request_retry["recipient"] = dict(shipment_request["recipient"])
                            shipment_request_retry["recipient"]["address"] = new_addr
                            resp_json = speedy_v1_create_shipment(shipment_request_retry)
                            shipment_number = resp_json.get("shipmentNumber") or resp_json.get("id") or resp_json.get("shipmentId")
            except Exception:
                pass
        if shipment_number:
            order.tracking_id = shipment_number
            order.shipping_service = "speedy"
            order.save(update_fields=["tracking_id", "shipping_service"])
        else:
            print("Speedy create shipment response:", resp_json)
        return resp_json
    except Exception as e:
        print("Speedy shipment exception:", e)
        return None


def _goods_total(order):
    goods = round2(Decimal(str(order.sub_total or 0)) - Decimal(str(order.saved or 0)))
    if goods < Decimal("0.00"):
        goods = Decimal("0.00")
    return goods


def send_order_to_pigeon(order):
    address = order.address
    pickup = pigeon_pickup()
    if not pickup:
        print("Pigeon shipment: no sender address on the account")
        return None
    cached = cache.get(f"pigeon_opts_{order.order_id}") or {}
    method = getattr(address, "delivery_method", "") or ""
    delivery_type = {"pigeon_office": "office", "pigeon_locker": "locker"}.get(method, "address")
    is_cod = order.payment_method == "cash_on_delivery"
    try:
        free_shipping = Decimal(str(order.shipping or 0)) == Decimal("0.00")
    except Exception:
        free_shipping = False
    who_pays = "sender" if free_shipping or not is_cod else "receiver"
    service_codes = {"shipment_test_before_payment": True}
    if is_cod:
        service_codes["cod_amount"] = float(_goods_total(order))
    items = []
    for item in order.order_items.all():
        product = getattr(item, "product", None)
        description = (getattr(product, "name", "") or "Артикул")[:200]
        try:
            quantity = int(item.qty or 1)
        except (TypeError, ValueError):
            quantity = 1
        items.append({"description": description, "quantity": max(1, quantity)})
    if not items:
        items = [{"description": f"iBands.bg поръчка #{order.order_id}", "quantity": 1}]
    payload = {
        "receiver_name": getattr(address, "name", "") or "",
        "receiver_phone": getattr(address, "phone", "") or "",
        "receiver_email": getattr(address, "email", "") or None,
        "pickup_type": pickup["pickup_type"],
        **({"pickup_office_id": pickup["pickup_office_id"]} if pickup["pickup_type"] == "office" else {"sender_address_id": pickup.get("sender_address_id")}),
        "delivery_type": delivery_type,
        "packages": [pigeon_package(order)],
        "label_format": "pdf150",
        "inventory_items": items,
        "service_type": "standard",
        "who_pays": who_pays,
        "service_codes": service_codes,
        "external_reference": str(order.order_id),
    }
    face = (getattr(address, "face", "") or "").strip()
    if face:
        payload["note"] = f"Лице за контакт: {face}"[:500]
    if delivery_type in ("office", "locker"):
        office_id = getattr(address, "office_code", None) or cached.get("office_id")
        if not office_id or not str(office_id).isdigit():
            print("Pigeon shipment: missing office id")
            return None
        payload["delivery_office_id"] = int(office_id)
    else:
        city_id = getattr(address, "city_id", None) or cached.get("city_id")
        street_id = getattr(address, "street_id", None) or cached.get("street_id")
        street_number = getattr(address, "street_number", None) or cached.get("street_number")
        delivery_address = {}
        if city_id and str(city_id).isdigit():
            delivery_address["city_id"] = int(city_id)
        if street_id and str(street_id).isdigit():
            delivery_address["street_id"] = int(street_id)
        if street_number:
            delivery_address["street_number"] = str(street_number)[:20]
        if getattr(address, "post_code", None):
            delivery_address["postal_code"] = address.post_code
        line = (getattr(address, "address", "") or "").strip()
        if "street_id" not in delivery_address and len(line) >= 3:
            delivery_address["additional_info"] = line[:500]
        if "city_id" not in delivery_address:
            print("Pigeon shipment: missing city id")
            return None
        payload["delivery_address"] = delivery_address

    try:
        response = pigeon_request("POST", "/shipments", payload)
        errors = response.get("errors") if isinstance(response, dict) else {}
        if isinstance(response, dict) and not response.get("success") and isinstance(errors, dict):
            if "shipment_test_before_payment" in errors or any("shipment_test_before_payment" in key for key in errors):
                retry = json.loads(json.dumps(payload))
                (retry.get("service_codes") or {}).pop("shipment_test_before_payment", None)
                payload = retry
                response = pigeon_request("POST", "/shipments", payload)
                errors = response.get("errors") if isinstance(response, dict) else {}
            if pickup["pickup_type"] == "address" and isinstance(errors, dict) and any(key.startswith("pickup") or key.startswith("sender_address") for key in errors):
                retry = json.loads(json.dumps(payload))
                retry.pop("sender_address_id", None)
                retry["pickup_address"] = pickup.get("pickup_address") or {}
                response = pigeon_request("POST", "/shipments", retry)
        data = (response or {}).get("data") or {}
        reference = data.get("reference_number") if isinstance(data, dict) else None
        if reference:
            order.tracking_id = reference
            order.shipping_service = "pigeon"
            order.save(update_fields=["tracking_id", "shipping_service"])
            return data.pop("label_pdf", None)
        else:
            print("Pigeon shipment failed:", (response or {}).get("message"), (response or {}).get("errors"))
    except Exception as exc:
        print("Pigeon shipment exception:", exc)
        return None


def _send_shipment(order):
    if order.is_pickup:
        return
    method = (getattr(order.address, "delivery_method", "") or "").split("_", 1)[0]
    if method == "speedy":
        try:
            send_order_to_speedy(order)
        except Exception:
            pass
    elif method == "pigeon":
        try:
            return send_order_to_pigeon(order)
        except Exception:
            pass
    else:
        try:
            econt_response = send_order_to_econt(order)
            if econt_response:
                order.shipping_service = "econt"
                order.save(update_fields=["shipping_service"])
                if econt_response.get("shipmentNumber"):
                    return econt_response.get("pdfURL")
        except Exception:
            pass


def _clip(value, limit):
    return (value or "").strip()[:limit]


def _chosen_method(data, door, offices):
    method = _clip(data.get("delivery_method"), 16)
    if method == door or method in offices:
        return method
    if _clip(data.get("office_name"), 255) or _clip(data.get("office_code"), 32):
        return offices[0]
    return door


def _destination_fields(data, delivery_method):
    office = delivery_method in customer_models.OFFICE_DELIVERY_METHODS
    return {
        "name": _clip(data.get("name"), 200),
        "phone": _clip(data.get("phone"), 50),
        "email": _clip(data.get("email"), 100),
        "delivery_method": delivery_method,
        "city": _clip(data.get("city"), 100),
        "address": "" if office else _clip(data.get("address"), 100),
        "office_code": _clip(data.get("office_code"), 32) if office else "",
        "office_name": _clip(data.get("office_name"), 255) if office else "",
        "post_code": _clip(data.get("post_code"), 10),
        "face": _clip(data.get("face"), 255),
        "site_id": _clip(data.get("site_id"), 32),
        "city_id": _clip(data.get("city_id"), 32),
        "street_id": "" if office else _clip(data.get("street_id"), 32),
        "street_number": "" if office else _clip(data.get("street_number"), 32),
    }


def _shipping_destination(fields):
    return {
        key: fields[key]
        for key in (
            "delivery_method", "city", "address", "office_code", "post_code",
            "city_id", "site_id", "street_id", "street_number",
        )
    }


def _shipping_quote_context(order, fields, payment_method):
    destination = sha256(json.dumps(_shipping_destination(fields), sort_keys=True).encode()).hexdigest()
    return [order.pk, payment_method, str(_goods_total(order)), destination]


def _sign_shipping_quote(order, fields, payment_method, price, charge, offer):
    return signing.dumps(
        {"context": _shipping_quote_context(order, fields, payment_method), "price": str(price), "charge": str(charge),
         "reward": offer.reward_key if offer else None},
        salt=SHIPPING_QUOTE_SALT,
    )


def _verified_shipping_quote(order, user, fields, payment_method, token):
    if not isinstance(token, str):
        return None
    try:
        quote = signing.loads(token, salt=SHIPPING_QUOTE_SALT, max_age=SHIPPING_QUOTE_MAX_AGE)
    except signing.BadSignature:
        return None
    if quote["context"] != _shipping_quote_context(order, fields, payment_method) or "charge" not in quote:
        return None
    is_office = fields["delivery_method"] in customer_models.OFFICE_DELIVERY_METHODS
    charge, offer = quoted_shipping(order, user, Decimal(quote["price"]), is_office)
    if charge != Decimal(quote["charge"]) or quote.get("reward") != (offer.reward_key if offer else None):
        return None
    return charge, offer


def _shipping_quote_changed():
    return JsonResponse({
        "success": False,
        "quote_required": True,
        "message": "Цената за доставка се обновява. Проверете сумата и опитайте отново.",
    }, status=409)


def _snapshot_address(order, user, fields):
    current = order.address
    private = (
        current is not None
        and not current.saved
        and not store_models.Order.objects.filter(address=current).exclude(pk=order.pk).exists()
    )
    if private:
        for key, value in fields.items():
            setattr(current, key, value)
        current.user = user
        current.saved = False
        current.save()
        return current
    return customer_models.Address.objects.create(user=user, saved=False, **fields)


def _upsert_saved_address(user, fields):
    method = fields["delivery_method"]
    saved = customer_models.Address.objects.filter(user=user, saved=True, delivery_method=method)
    if method in customer_models.OFFICE_DELIVERY_METHODS:
        saved = saved.filter(office_code=fields["office_code"])
    else:
        saved = saved.filter(city__iexact=fields["city"], address__iexact=fields["address"])
    book = saved.order_by("-is_main", "-id").first()
    if book is not None and not store_models.Order.objects.filter(address=book).exists():
        for key, value in fields.items():
            setattr(book, key, value)
        book.saved = True
        book.save()
        return book
    was_main = bool(book and book.is_main)
    if book is not None:
        book.saved = False
        book.is_main = False
        book.save(update_fields=["saved", "is_main"])
    if not was_main and not customer_models.Address.objects.filter(user=user, saved=True, is_main=True).exists():
        customer_models.Address.objects.filter(user=user, is_main=True).update(is_main=False)
        was_main = True
    return customer_models.Address.objects.create(user=user, saved=True, is_main=was_main, **fields)


def _validate_contact(fields):
    if not fields["name"]:
        raise ValidationError("Моля, въведете име.")
    phone = fields["phone"]
    if not re.fullmatch(r"\+?[\d\s().-]+", phone) or not 8 <= sum(char.isdecimal() for char in phone) <= 15:
        raise ValidationError("Моля, въведете валиден телефонен номер.")
    try:
        validate_email(fields["email"])
    except ValidationError:
        raise ValidationError("Моля, въведете валиден имейл.") from None


def _persist_destination(request, order, data, delivery_method):
    user = request.user if request.user.is_authenticated else None
    pickup = delivery_method == "pickup"
    leaving_pickup = order.is_pickup and not pickup
    if pickup:
        data = {
            "name": data.get("name"),
            "phone": data.get("phone"),
            "email": data.get("email"),
            "city": PICKUP_CITY,
            "address": PICKUP_ADDRESS,
        }
    fields = _destination_fields(data, delivery_method)
    token = data.get("quote_token")
    if token or leaving_pickup:
        quote = _verified_shipping_quote(order, user, fields, data.get("payment_method"), token)
        if quote is None:
            raise ValidationError("Цената за доставка е променена.", code="shipping_quote")
        order.shipping, offer = quote
        order.prize_free_shipping = bool(offer and offer.prize)
    if pickup:
        _validate_contact(fields)
    if not customer_models.delivery_is_complete(
        fields["phone"], fields["delivery_method"], fields["office_code"], fields["city"], fields["address"]
    ):
        return None
    order.address = _snapshot_address(order, user, fields)
    if pickup:
        order.shipping = Decimal("0.00")
        order.prize_free_shipping = False
        order.shipping_service = "pickup"
        order.tracking_id = None
    else:
        if leaving_pickup:
            order.shipping_service = None
        if user:
            _upsert_saved_address(user, fields)
        if not token:
            apply_quoted_shipping(order, user, None, delivery_method in customer_models.OFFICE_DELIVERY_METHODS)
    apply_coupon_discount(order, destination_changed=True)
    return order.address


def _destination_payload(address):
    if address is None:
        return None
    return {
        "id": address.id,
        "name": address.name or "",
        "phone": address.phone or "",
        "email": address.email or "",
        "face": address.face or "",
        "delivery_method": address.delivery_method or "",
        "city": address.city or "",
        "address": address.address or "",
        "office_code": address.office_code or "",
        "office_name": address.office_name or "",
        "post_code": address.post_code or "",
        "site_id": address.site_id or "",
        "city_id": address.city_id or "",
        "street_id": address.street_id or "",
        "street_number": address.street_number or "",
        "is_main": bool(address.is_main),
    }


@require_POST
@transaction.atomic
def save_checkout_address(request, order_id, carrier, office_methods):
    try:
        order = get_object_or_404(store_models.Order.objects.select_for_update(), order_id=order_id)
        if not _checkout_owned(request, order):
            return JsonResponse({"success": False, "message": "Тази поръчка не е ваша."}, status=403)
        data = json.loads(request.body)
        method = "pickup" if carrier == "pickup" else _chosen_method(data, carrier, office_methods)
        if _persist_destination(request, order, data, method) is None:
            return JsonResponse({"success": False, "message": "Непълен адрес."})

        if carrier == "speedy":
            cache.set(f"speedy_opts_{order.order_id}", {
                "speedy_contents": data.get("speedy_contents") or None,
                "parcel_weight": data.get("parcel_weight") or None,
                "parcel_count": data.get("parcel_count") or None,
                "site_id": data.get("site_id") or None,
                "office_id": data.get("office_code") or None,
            }, timeout=60 * 60)
        elif carrier == "pigeon":
            cache.set(f"pigeon_opts_{order.order_id}", {
                "city_id": data.get("city_id") or None,
                "street_id": data.get("street_id") or None,
                "street_number": data.get("street_number") or None,
                "office_id": data.get("office_code") or None,
            }, timeout=60 * 60 * 24 * 7)
        return JsonResponse({"success": True})
    except ValidationError as error:
        transaction.set_rollback(True)
        if error.code == "shipping_quote":
            return _shipping_quote_changed()
        return JsonResponse({"success": False, "message": error.message}, status=400)
    except (ValueError, TypeError, AttributeError):
        transaction.set_rollback(True)
        return JsonResponse({"success": False, "message": "Невалидни данни за доставка."}, status=400)


def apply_coupon_discount(order, *, destination_changed=False):
    """Recalculate saved and total from the merchandise subtotal.

    Line prices stay as snapshotted at checkout. ``saved`` is the only reduction.
    """
    saved = order.discount_for_subtotal(order.sub_total, without_coupon=0)
    _sub_total, saved, total = order.totals_for_merchandise(order.sub_total, saved)
    order.saved = saved
    order.total = total
    fields = ["saved", "total"]
    if destination_changed:
        fields.extend(["address", "shipping", "prize_free_shipping", "shipping_service", "tracking_id"])
    order.save(update_fields=fields)


def _lock_coupon_checkouts(coupon, order_pk):
    checkouts = Q(pk=order_pk)
    if coupon.usage_limit == 1:
        other_ids = store_models.Order.objects.filter(
            coupons=coupon,
            order_status="initiated",
            coupon_redemption__isnull=True,
        ).values("pk")
        checkouts |= Q(pk__in=other_ids)
    # A transfer can touch two checkouts. Acquire their locks in the same order.
    return {
        order.pk: order
        for order in store_models.Order.objects.filter(checkouts).order_by("pk").select_for_update()
    }


@csrf_exempt
def _econt_match(items, query):
    folded = (query or "").strip().casefold()
    if len(folded) < 2:
        return []
    matched = [
        item for item in items
        if folded in (item.get("name") or "").casefold() or folded in (item.get("postal_code") or "").casefold()
    ]
    matched.sort(key=lambda item: 0 if (item.get("name") or "").casefold().startswith(folded) else 1)
    return matched[:10]


def _econt_cached(key, url, payload, slim):
    cached = cache.get(key)
    if cached is None:
        cached = slim(econt_request(url, payload))
        cache.set(key, cached, 60 * 60 * 24)
    return cached


def econt_find_cities(request):
    try:
        cities = _econt_cached(
            "econt_cities",
            "https://ee.econt.com/services/Nomenclatures/NomenclaturesService.getCities.json",
            {"countryCode": "BGR"},
            lambda data: [{
                "id": city.get("id"),
                "name": city.get("name") or "",
                "postal_code": city.get("postCode") or "",
            } for city in data.get("cities") or []],
        )
        return JsonResponse({"cities": _econt_match(cities, request.GET.get("q"))})
    except Exception as exc:
        return JsonResponse({"cities": [], "error": str(exc)})


def econt_find_offices(request):
    city_id = request.GET.get("city_id")
    if not city_id:
        return JsonResponse({"offices": []})
    try:
        offices = _econt_cached(
            f"econt_offices_{city_id}",
            "https://ee.econt.com/services/Nomenclatures/NomenclaturesService.getOffices.json",
            {"countryCode": "BGR", "cityID": int(city_id)},
            lambda data: [{
                "id": office.get("code") or "",
                "name": office.get("name") or "",
                "type": "locker" if office.get("isAPS") else "office",
                "postal_code": ((office.get("address") or {}).get("city") or {}).get("postCode") or "",
            } for office in data.get("offices") or []],
        )
        return JsonResponse({"offices": offices})
    except Exception as exc:
        return JsonResponse({"offices": [], "error": str(exc)})


def econt_find_streets(request):
    city_id = request.GET.get("city_id")
    if not city_id:
        return JsonResponse({"streets": []})
    try:
        streets = _econt_cached(
            f"econt_streets_{city_id}",
            "https://ee.econt.com/services/Nomenclatures/NomenclaturesService.getStreets.json",
            {"cityID": int(city_id)},
            lambda data: [{
                "id": street.get("id"),
                "name": street.get("name") or "",
            } for street in data.get("streets") or []],
        )
        return JsonResponse({"streets": _econt_match(streets, request.GET.get("q"))})
    except Exception as exc:
        return JsonResponse({"streets": [], "error": str(exc)})


def _econt_quote(order, params, is_cod):
    goods = float(_goods_total(order))
    weight = 0.0
    for item in order.order_items.all():
        try:
            weight += float(getattr(item.product, "weight", 0) or 0.1) * float(item.qty or 0)
        except Exception:
            continue
    office = params.get("office_id") or ""
    data = econt_request("https://delivery.econt.com/services/OrdersService.getPrice.json", {
        "orderNumber": "",
        "status": "pending",
        "orderSum": goods,
        "cod": is_cod,
        "payAfterAccept": True,
        "payAfterTest": False,
        "currency": "EUR",
        "customerInfo": {
            "name": params.get("name") or "Получател",
            # Econt requires a valid phone even when checkout only asks for a price.
            "phone": params.get("phone") or STORE_PHONE,
            "email": params.get("email") or "",
            "countryCode": "BG",
            "cityName": params.get("city") or "",
            "postCode": params.get("post_code") or "",
            "officeCode": office,
            "address": "" if office else (params.get("address") or ""),
        },
        "items": [{
            "name": "Поръчка",
            "count": 1,
            "totalPrice": goods,
            "totalWeight": weight or 0.1,
        }],
    })
    price = data.get("receiverDueAmount")
    if price is None:
        price = data.get("totalPrice")
    quote = {"price": float(price), "currency": data.get("currency") or "EUR"} if price is not None else None
    return quote


def speedy_find_sites(request):
    q = request.GET.get("q") or request.POST.get("q")
    if not q:
        return JsonResponse({"sites": []})
    try:
        data = speedy_v1_find_sites(q)
        return JsonResponse(data)
    except Exception as e:
        return JsonResponse({"sites": [], "error": str(e)})


@csrf_exempt
def speedy_find_offices(request):
    site_id = request.GET.get("site_id") or request.POST.get("site_id")
    if not site_id:
        return JsonResponse({"offices": []})
    try:
        data = speedy_v1_find_offices(int(site_id))
        return JsonResponse(data)
    except Exception as e:
        return JsonResponse({"offices": [], "error": str(e)})


def _speedy_quote(order, params, is_cod):
    site_id = params.get("site_id")
    office_id = params.get("office_id")
    address_line = params.get("address") or (order.address.address if order.address else "")
    recipient_party = {"privatePerson": True}
    if office_id and office_id.isdigit():
        recipient_party["pickupOfficeId"] = int(office_id)
    else:
        # Speedy v1 expects addressLocation (countryId + siteId/siteName) separate from address lines
        addr_loc = {"countryId": 100}
        city = params.get("city") or (order.address.city if order.address else "")
        if site_id and site_id.isdigit():
            addr_loc["siteId"] = int(site_id)
        elif city:
            addr_loc["siteName"] = city

        addr_lines = {}
        if address_line:
            addr_lines["address"] = address_line

        recipient_party["addressLocation"] = addr_loc
        if addr_lines:
            recipient_party["address"] = addr_lines

    # Compute total weight (qty * 0.1)
    total_weight = 0.0
    for item in order.order_items.all():
        try:
            total_weight += 0.1 * float(item.qty)
        except Exception:
            continue
    parcels = [{"weight": max(0.01, round(total_weight, 3) or 0.1)}]

    calc_request = {
        "payer": "RECIPIENT" if is_cod else "SENDER",
        "documents": False,
        "palletized": False,
        "parcels": parcels,
        "recipient": recipient_party,
    }
    if getattr(settings, "SPEEDY_DROPOFF_OFFICE_ID", None):
        calc_request["sender"] = {"dropoffOfficeId": int(settings.SPEEDY_DROPOFF_OFFICE_ID)}
    # Add autoAdjustPickupDate so Speedy quotes next valid pickup even when office is closed
    service_block = {"autoAdjustPickupDate": True}
    if is_cod:
        # Merchandise-only COD amount (exclude shipping): sub_total - saved
        try:
            goods_total = round2(Decimal(str(order.sub_total or 0)) - Decimal(str(order.saved or 0)))
            if goods_total < Decimal("0.00"):
                goods_total = Decimal("0.00")
        except Exception:
            goods_total = Decimal(str(order.sub_total or 0))
        service_block["additionalServices"] = {
            "cod": {"amount": float(goods_total), "processingType": "CASH"}
        }
    calc_request["service"] = service_block
    calc_response = speedy_v1_calculate(calc_request)
    if calc_response.get("error"):
        raise ValidationError("Проверете данните за доставка със Спиди.")
    # Try to extract a single price/total
    quote = None
    calcs = (calc_response or {}).get("calculations") or (calc_response or {}).get("services") or []
    if calcs:
        first = calcs[0]
        service_id = first.get("serviceId") or (first.get("service") or {}).get("id") or first.get("id")
        pricing = first.get("price") or {}
        # Prefer total; fallback to amount
        numeric_price = None
        if isinstance(pricing, dict):
            numeric_price = next((pricing[key] for key in ("total", "amount", "totalLocal", "amountLocal") if pricing.get(key) is not None), None)
            currency = pricing.get("currency") or pricing.get("currencyLocal") or first.get("currency") or "EUR"
        else:
            # Some responses might have flat total/amount at the top level
            numeric_price = first.get("total") or first.get("amount")
            currency = first.get("currency") or "EUR"
        quote = {
            "serviceId": service_id,
            "price": float(numeric_price) if isinstance(numeric_price, (int, float)) else None,
            "currency": currency,
        }
    return quote


@csrf_exempt
def pigeon_find_cities(request):
    query = (request.GET.get("q") or "").strip()
    if len(query) < 2:
        return JsonResponse({"cities": []})
    try:
        body = pigeon_request("GET", "/cities", params={"name": query, "per_page": 20})
        cities = []
        for city in (body or {}).get("data") or []:
            cities.append({
                "id": city.get("id"),
                "name": city.get("name") or "",
                "type": city.get("type") or "",
                "postal_code": city.get("postal_code") or "",
            })
        if not (body or {}).get("success") and not cities:
            return JsonResponse({"cities": [], "error": (body or {}).get("message") or ""})
        return JsonResponse({"cities": cities})
    except Exception as exc:
        return JsonResponse({"cities": [], "error": str(exc)})


@csrf_exempt
def pigeon_find_streets(request):
    city_id = request.GET.get("city_id")
    query = (request.GET.get("q") or "").strip()
    if not city_id or len(query) < 2:
        return JsonResponse({"streets": []})
    try:
        body = pigeon_request("GET", f"/cities/{int(city_id)}/streets", params={"name": query, "per_page": 100})
        streets = list((body or {}).get("data") or [])
        folded = query.casefold()

        def rank(street):
            name = (street.get("name") or "").casefold()
            if name == folded:
                return 0
            if name.startswith(folded):
                return 1
            return 2

        streets.sort(key=rank)
        return JsonResponse({"streets": [{
            "id": street.get("id"),
            "name": street.get("name") or "",
            "type": street.get("type") or "",
            "postal_code": street.get("postal_code") or "",
        } for street in streets[:10]]})
    except Exception as exc:
        return JsonResponse({"streets": [], "error": str(exc)})


@csrf_exempt
def pigeon_find_offices(request):
    city_id = request.GET.get("city_id")
    if not city_id:
        return JsonResponse({"offices": []})
    try:
        # shortcut: one page of 100 offices, page through if a city grows past that
        body = pigeon_request("GET", "/offices", params={"city_id": int(city_id), "per_page": 100})
        offices = []
        for office in (body or {}).get("data") or []:
            offices.append({
                "id": office.get("id"),
                "name": office.get("name") or "",
                "type": office.get("type") or "office",
                "postal_code": office.get("postal_code") or "",
                "address": office.get("address") or "",
            })
        return JsonResponse({"offices": offices})
    except Exception as exc:
        return JsonResponse({"offices": [], "error": str(exc)})


def _pigeon_quote(order, params, is_cod):
    pickup = pigeon_pickup()
    if not pickup:
        raise ValueError("Pigeon quote unavailable")
    delivery_type = params.get("delivery_type") or "address"
    if delivery_type not in ("address", "office", "locker"):
        delivery_type = "address"
    service_codes = {"shipment_test_before_payment": True}
    if is_cod:
        service_codes["cod_amount"] = float(_goods_total(order))
    payload = {
        "pickup_type": pickup["pickup_type"],
        **({"pickup_office_id": pickup["pickup_office_id"]} if pickup["pickup_type"] == "office" else {"pickup_address": pickup.get("pickup_address") or {}}),
        "delivery_type": delivery_type,
        "packages": [pigeon_package(order)],
        "service_type": "standard",
        "who_pays": "receiver" if is_cod else "sender",
        "service_codes": service_codes,
    }
    if delivery_type in ("office", "locker"):
        office_id = params.get("office_id")
        if not office_id or not str(office_id).isdigit():
            raise ValidationError("Няма избран офис")
        payload["delivery_office_id"] = int(office_id)
    else:
        city_id = params.get("city_id")
        if not city_id or not str(city_id).isdigit():
            raise ValidationError("Няма избран град")
        delivery_address = {"city_id": int(city_id)}
        if params.get("street_id", "").isdigit():
            delivery_address["street_id"] = int(params["street_id"])
        if params.get("street_number"):
            delivery_address["street_number"] = params["street_number"][:20]
        if params.get("postal_code"):
            delivery_address["postal_code"] = params["postal_code"]
        payload["delivery_address"] = delivery_address
    body = pigeon_request("POST", "/shipments/calculate", payload)
    if not (body or {}).get("success"):
        raise ValidationError("Проверете избрания офис или адрес за Pigeon Express.")
    data = (body or {}).get("data") or {}
    price = data.get("total_price")
    quote = None
    if price is not None:
        quote = {"price": float(price), "currency": data.get("currency") or "EUR"}
    return quote


def _quote_unavailable(outage_context):
    data = {"success": False, "error": "Цената за доставка не е достъпна.", "retryable": True}
    if outage_context:
        data["outage_token"] = signing.dumps(outage_context, salt="store.courier-outage")
    return JsonResponse(data, status=502)


@require_POST
@transaction.atomic
def request_delivery_review(request, order_id):
    order = _get_owned_order(request, order_id, store_models.Order.objects.select_for_update())
    receipt = reverse("store:payment_status", args=[order_id])
    if order.order_status == "shipping_review":
        return JsonResponse({"returnUrl": receipt})
    if not _checkout_open(order):
        raise Http404
    try:
        data = json.loads(request.body)
        method = data["delivery_method"]
        payment = data["payment_method"]
        fields = _destination_fields(data, method)
        if payment not in ("card", "cash_on_delivery") or method == "pickup" or method not in dict(customer_models.Address.DELIVERY_CHOICES):
            raise ValueError
        proof = signing.loads(data["outage_token"], salt="store.courier-outage", max_age=SHIPPING_QUOTE_MAX_AGE)
        _, offer = quoted_shipping(order, request.user, None, method in customer_models.OFFICE_DELIVERY_METHODS)
        if proof != [*_shipping_quote_context(order, fields, payment), offer.reward_key if offer else None]:
            raise signing.BadSignature()
        if not fields["city"] or not customer_models.delivery_is_complete(fields["phone"], method, fields["office_code"], fields["city"], fields["address"]):
            raise ValueError
        if method in ("econt", "pigeon") and not (fields["city_id"] and fields["street_id"] and fields["street_number"]):
            raise ValueError
        _validate_contact(fields)
    except signing.BadSignature:
        return _shipping_quote_changed()
    except ValidationError as error:
        return JsonResponse({"message": error.message}, status=400)
    except (ValueError, KeyError, TypeError, AttributeError):
        return JsonResponse({"message": "Проверете името, телефона, имейла и данните за доставка."}, status=400)
    try:
        validate_order_stock(order)
    except UnavailableSelection as error:
        return JsonResponse({"message": str(error)}, status=409)
    attempt = order.stripe_checkout_attempts.order_by("-pk").first()
    if attempt:
        existing = _resolve_stripe_checkout(order, attempt)
        if existing:
            return JsonResponse(existing)
    if not reserve_shipping_reward(order, offer.prize if offer else None):
        return _shipping_quote_changed()
    order.address = _snapshot_address(order, request.user if request.user.is_authenticated else None, fields)
    order.payment_method = payment
    order.order_status = "shipping_review"
    order.payment_status = "processing"
    order.shipping = 0
    order.total = _goods_total(order)
    order.shipping_service = None
    order.prize_free_shipping = bool(offer and offer.prize)
    order.save(update_fields=["address", "payment_method", "order_status", "payment_status", "shipping", "total", "shipping_service", "prize_free_shipping"])
    # The shopper may already have edited this cart in another tab.
    cart = session_cart(request)
    keys = ("product_id", "size", "model", "qty", "note", "mystery_device_models")
    lines = list(cart.select_for_update().order_by("pk").values_list("pk", *keys))
    ordered = [tuple(getattr(line, key) for key in keys) for line in order.order_items.all().order_by("pk") if not line.is_prize]
    if [line[1:] for line in lines] == ordered:
        cart.filter(pk__in=[line[0] for line in lines]).delete()
    return JsonResponse({"returnUrl": receipt})


@require_http_methods(["GET", "POST"])
def courier_quote(request, order_id, carrier, office_methods):
    order = _get_checkout(request, order_id)
    provider = {"econt": _econt_quote, "speedy": _speedy_quote, "pigeon": _pigeon_quote}[carrier]
    if request.method == "GET":
        params = request.GET
        payment = params.get("payment")
        is_cod = payment == "cod" if payment is not None else order.payment_method == "cash_on_delivery"
    else:
        try:
            data = json.loads(request.body)
            payment_method = data.get("payment_method")
            if payment_method not in ("card", "cash_on_delivery"):
                raise ValueError
            method = _chosen_method(data, carrier, office_methods)
            fields = _destination_fields(data, method)
            office_code = fields["office_code"]
            if method in office_methods:
                if not office_code or (carrier != "econt" and not office_code.isdecimal()):
                    raise ValueError
            elif not fields["city"] or not fields["address"]:
                raise ValueError
            elif carrier == "pigeon" and not (fields["street_id"].isdecimal() and fields["street_number"]):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            return JsonResponse({"success": False, "error": "Невалидни данни за доставка."}, status=400)
        params = {
            **_shipping_destination(fields),
            "office_id": office_code,
            "postal_code": fields["post_code"],
            "delivery_type": {"pigeon_office": "office", "pigeon_locker": "locker"}.get(method, "address"),
        }
        is_cod = payment_method == "cash_on_delivery"

    outage = None
    if request.method == "POST":
        _, offer = quoted_shipping(order, request.user, None, method in office_methods)
        outage = [*_shipping_quote_context(order, fields, payment_method), offer.reward_key if offer else None]
    try:
        quote = provider(order, params, is_cod)
    except ValidationError as error:
        return JsonResponse({"success": False, "error": error.message}, status=400 if request.method == "POST" else 200)
    except requests.HTTPError as error:
        code = error.response.status_code if error.response is not None else None
        if code in (401, 403, 408, 429) or (code is not None and code >= 500):
            return _quote_unavailable(outage)
        return JsonResponse({"success": False, "error": "Проверете данните за доставка или изберете друг офис или адрес."}, status=400)
    except (requests.Timeout, requests.ConnectionError, requests.exceptions.JSONDecodeError):
        return _quote_unavailable(outage)
    except Exception:
        logger.exception("Could not calculate the %s delivery price", carrier)
        return _quote_unavailable(outage)

    result = {"success": True, "quote": quote}
    if request.method == "POST":
        if not quote or quote["price"] is None or str(quote["currency"]).upper() != "EUR":
            return _quote_unavailable(outage)
        try:
            price = store_models.Order.as_money(quote["price"])
        except InvalidOperation:
            return _quote_unavailable(outage)
        if not price.is_finite() or not 0 <= price < Decimal("10000000000"):
            return _quote_unavailable(outage)
        result["quote"]["price"] = float(price)
        charge, offer = quoted_shipping(order, request.user, price, method in office_methods)
        result["delivery"] = {"charge": charge, "total": _goods_total(order) + charge, "reason": offer.reason if offer else ""}
        result["quote_token"] = _sign_shipping_quote(order, fields, payment_method, price, charge, offer)
    return JsonResponse(result)


def round2(val):
    return Decimal(val).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def get_category_ancestors(category):
    ancestors = []
    while category.parent:
        ancestors.append(category.parent)
        category = category.parent
    return ancestors[::-1]


def clear_cart_items(request):
    session_cart(request).delete()


def _product_prices(product, choices, size=None, model=None):
    selected = next((row for row in choices if (row["size"], row["model"]) == (size, model)), None)
    matching_choices = [
        row for row in choices if product.catalog_price is not None
        and (not size or row["size"] == size) and (not model or row["model"] == model)
        and product.catalog_price + Decimal(str(row["delta"])) >= 0
    ]
    deltas = [row["delta"] for row in matching_choices if row["qty"]]
    delta = Decimal(str(selected["delta"] if selected else min(deltas, default=0)))
    regular = product.price + delta if product.price is not None else None
    price = product.catalog_price + delta if product.catalog_price is not None else None
    if product.catalog_weekly or product.catalog_sale:
        for choice in choices:
            extra = Decimal(str(choice["delta"]))
            choice["discount_percent"] = discount_percentage(product.price + extra, product.catalog_price + extra)
    return {
        "matches": bool(matching_choices),
        "display_sale": product.catalog_price if product.catalog_weekly or product.catalog_sale else None,
        "selected": selected,
        "display_regular": regular,
        "display_price": price,
        "display_discount": discount_percentage(regular, price) if selected or deltas else 0,
        "price_varies": len(set(deltas)) > 1,
        "can_purchase": selected and selected["qty"] and price is not None and price >= 0,
    }


def _week_expires(start):
    monday = dt_datetime.combine(start + dt_timedelta(weeks=1), dt_datetime.min.time())
    return timezone.make_aware(monday, timezone.get_default_timezone())


def index(request):
    public = public_products(Taxonomy()).with_catalog_price().order_by("product_no", "pk")
    # Featured products
    products_list = (
        family_cards(public.filter(featured=True), "product_no", "pk")
        .select_related('category', 'category__parent', 'category__parent__parent')
        .prefetch_related('gallery_images')
    )
    products = paginate_queryset(request, products_list, 20)

    # Sale products (manually marked)
    sale_products = (
        family_cards(public.filter(on_sale=True), "product_no", "pk")
        .select_related('category', 'category__parent', 'category__parent__parent')
        .prefetch_related('gallery_images')[:12]
    )

    categories = store_models.Category.objects.filter(parent__isnull=True, status="published")
    popular_categories = (
        store_models.Category.objects
            .filter(is_popular=True, status="published")
            .select_related('parent', 'parent__parent')
    )


    # Band of the Week (50% off)
    band_of_the_week = BandOfTheWeek.get_current_week()
    band_product = public.filter(pk=band_of_the_week.product_id).select_related(
        "category__parent__parent",
    ).prefetch_related("gallery_images", "colors").first() if band_of_the_week else None
    weekly_prices = {}
    if band_product:
        inventory = PurchaseOptions(band_product, list(product_variants().filter(product=band_product)))
        weekly_prices = _product_prices(band_product, inventory.detail_context()["sku_data"])

    # --- Daily Spin (homepage wheel) ---
    try:
        today = timezone.localdate()
        from datetime import datetime as _dt, time as _time
        tz = timezone.get_current_timezone()
        tomorrow = today + dt_timedelta(days=1)
        reset_at = timezone.make_aware(_dt.combine(tomorrow, _time.min), tz)
    except Exception:
        reset_at = None

    spin_last_spin = None
    spin_can_spin = True
    if getattr(request, "user", None) and request.user.is_authenticated:
        try:
            spin_last_spin = store_models.SpinEntry.objects.filter(user=request.user).order_by("-date", "-created_at").first()
            if spin_last_spin and spin_last_spin.date == today:
                spin_can_spin = False
        except Exception:
            pass

    try:
        prizes_qs = store_models.SpinPrize.objects.filter(active=True).order_by("sort_order", "id")
        spin_prizes = [
            {
                "label": p.label,
                "type": p.prize_type,
                "discount_percent": int(p.discount_percent or 0),
                "min_order_total": float(p.min_order_total) if p.min_order_total is not None else None,
                "color": p.color or "#ffe082",
                "weight": float(p.weight or 0),
            }
            for p in prizes_qs
        ]
    except Exception:
        spin_prizes = []

    # Milestone progress (for homepage widget)
    try:
        milestones_qs = store_models.SpinMilestone.objects.filter(counts="spins", active=True).order_by("threshold_spins", "id")
        spin_milestones = [
            {
                "threshold_spins": int(m.threshold_spins),
                "label": m.label,
                "prize_type": m.prize_type,
                "discount_percent": int(m.discount_percent or 0),
                "min_order_total": float(m.min_order_total) if m.min_order_total is not None else None,
            }
            for m in milestones_qs
        ]
    except Exception:
        spin_milestones = []
    if getattr(request, "user", None) and request.user.is_authenticated:
        spin_total_spins = store_models.SpinEntry.objects.filter(user=request.user).count()
        try:
            achieved_qs = store_models.SpinMilestoneAward.objects.filter(
                user=request.user, milestone__counts="spins"
            ).select_related("milestone")
            achieved_thresholds = [int(a.milestone.threshold_spins) for a in achieved_qs]
            achieved_details = [
                {
                    "threshold_spins": int(a.milestone.threshold_spins),
                    "label": a.label,
                    "prize_type": a.prize_type,
                    "discount_percent": int(a.discount_percent or 0),
                    "min_order_total": float(a.min_order_total) if a.min_order_total is not None else None,
                    "coupon_code": a.coupon_code,
                }
                for a in achieved_qs
            ]
        except Exception:
            achieved_thresholds = []
            achieved_details = []
    else:
        spin_total_spins = 0
        achieved_thresholds = []
        achieved_details = []

    # --- Seasonal decorations (Halloween + Valentine swarms) ---
    active_campaign = store_models.StoreThemeSettings.get_active_campaign()
    if active_campaign == "halloween":
        halloween_bats_top = _generate_halloween_bats(5)
        halloween_bats_bottom = _generate_halloween_bats(5)
        valentine_hearts_top = []
        valentine_hearts_bottom = []
    elif active_campaign == "valentine":
        halloween_bats_top = []
        halloween_bats_bottom = []
        valentine_hearts_top = _generate_valentine_hearts(6)
        valentine_hearts_bottom = _generate_valentine_hearts(6)
    else:
        halloween_bats_top = []
        halloween_bats_bottom = []
        valentine_hearts_top = []
        valentine_hearts_bottom = []

    context = {
        "products": products,
        "sale_products": sale_products,
        "categories": categories,
        "popular_categories": popular_categories,
        "user_wishlist_products": get_user_wishlist_products(request),
        "band_of_the_week": band_product,
        "weekly_prices": weekly_prices,
        "band_week_end": band_of_the_week.week_start + dt_timedelta(days=6) if band_product else None,
        "band_expires": _week_expires(band_of_the_week.week_start) if band_product else None,
        # Spin widget context
        "spin_can_spin": spin_can_spin,
        "spin_last_spin": spin_last_spin,
        "spin_reset_at_iso": reset_at.isoformat() if reset_at else None,
        "spin_prizes_json": json.dumps(spin_prizes, ensure_ascii=False),
        "spin_url": reverse("store:spin_perform"),
        "spin_milestones_json": json.dumps(spin_milestones),
        "spin_milestone_progress_json": json.dumps({
            "spins": spin_total_spins,
            "achieved": achieved_thresholds,
        }),
        "spin_achieved_details_json": json.dumps(achieved_details, ensure_ascii=False),
        # Halloween swarms
        "halloween_bats_top": halloween_bats_top,
        "halloween_bats_bottom": halloween_bats_bottom,
        # Valentine swarms
        "valentine_hearts_top": valentine_hearts_top,
        "valentine_hearts_bottom": valentine_hearts_bottom,
    }
    return render(request, "store/index.html", context)


def band_of_the_week(request):
    # Parse selected date from query (?date=YYYY-MM-DD). Default to today.
    today = timezone.localdate()
    date_str = request.GET.get("date")
    try:
        selected_date = dt_datetime.strptime(date_str, "%Y-%m-%d").date() if date_str else today
    except Exception:
        selected_date = today

    # Get deal for the week of selected date; fallback to current week's if requested week has no deal
    deal = BandOfTheWeek.get_for_date(selected_date)
    if not deal:
        deal = BandOfTheWeek.get_current_week()
        # Keep selected_date unchanged; we still need it for calendar positioning
    public = public_products(Taxonomy()).with_catalog_price()
    product = public.filter(pk=deal.product_id).select_related(
        "category__parent__parent",
    ).prefetch_related("gallery_images", "colors").first() if deal else None
    if not product:
        messages.info(request, "Няма избрана каишка за тази дата.")
        return redirect("store:index")

    # Prepare breadcrumbs
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Каишка на седмицата", "url": ""},
    ]

    future = deal.week_start > BandOfTheWeek._to_week_start(today)
    inventory = PurchaseOptions(product, list(product_variants().filter(product=product)))
    variant_context = product_cart_context(inventory, session_cart(request))
    pricing = _product_prices(product, variant_context["sku_data"], model=inventory.single_model)

    # Weekly history: show last N weeks (e.g., 4) as cards, independent of selected week
    history_weeks_count = 4
    # Compute current (this) Monday; allow future weeks to be shown
    current_week_start = today - dt_timedelta(days=today.weekday())
    # Anchor to the most recent existing (can be future)
    latest_week_start = (
        BandOfTheWeek.objects
        .order_by("-week_start")
        .values_list("week_start", flat=True)
        .first()
        or current_week_start
    )
    # History pagination via offset h (blocks of N weeks), 0 = latest block, 1 = older block, etc.
    try:
        history_offset = int(request.GET.get("h", 0))
    except Exception:
        history_offset = 0
    if history_offset < 0:
        history_offset = 0
    start_base = latest_week_start - dt_timedelta(weeks=history_offset * history_weeks_count)
    # Collect N previous week starts including base
    history_starts = [start_base - dt_timedelta(weeks=i) for i in range(history_weeks_count)]
    weekly_history = (
        BandOfTheWeek.objects
        .filter(week_start__in=history_starts, product_id__in=public.values("pk"))
        .select_related("product__category")
        .prefetch_related("product__gallery_images", "product__colors")
        .order_by("-week_start")
    )
    # Compute week end (Sunday) for display ranges
    history = []
    for w in weekly_history:
        week_end = w.week_start + dt_timedelta(days=6)
        history.append({
            "deal": w,
            "start": w.week_start,
            "end": week_end,
        })
    # Determine if we can paginate further back/forward
    min_week_start = (
        BandOfTheWeek.objects
        .filter(product_id__in=public.values("pk"))
        .order_by("week_start")
        .values_list("week_start", flat=True)
        .first()
    )
    # Oldest week shown on current page is the last in history_starts
    oldest_shown = history_starts[-1] if history_starts else None
    has_next_history = bool(min_week_start and oldest_shown and oldest_shown > min_week_start)
    has_prev_history = history_offset > 0

    context = {
        "product": product,
        **pricing,
        "gallery": [image for image in [product.image, *(shot.image for shot in product.gallery_images.all())] if image],
        "deal_expires": _week_expires(deal.week_start),
        "breadcrumbs": breadcrumbs,
        "user_wishlist_products": get_user_wishlist_products(request),
        "deal_week_start": getattr(deal, 'week_start', None),
        "deal_week_end": (getattr(deal, 'week_start', None) + dt_timedelta(days=6)) if getattr(deal, 'week_start', None) else None,
        # Week state helpers
        "is_current_week": (getattr(deal, 'week_start', None) == (today - dt_timedelta(days=today.weekday()))),
        "is_future_week": future,
        # Weekly history context (last 4 weeks)
        "history": history,
        "history_offset": history_offset,
        "has_prev_history": has_prev_history,
        "has_next_history": has_next_history,
        # For highlighting the selected week in history
        "selected_week_start": (selected_date - dt_timedelta(days=selected_date.weekday())),
        "current_week_start": current_week_start,
        "selected_date": selected_date,
        **variant_context,
    }
    return render(request, "store/band_of_the_week.html", context)


def band_of_the_week_history(request):
    """AJAX: return weekly history cards (4 items) for a given date + offset h."""
    # History is anchored to latest; ignore date to avoid future weeks
    try:
        history_offset = int(request.GET.get("h", 0))
        if history_offset < 0:
            history_offset = 0
    except Exception:
        history_offset = 0

    public = public_products(Taxonomy()).values("pk")

    # Determine anchor: the latest available (can be future)
    latest_week_start = (
        BandOfTheWeek.objects
        .order_by("-week_start")
        .values_list("week_start", flat=True)
        .first()
    )
    if not latest_week_start:
        latest_week_start = BandOfTheWeek._to_week_start(timezone.localdate())

    history_weeks_count = 4
    start_base = latest_week_start - dt_timedelta(weeks=history_offset * history_weeks_count)
    history_starts = [start_base - dt_timedelta(weeks=i) for i in range(history_weeks_count)]

    weekly_history = (
        BandOfTheWeek.objects
        .filter(week_start__in=history_starts, product_id__in=public)
        .select_related("product__category")
        .prefetch_related("product__gallery_images", "product__colors")
        .order_by("-week_start")
    )
    history = []
    for w in weekly_history:
        week_end = w.week_start + dt_timedelta(days=6)
        history.append({
            "deal": w,
            "start": w.week_start,
            "end": week_end,
        })

    min_week_start = (
        BandOfTheWeek.objects
        .filter(product_id__in=public)
        .order_by("week_start")
        .values_list("week_start", flat=True)
        .first()
    )
    oldest_shown = history_starts[-1] if history_starts else None
    has_next_history = bool(min_week_start and oldest_shown and oldest_shown > min_week_start)
    has_prev_history = history_offset > 0

    html = render_to_string("store/_botw_history_cards.html", {"history": history})
    return JsonResponse({
        "success": True,
        "html": html,
        "h": history_offset,
        "has_prev": has_prev_history,
        "has_next": has_next_history,
    })


def category_from_path(request, category_path):
    # Staff can open a disabled category from the admin "View" link.
    category = None
    parent = None
    for slug in category_path.strip("/").split("/"):
        candidates = Category.objects.filter(slug=slug, parent=parent).order_by("sku", "pk")
        category = candidates.filter(status="published").first()
        if category is None and request.user.is_staff:
            category = candidates.first()
        if category is None or (parent is not None and slug == "all" and not request.user.is_staff):
            raise Http404
        parent = category
    return category




def listing_taxonomy(request, category):
    taxonomy = Taxonomy()
    if request.user.is_staff and category.pk not in taxonomy.paths:
        return Taxonomy(preview_category=category)
    return taxonomy


def redirect_old_product(request, category_path, product_slug):
    alias = get_object_or_404(store_models.ProductURLAlias, path=f"{category_path}/{product_slug}")
    product = get_object_or_404(public_products(Taxonomy()), pk=alias.product_id)
    destination = product.get_absolute_url()
    query = request.META.get("QUERY_STRING")
    if query:
        destination += "?" + query
    return redirect(destination, permanent=True, preserve_request=request.method == "POST")


@require_http_methods(["GET", "HEAD", "POST"])
def product_detail(request, category_path, product_slug):
    try:
        category = category_from_path(request, category_path)
    except Http404:
        return redirect_old_product(request, category_path, product_slug)
    candidates = (
        Product.objects.filter(slug=product_slug, category=category).with_catalog_price()
        .select_related("category", "category__parent", "category__parent__parent")
        .prefetch_related("gallery_images", "colors", "variants__variant_items")
        .order_by("pk")
    )
    product = candidates.filter(status="published").first()
    if product is None and request.user.is_staff:
        product = candidates.first()
    if product is None:
        return redirect_old_product(request, category_path, product_slug)

    inventory = PurchaseOptions(product, list(product_variants().filter(product=product)))
    variant_context = product_cart_context(inventory, session_cart(request))
    choices = variant_context["sku_data"]
    data = request.POST if request.method == "POST" else request.GET
    size, model = data.get("size") or None, data.get("model") or inventory.single_model
    pricing = _product_prices(product, choices, size, model)
    selected = pricing["selected"]
    error = ""
    if request.method == "POST" and "review" not in data:
        if data.get("id") != str(product.pk) or data.get("item_id"):
            return HttpResponseBadRequest()
        if selected and (size or "", model or "") == (data.get("reviewed_size", ""), data.get("reviewed_model", "")):
            response = add_to_cart(request)
            if response.status_code == 200:
                return redirect("store:cart")
            error = json.loads(response.content)["error"]
        else:
            error = "Проверете избрания вариант и цената преди добавяне."

    if request.method != "POST" and (request.GET.get("size") or request.GET.get("model")):
        if not pricing["matches"] or (not category.is_color_family and not pricing["can_purchase"]):
            return redirect(product.get_absolute_url())
    others = public_products(listing_taxonomy(request, category)).exclude(pk=product.pk)
    cards = others.with_catalog_price().select_related("category__parent__parent").prefetch_related("gallery_images")
    colors = []
    if category.is_color_family:
        siblings = others.filter(category=category).only("slug", "product_no", "name", "image").prefetch_related("colors")
        colors = sorted([product, *siblings], key=lambda color: (color.product_no, color.pk))
        related_products = []
        if category.parent_id:
            # Show different designs instead of repeating their colourways in the recommendations.
            related_products = (
                cards.filter(category__parent_id=category.parent_id).exclude(category=category)
                .order_by("category_id", "product_no", "pk").distinct("category_id")[:4]
            )
    else:
        related_products = paginate_queryset(request, cards.filter(category=category).order_by("product_no", "pk"), 12)

    gallery = [field for field in [product.image, *(shot.image for shot in product.gallery_images.all())] if field]
    # Breadcrumbs (use full path, using select_related category for zero extra queries)
    ancestors = get_category_ancestors(product.category)
    breadcrumbs = [{"label": "Начална Страница", "url": reverse("store:index")}]
    for ancestor in ancestors:
        breadcrumbs.append({"label": ancestor.title, "url": ancestor.get_absolute_url})
    breadcrumbs.append({"label": category.title, "url": "" if category.is_color_family else category.get_absolute_url})
    if not category.is_color_family:
        breadcrumbs.append({"label": product.name, "url": ""})

    context = {
        "product": product,
        "gallery": gallery,
        "colorways": colors,
        "option_label": category.family_option_label if category.is_color_family else "",
        "category_path": category_path,
        "color_query": urlencode({k: v for k, v in (("size", size), ("model", model)) if v}) if pricing["matches"] else "",
        "products": related_products,
        "user_wishlist_products": get_user_wishlist_products(request),
        "breadcrumbs": breadcrumbs,
        **pricing,
        "cart_error": error,
        "free_shipping_threshold": FREE_SHIPPING_THRESHOLD,
        "posted_devices": request.POST.getlist("mystery_devices[]"),
        "chosen_size": size,
        "chosen_model": model,
        "length_guide": next((v for v in product.variants.all() if v.variant_type == "length" and v.variant_items.all()), None),
        "pickup_city": PICKUP_CITY,
        **variant_context,
        "staff_preview": request.user.is_staff and product.status != "published",
    }
    # For mystery box, provide only the product's model groups as-is
    if getattr(product, "is_mystery_box", False):
        try:
            product_groups = (
                product.model_groups
                .all()
                .prefetch_related("device_models")
                .order_by("sort_order", "name")
            )
        except Exception:
            product_groups = []
        groups_for_ui = []
        for g in product_groups:
            # Ensure a stable, human-friendly order within each group
            try:
                devices_qs = g.device_models.all().order_by("sort_order", "name")
            except Exception:
                devices_qs = g.device_models.all()
            devices_list = list(devices_qs)
            if devices_list:
                groups_for_ui.append({"group": g, "devices": devices_list})
        context["mystery_groups"] = groups_for_ui
    response = render(request, "store/product_detail.html", context)
    if context["staff_preview"] or any(node.status != "published" for node in [*ancestors, category]):
        response["X-Robots-Tag"] = "noindex, follow"
        response["Cache-Control"] = "private, no-store"
    return response


@require_POST
@transaction.atomic
def add_to_cart(request):
    item_id = request.POST.get("item_id")
    product_id = request.POST.get("id")
    size = request.POST.get("size") or None
    model = request.POST.get("model") or None
    try:
        change = int(request.POST.get("qty", ""))
    except ValueError:
        return JsonResponse({"error": "Невалидно количество."}, status=400)
    if not change or abs(change) > 2_147_483_647 or max(len(size or ""), len(model or "")) > 100:
        return JsonResponse({"error": "Невалидна заявка."}, status=400)
    if any(value and (len(value) > 10 or not value.isascii() or not value.isdecimal()
                      or int(value) > 2_147_483_647) for value in (item_id, product_id)):
        return JsonResponse({"error": "Невалидна заявка."}, status=400)
    user = request.user if request.user.is_authenticated else None
    lines = session_cart(request)
    if item_id:
        line = lines.filter(pk=item_id).first()
        if line is None:
            return JsonResponse({"error": "Артикулът не е намерен."}, status=404)
        product_id = line.product_id
    else:
        if not product_id or change < 1:
            return JsonResponse({"error": "Невалидна заявка."}, status=400)
        line = None

    # Serialize changes to one existing basket, including its first line for a new listing.
    cart_id = request.session.get("cart_id")
    if cart_id:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", ["store cart:" + cart_id])
    product = Product.objects.filter(pk=product_id).first()
    if product is None:
        return JsonResponse({"error": "Продуктът не е намерен."}, status=404)
    siblings = list(lines.filter(product=product).select_for_update().order_by("pk"))
    if item_id:
        line = next((item for item in siblings if item.pk == line.pk), None)
        if line is None:
            return JsonResponse({"error": "Артикулът не е намерен."}, status=404)
    elif not product.is_mystery_box:
        line = next((item for item in siblings if (item.size or None, item.model or None) == (size, model)), None)

    if line is None:
        line = store_models.Cart(product=product, size=size, model=model, user=user)
        if product.is_mystery_box:
            note = request.POST.get("note") or ""
            line.note = note if not note.startswith(("prize:spin:", "prize:milestone:")) else ""
            line.mystery_device_models = request.POST.getlist("mystery_devices") or request.POST.getlist("mystery_devices[]")
    line.qty = (line.qty or 0) + change
    if line.qty < 1:
        line.delete()
        line.sub_total = 0
        message = "Продуктът е премахнат от количката."
    else:
        try:
            # A stale sibling must be removable. Validate only the selected product's lines on addition.
            matching = [item for item in siblings if item.pk != line.pk]
            from store.outgoing import live
            if live():
                matching.extend(lines.exclude(product=product))
            price = purchase_lines([line, *matching])[0][3]
        except UnavailableSelection as exc:
            if change < 0 and line.price is not None:
                # A cart that became overstocked can be reduced one unit at a time.
                price = line.price
            else:
                result = {"error": str(exc)}
                if item_id:
                    result.update(cart_totals(list(lines), request.user))
                return JsonResponse(result, status=409)
        if not request.session.get("cart_id"):
            request.session["cart_id"] = token_hex(16)
            lines = session_cart(request)
        line.cart_id = request.session["cart_id"]
        line.price = price
        line.sub_total = price * line.qty
        message = "Koличката е обновена" if line.pk else "Продуктът е добавен в количката"
        line.save()

    recalc_cart_group_promos(lines.filter(product=product))
    current = list(lines)
    if line.pk:
        line = next(item for item in current if item.pk == line.pk)
    return JsonResponse({
        "message": message,
        "item_sub_total": "{:,.2f}".format(line.sub_total),
        "current_qty": max(line.qty, 0),
        **cart_totals(current, request.user),
    })


def cart(request):
    lines = session_cart(request)
    recalc_cart_group_promos(lines)
    items = list(lines.select_related("product__category__parent__parent").prefetch_related("product__colors"))
    limits = cart_quantity_limits(items)
    for item in items:
        item.max_qty = limits[item.pk]
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Магазин", "url": reverse("store:shop")},
        {"label": "Количка", "url": ""},
    ]

    subtotal = sum(item.sub_total or 0 for item in items)
    context = {
        "items": items,
        "cart_sub_total": subtotal,
        "breadcrumbs": breadcrumbs,
        "shipping_offer": office_shipping_offer(request.user, subtotal) if items else None,
    }
    return render(request, "store/cart.html", context)


def cart_totals(lines, user):
    subtotal = sum(item.sub_total or 0 for item in lines)
    limits = cart_quantity_limits(lines)
    return {
        "total_cart_items": sum(item.qty or 0 for item in lines),
        "cart_sub_total": "{:,.2f}".format(subtotal),
        "shipping_html": render_to_string(
            "store/_shipping_offer.html", {"offer": office_shipping_offer(user, subtotal)},
        ) if lines else "",
        "lines": {str(item.pk): {
            "qty": item.qty, "max_qty": limits[item.pk],
            "unit_price": str(item.price),
            "sub_total": str(item.sub_total),
            "free_units": item.promo_free_units,
        } for item in lines},
    }


@require_POST
@transaction.atomic
def delete_cart_item(request):
    item_id = request.POST.get("item_id", "")
    if not re.fullmatch(r"[0-9]{1,10}", item_id) or int(item_id) > 2_147_483_647:
        return JsonResponse({"error": "Невалиден артикул."}, status=400)
    lines = session_cart(request)
    item = lines.filter(pk=item_id).first()
    if item is None:
        return JsonResponse({"error": "Артикулът не е намерен."}, status=404)
    item.delete()
    recalc_cart_group_promos(lines.filter(product_id=item.product_id))
    return JsonResponse({
        "message": "Продуктът е премахнат от количката.",
        **cart_totals(list(lines), request.user),
    })


@transaction.atomic
def create_order(request):
    # Only allow POST; on GET direct the user back to the cart
    if request.method != "POST":
        messages.warning(request, "Моля, направете поръчка от количката.")
        return redirect("store:cart")

    user = request.user if request.user.is_authenticated else None
    cart_lines = session_cart(request)
    items = list(cart_lines.select_for_update().order_by("pk"))
    if not items:
        messages.error(request, "Количката е празна.")
        return redirect("store:cart")

    try:
        selections = purchase_lines(items)
    except UnavailableSelection as exc:
        messages.error(request, str(exc))
        return redirect("store:cart")
    packing_codes = order_packing([(line, product, option) for line, product, option, _ in selections])
    for line, product, option, price in selections:
        line.price = price
    store_models.Cart.objects.bulk_update(items, ["price"])
    recalc_cart_group_promos(cart_lines)
    items = list(cart_lines)
    cart_sub_total = sum(item.sub_total or 0 for item in items)
    order = store_models.Order.objects.create(
        customer=user, sub_total=cart_sub_total, shipping=0, total=cart_sub_total,
    )

    for i in items:
        # Snapshot price and sub_total exactly as in cart to avoid rounding/alloc mismatch
        line_price = Decimal(str(i.price or 0))
        sub_total_snapshot = Decimal(str(i.sub_total or 0))
        store_models.OrderItem.objects.create(
            order=order,
            product_id=i.product_id,
            **packing_codes[i.pk],
            qty=i.qty,
            model=i.model,
            size=i.size,
            price=line_price,
            sub_total=sub_total_snapshot,
            note=getattr(i, "note", None),
            mystery_device_models=getattr(i, "mystery_device_models", None),
        )

    sync_order_milestones(request.user)
    apply_mystery_box_prizes(order, request.user)
    from store.outgoing import live
    if live():
        request.session["paid_cart_snapshot"] = [str(order.order_id), [[line.pk,line.qty] for line in items]]
    _remember_checkout(request, order)
    return redirect("store:checkout", order.order_id)


def _remember_checkout(request, order):
    owned = [str(item) for item in (request.session.get("checkout_order_ids") or [])]
    token = str(order.order_id)
    if token not in owned:
        owned.append(token)
        request.session["checkout_order_ids"] = owned
        request.session.modified = True


def _order_owned(request, order):
    if order.customer_id:
        return request.user.is_authenticated and request.user.id == order.customer_id
    owned = [str(item) for item in (request.session.get("checkout_order_ids") or [])]
    return str(order.order_id) in owned


def _checkout_open(order):
    return order.order_status == "initiated" and order.payment_status in ("processing", "failed")


def _checkout_owned(request, order):
    return _checkout_open(order) and _order_owned(request, order)


def _get_owned_order(request, order_id, queryset=None):
    if queryset is None:
        queryset = store_models.Order.objects.all()
    try:
        order = get_object_or_404(queryset, order_id=order_id)
    except store_models.Order.MultipleObjectsReturned:
        raise Http404 from None
    if not _order_owned(request, order):
        raise Http404
    return order


def _get_checkout(request, order_id):
    order = _get_owned_order(request, order_id)
    if not _checkout_open(order):
        raise Http404
    return order


def _coupon_change_denied(request, order):
    """Why this visitor cannot change the coupon, or None when they can."""
    if order.order_status != "initiated":
        return "Купонът може да се промени само преди плащане."
    if not _checkout_owned(request, order):
        return "Тази поръчка не е ваша."
    return None


def _prefetch_checkout_items(order):
    models.prefetch_related_objects([order], models.Prefetch(
        "order_items",
        queryset=store_models.OrderItem.objects.select_related("product__category__parent__parent")
        .prefetch_related("product__colors"),
    ))


def _checkout_shipping_context(user, order):
    goods = goods_after_coupon(order)
    return {"goods_total": goods, "shipping_offer": office_shipping_offer(user, goods, order)}


def _coupon_json(order, message, user):
    _prefetch_checkout_items(order)
    return JsonResponse({
        "success": True,
        "message": message,
        "summary_html": render_to_string("store/_checkout_summary.html", {"order": order, **_checkout_shipping_context(user, order)}),
        "items_html": render_to_string("store/_checkout_items.html", {"order": order}),
    })


def coupon_apply(request, order_id):
    try:
        order = store_models.Order.objects.get(order_id=order_id)
    except store_models.Order.DoesNotExist:
        msg = "Поръчката не беше намерена."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': False, 'message': msg})
        messages.error(request, msg)
        return redirect("store:cart")

    if request.method == "POST":
        coupon_code = request.POST.get("coupon_code")

        def reject(msg):
            if request.headers.get("x-requested-with") == "XMLHttpRequest":
                return JsonResponse({"success": False, "message": msg})
            messages.error(request, msg)
            return redirect("store:checkout", order.order_id)

        denied = _coupon_change_denied(request, order)
        if denied:
            return reject(denied)

        normalized = store_models.Coupon.normalize_code(coupon_code)
        if not normalized:
            return reject("Моля, въведете купон.")

        with transaction.atomic():
            coupon = (
                store_models.Coupon.objects.select_for_update()
                .filter(code=normalized)
                .first()
            )
            if coupon is None:
                return reject("Купонът не съществува.")
            locked_orders = _lock_coupon_checkouts(coupon, order.pk)
            locked_order = locked_orders.pop(order.pk, None)
            if locked_order is None:
                raise Http404
            order = locked_order
            denied = _coupon_change_denied(request, order)
            if denied:
                return reject(denied)
            reason = coupon.rejection_reason(order, request.user)
            if reason:
                return reject(reason)
            for other in locked_orders.values():
                if other.order_status == "initiated":
                    other.coupons.remove(coupon)
                    apply_coupon_discount(other)
            order.coupons.clear()
            order.coupons.add(coupon)
            apply_coupon_discount(order)

        msg = "Купонът е активиран."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return _coupon_json(order, msg, request.user)
        messages.success(request, msg)
        return redirect("store:checkout", order.order_id)

    return redirect("store:checkout", order_id)


@transaction.atomic
def coupon_remove(request, order_id):
    try:
        order = store_models.Order.objects.select_for_update().get(order_id=order_id)
    except store_models.Order.DoesNotExist:
        msg = "Поръчката не беше намерена."
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "message": msg})
        messages.error(request, msg)
        return redirect("store:cart")

    if request.method != "POST":
        return redirect("store:checkout", order.order_id)

    denied = _coupon_change_denied(request, order)
    if denied:
        if request.headers.get("x-requested-with") == "XMLHttpRequest":
            return JsonResponse({"success": False, "message": denied})
        messages.error(request, denied)
        return redirect("store:checkout", order.order_id)

    order.coupons.clear()
    apply_coupon_discount(order)
    msg = "Купонът е премахнат."
    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        return _coupon_json(order, msg, request.user)
    messages.success(request, msg)
    return redirect("store:checkout", order.order_id)


@require_GET
def checkout(request, order_id):
    order = _get_owned_order(request, order_id)
    if order.order_status != "initiated":
        return redirect("store:payment_status", order_id)

    _prefetch_checkout_items(order)
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Магазин", "url": reverse("store:shop")},
        {"label": "Количка", "url": reverse("store:cart")},
        {"label": "Поръчка", "url": ""},
    ]

    saved_destinations = []
    contact = {"name": "", "phone": "", "email": ""}
    order_destination = _destination_payload(order.address) if order.address_id else None
    if request.user.is_authenticated:
        contact = {
            "name": request.user.full_name or "",
            "phone": request.user.mobile or "",
            "email": request.user.email or "",
        }
        saved_destinations = [
            _destination_payload(item)
            for item in customer_models.Address.objects.filter(
                user=request.user, saved=True
            ).order_by("-is_main", "-id")
        ]
    context = {
        "order": order,
        "checkout_config": {
            "stripePublicKey": settings.STRIPE_PUBLIC_KEY,
            "urls": {
                **{
                    name: reverse(f"store:{name}", args=[order.order_id])
                    for name in (
                        "set_payment_method", "stripe_payment", "cod_payment", "save_pickup",
                        "save_econt_address", "econt_quote", "save_speedy_address", "speedy_quote",
                        "save_pigeon_address", "pigeon_quote", "request_delivery_review",
                    )
                },
                **{
                    name: reverse(f"store:{name}")
                    for name in (
                        "econt_find_cities", "econt_find_offices", "econt_find_streets",
                        "speedy_find_sites", "speedy_find_offices",
                        "pigeon_find_cities", "pigeon_find_offices", "pigeon_find_streets",
                    )
                },
            },
            "items": [
                {
                    "id": str(item.product_id),
                    "name": item.product.name,
                    "category": item.product.category.title if item.product.category else "",
                    "price": float(item.price),
                    "quantity": item.qty,
                }
                for item in order.order_items.all()
            ],
            "value": float(order.total),
        },
        "breadcrumbs": breadcrumbs,
        "saved_destinations": saved_destinations,
        "order_destination": order_destination,
        "checkout_contact": contact,
        "pickup_city": PICKUP_CITY,
        "pickup_address": PICKUP_ADDRESS,
        **_checkout_shipping_context(request.user, order),
        "mystery_gift_added": order.order_items.filter(note__startswith="prize:spin:").exists(),
        "mystery_gift_shortfall": mystery_gift_shortfall(request.user, order.sub_total),
        "mystery_milestone_added": order.order_items.filter(note__startswith="prize:milestone:").exists(),
        "mystery_milestone_shortfall": mystery_milestone_shortfall(request.user, order.sub_total),
    }

    return render(request, "store/checkout.html", context)


def _order_ready_for_payment(order):
    address = order.address
    return address is not None and bool(address.email) and customer_models.delivery_is_complete(
        address.phone, address.delivery_method, address.office_code, address.city, address.address
    )


def _checkout_reward_key(request, order, payment_method, *, reserve=False):
    """Return the exact quoted key, an empty string for no reward, or None for a stale quote."""
    if order.order_status == "awaiting_card_payment":
        return "" if payment_method == order.payment_method == "card" else None
    token = request.POST.get("quote_token")
    if order.is_pickup:
        if token or order.shipping != 0:
            return None
        offer = None
    else:
        fields = _destination_fields(vars(order.address), order.address.delivery_method)
        quote = _verified_shipping_quote(order, request.user, fields, payment_method, token)
        if quote is None:
            return None
        charge, offer = quote
        if (charge, bool(offer and offer.prize)) != (order.shipping, order.prize_free_shipping):
            return None
    if reserve and not reserve_shipping_reward(order, offer.prize if offer else None):
        return None
    return offer.reward_key if offer and offer.prize else ""


def _finish_checkout(request, order, *, clear_basket):
    creation_label = _send_shipment(order)
    send_meta_purchase_event(order, request)
    store_models.Coupon.mark_order_redeemed(order)
    redeem_prizes(order)
    send_order_notification_email(
        order=order,
        email_heading=f"Поръчка #{order.order_id} е получена",
        email_title="iBands: Поръчката е получена",
        to_email=order.address.email,
    )
    send_order_notification_email(
        order=order,
        email_heading=f"Поръчка #{order.order_id} е получена",
        email_title="iBands: Поръчката е получена",
        to_email=settings.ORDER_NOTIFICATION_EMAIL,
        include_staff_label=True,
        creation_label=creation_label,
    )
    if clear_basket:
        clear_cart_items(request)


@require_POST
def cod_payment(request, order_id):
    with transaction.atomic():
        order = _get_owned_order(request, order_id, store_models.Order.objects.select_for_update())
        if order.order_status != "initiated" or order.payment_status in store_models.FINALIZED_PAYMENT_STATUSES:
            return redirect("store:payment_status", order_id)
        if not _order_ready_for_payment(order):
            return JsonResponse({"message": "Попълнете данните за доставка."}, status=400)
        if _checkout_reward_key(request, order, "cash_on_delivery") is None:
            return _shipping_quote_changed()
        latest_attempt = order.stripe_checkout_attempts.order_by("-pk").first()
        if latest_attempt:
            action = _resolve_stripe_checkout(order, latest_attempt)
            if action is not None:
                return redirect(action["returnUrl"])
        if _checkout_reward_key(request, order, "cash_on_delivery", reserve=True) is None:
            return _shipping_quote_changed()
        try:
            record_packing_codes(order)
        except UnavailableSelection as exc:
            transaction.set_rollback(True)
            return JsonResponse({"message": str(exc)}, status=409)
        order.payment_method = "cash_at_pickup" if order.is_pickup else "cash_on_delivery"
        order.payment_status = order.payment_method
        order.order_status = "received"
        order.save(update_fields=["payment_method", "payment_status", "order_status"])
    _finish_checkout(request, order, clear_basket=True)
    return redirect("store:payment_status", order_id)


@login_required
def spin_page(request):
    today = timezone.localdate()
    # Compute next reset at local midnight (start of next day)
    try:
        from datetime import datetime as _dt, time as _time
        tz = timezone.get_current_timezone()
        tomorrow = today + dt_timedelta(days=1)
        reset_at = timezone.make_aware(_dt.combine(tomorrow, _time.min), tz)
    except Exception:
        reset_at = None
    last_spin = SpinEntry.objects.filter(user=request.user).order_by("-date", "-created_at").first()
    can_spin = True
    next_spin_date = today
    if last_spin and last_spin.date == today:
        can_spin = False
        next_spin_date = today + dt_timedelta(days=1)

    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Колелото на късмета", "url": ""},
    ]

    # Provide current active prizes to drive client wheel rendering
    prizes_qs = SpinPrize.objects.filter(active=True).order_by("sort_order", "id")
    prizes = [
        {
            "label": p.label,
            "type": p.prize_type,
            "discount_percent": int(p.discount_percent or 0),
            "min_order_total": float(p.min_order_total) if p.min_order_total is not None else None,
            "color": p.color or "#ffe082",
            "weight": float(p.weight or 0),
        }
        for p in prizes_qs
    ]

    # Milestone progress (spin page)
    try:
        milestones_qs = SpinMilestone.objects.filter(counts="spins", active=True).order_by("threshold_spins", "id")
        spin_milestones = [
            {
                "threshold_spins": int(m.threshold_spins),
                "label": m.label,
                "prize_type": m.prize_type,
                "discount_percent": int(m.discount_percent or 0),
                "min_order_total": float(m.min_order_total) if m.min_order_total is not None else None,
            }
            for m in milestones_qs
        ]
    except Exception:
        spin_milestones = []
    spin_total_spins = SpinEntry.objects.filter(user=request.user).count()
    _awards_qs = SpinMilestoneAward.objects.filter(user=request.user, milestone__counts="spins").select_related("milestone")
    achieved_thresholds = [int(a.milestone.threshold_spins) for a in _awards_qs]
    achieved_details = [
        {
            "threshold_spins": int(a.milestone.threshold_spins),
            "label": a.label,
            "prize_type": a.prize_type,
            "discount_percent": int(a.discount_percent or 0),
            "min_order_total": float(a.min_order_total) if a.min_order_total is not None else None,
            "coupon_code": a.coupon_code,
        }
        for a in _awards_qs
    ]

    context = {
        "can_spin": can_spin,
        "last_spin": last_spin,
        "next_spin_date": next_spin_date,
        "breadcrumbs": breadcrumbs,
        "reset_at_iso": reset_at.isoformat() if reset_at else None,
        "prizes": prizes,
        "prizes_json": json.dumps(prizes, ensure_ascii=False),
        "spin_url": reverse("store:spin_perform"),
        # server + client milestone data
        "spin_milestones": spin_milestones,
        "spin_milestones_json": json.dumps(spin_milestones, ensure_ascii=False),
        "spin_milestone_progress_json": json.dumps({
            "spins": spin_total_spins,
            "achieved": achieved_thresholds,
        }),
        "spin_achieved_details": achieved_details,
        "spin_achieved_details_json": json.dumps(achieved_details, ensure_ascii=False),
    }
    return render(request, "store/spin.html", context)


@require_POST
def spin_perform(request):
    if not request.user.is_authenticated:
        return JsonResponse({
            "success": False,
            "message": "Моля, влезте или се регистрирайте, за да завъртите.",
            "login_url": reverse("userauths:sign-in") + "?next=" + request.path,
        }, status=401)
    today = timezone.localdate()
    # Enforce one spin per day
    if SpinEntry.objects.filter(user=request.user, date=today).exists():
        return JsonResponse({
            "success": False,
            "message": "Вече завъртя днес. Опитай отново утре!",
        }, status=400)

    # Load active prizes from DB, fallback to defaults if none configured
    prizes_qs = SpinPrize.objects.filter(active=True).order_by("sort_order", "id")
    outcomes = []
    if prizes_qs.exists():
        for p in prizes_qs:
            outcomes.append({
                "label": p.label,
                "type": p.prize_type,
                "discount_percent": int(p.discount_percent or 0),
                "min_order_total": float(p.min_order_total) if p.min_order_total is not None else None,
                "weight": float(p.weight or 0),
                "color": p.color or None,
            })
    else:
        outcomes = [
            {"label": "Опитай пак утре", "type": "none", "discount_percent": 0, "min_order_total": None, "weight": 0.45, "color": "#ffd54f"},
            {"label": "Отстъпка 3%", "type": "discount_percent", "discount_percent": 3, "min_order_total": None, "weight": 0.25, "color": "#fff9c4"},
            {"label": "Отстъпка 5%", "type": "discount_percent", "discount_percent": 5, "min_order_total": None, "weight": 0.15, "color": "#ffe082"},
            {"label": "Безплатна доставка", "type": "free_shipping", "discount_percent": 0, "min_order_total": None, "weight": 0.07, "color": "#fff59d"},
            {"label": "Mystery gift", "type": "mystery_box_min_total", "discount_percent": 0, "min_order_total": 20.00, "weight": 0.08, "color": "#ffecb3"},
        ]

    r = random.random()
    cumulative = 0.0
    selected = outcomes[-1]
    for item in outcomes:
        w = float(item.get("weight", 0))
        cumulative += w
        if r <= cumulative:
            selected = item
            break

    coupon_code = None
    if selected["type"] == "discount_percent" and selected.get("discount_percent"):
        # Generate a unique coupon code
        # Keep it short but not easily guessable
        code = f"SPIN-{request.user.id}-{random.randint(100000, 999999)}"
        min_subtotal = (
            Decimal(str(selected["min_order_total"]))
            if selected.get("min_order_total")
            else None
        )
        coupon = Coupon.issue_personal(
            code=code,
            discount=int(selected["discount_percent"]),
            user=request.user,
            valid_until=Coupon.end_of_local_day(today),
            min_subtotal=min_subtotal,
        )
        coupon_code = coupon.code

    entry = SpinEntry.objects.create(
        user=request.user,
        date=today,
        result_label=selected["label"],
        prize_type=selected["type"],
        coupon_discount_percent=(int(selected["discount_percent"]) if selected.get("discount_percent") else None),
        free_shipping=(selected["type"] == "free_shipping"),
        min_order_total=(Decimal(str(selected["min_order_total"])) if selected.get("min_order_total") else None),
        coupon_code=coupon_code,
    )

    # Compute user's lifetime spin count and check milestones
    total_spins = SpinEntry.objects.filter(user=request.user).count()
    milestone_payload = None
    from store.models import SpinMilestone  # local import to avoid cycles
    try:
        milestones = list(SpinMilestone.objects.filter(counts="spins", active=True, threshold_spins__lte=total_spins).order_by('threshold_spins'))
        for ms in milestones:
            award, created = issue_milestone_award(request.user, ms)
            if not created:
                continue
            ms_coupon_code = award.coupon_code
            milestone_payload = {
                "threshold_spins": ms.threshold_spins,
                "label": ms.label,
                "prize_type": ms.prize_type,
                "discount_percent": int(ms.discount_percent or 0),
                "min_order_total": float(ms.min_order_total) if ms.min_order_total is not None else None,
                "coupon_code": ms_coupon_code,
            }
    except Exception:
        milestone_payload = None

    # Persist reward in session for UI hints at checkout
    try:
        request.session["spin_reward"] = {
            "date": str(today),
            "label": selected["label"],
            "type": selected["type"],
            "discount_percent": (int(selected["discount_percent"]) if selected.get("discount_percent") else 0),
            "min_order_total": selected.get("min_order_total"),
            "coupon_code": coupon_code,
        }
        request.session.modified = True
    except Exception:
        pass

    return JsonResponse({
        "success": True,
        "label": selected["label"],
        "coupon_code": coupon_code,
        "discount_percent": (int(selected["discount_percent"]) if selected.get("discount_percent") else 0),
        "prize_type": selected["type"],
        "min_order_total": selected.get("min_order_total"),
        "outcomes": outcomes,
        "milestone": milestone_payload,
    })

def _stripe_review_url(order):
    return reverse("store:payment_status", args=[order.order_id]) + "?review=1"


def _resolve_stripe_checkout(order, attempt, amount_minor=None):
    api_key = settings.STRIPE_SECRET_KEY
    try:
        session = stripe.checkout.Session.retrieve(attempt.session_id, api_key=api_key)
        if session.get("id") != attempt.session_id or session.get("client_reference_id") != str(order.pk):
            return {"returnUrl": _stripe_review_url(order)}

        if session.get("status") == "open" and session.get("payment_status") == "unpaid":
            if (
                session.get("amount_total") == attempt.amount_minor == amount_minor
                and session.get("currency") == attempt.currency == STRIPE_CURRENCY
            ):
                if order.order_status == "awaiting_card_payment":
                    return {"returnUrl": session["url"]}
                return {"sessionId": attempt.session_id}
            try:
                session = stripe.checkout.Session.expire(attempt.session_id, api_key=api_key)
            except stripe.error.InvalidRequestError:
                # Stripe can complete the payment between retrieval and expiration.
                session = stripe.checkout.Session.retrieve(attempt.session_id, api_key=api_key)

        if session.get("status") == "expired" and session.get("payment_status") == "unpaid":
            expire_checkout_attempt(attempt)
            return None
        if session.get("payment_status") == "paid":
            verify_url = reverse("store:stripe_payment_verify", args=[order.order_id])
            return {"returnUrl": verify_url + "?" + urlencode({"session_id": attempt.session_id})}
    except stripe.error.StripeError:
        logger.warning("Could not resolve Stripe checkout for order %s", order.pk)
    return {"returnUrl": _stripe_review_url(order)}


@require_POST
def stripe_payment(request, order_id):
    return _start_card_payment(request, _get_owned_order(request, order_id))


def _start_card_payment(request, order):
    order_id = order.order_id
    if not _checkout_open(order) and order.order_status != "awaiting_card_payment":
        raise Http404
    if not _order_ready_for_payment(order):
        return JsonResponse({"message": "Поръчката не е готова за плащане."}, status=400)
    reward_key = _checkout_reward_key(request, order, "card")
    if reward_key is None:
        return _shipping_quote_changed()
    amount_minor = int(order.total * 100)
    if amount_minor <= 0:
        return JsonResponse({"message": "Сумата за плащане трябва да е положителна."}, status=400)

    stock_error = None
    try:
        validate_order_stock(order)
    except UnavailableSelection as exc:
        stock_error = str(exc)

    latest_attempt = order.stripe_checkout_attempts.order_by("-pk").first()
    if latest_attempt:
        reusable = not stock_error and latest_attempt.quoted_shipping_reward == reward_key
        action = _resolve_stripe_checkout(order, latest_attempt, amount_minor if reusable else None)
        if action is not None:
            if "sessionId" in action:
                with transaction.atomic():
                    current = _get_owned_order(request, order_id, store_models.Order.objects.select_for_update())
                    if (not _checkout_open(current) or int(current.total * 100) != amount_minor
                            or current.stripe_checkout_attempts.filter(pk__gt=latest_attempt.pk).exists()
                            or store_models.StripeCheckoutAttempt.objects.filter(pk=latest_attempt.pk, expired=True).exists()
                            or _checkout_reward_key(request, current, "card") != reward_key):
                        return _shipping_quote_changed()
                    try:
                        record_packing_codes(current)
                    except UnavailableSelection as exc:
                        return JsonResponse({"message": str(exc)}, status=409)
            return JsonResponse(action)

    if stock_error:
        return JsonResponse({"message": stock_error}, status=409)

    stripe_options = {}
    reference = uuid4()
    if order.order_status == "awaiting_card_payment":
        key = f"delivery-payment-{order.pk}-{latest_attempt.pk if latest_attempt else 0}-{amount_minor}"
        stripe_options["idempotency_key"] = key
        reference = uuid5(NAMESPACE_URL, key)
    try:
        checkout_session = stripe.checkout.Session.create(
            api_key=settings.STRIPE_SECRET_KEY,
            **stripe_options,
            client_reference_id=str(order.pk),
            customer_email=order.address.email,
            payment_method_types=["card"],
            payment_intent_data={"metadata": {ATTEMPT_METADATA_KEY: str(reference)}},
            line_items=[
                {
                    "price_data": {
                        "currency": STRIPE_CURRENCY,
                        "product_data": {"name": order.address.name or f"iBands #{order.order_id}"},
                        "unit_amount": amount_minor,
                    },
                    "quantity": 1,
                }
            ],
            mode="payment",
            success_url=request.build_absolute_uri(
                reverse("store:stripe_payment_verify", args=[order.order_id])
            ) + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=request.build_absolute_uri(
                reverse("store:stripe_payment_verify", args=[order.order_id])
            ) + "?" + urlencode({"canceled": 1, "attempt": str(reference)}),
        )
    except stripe.error.StripeError:
        logger.warning("Could not create Stripe checkout for order %s", order.pk)
        return JsonResponse({"message": "Плащането с карта временно не е достъпно."}, status=502)

    with transaction.atomic():
        order = _get_owned_order(request, order_id, store_models.Order.objects.select_for_update())
        if order.payment_status in store_models.FINALIZED_PAYMENT_STATUSES:
            return JsonResponse({"returnUrl": reverse("store:payment_status", args=[order_id])})
        current_attempt_pk = order.stripe_checkout_attempts.order_by("-pk").values_list("pk", flat=True).first()
        if (
            (not _checkout_open(order) and order.order_status != "awaiting_card_payment")
            or int(order.total * 100) != amount_minor
            or current_attempt_pk != (latest_attempt.pk if latest_attempt else None)
        ):
            return JsonResponse({"message": "Поръчката се промени. Обновете страницата и опитайте отново."}, status=409)
        if not _order_ready_for_payment(order) or _checkout_reward_key(request, order, "card") != reward_key:
            return _shipping_quote_changed()

        try:
            record_packing_codes(order)
        except UnavailableSelection as exc:
            return JsonResponse({"message": str(exc)}, status=409)
        order.stripe_checkout_attempts.create(
            session_id=checkout_session.id,
            quoted_shipping_reward=reward_key,
            reference=reference,
            amount_minor=amount_minor,
            currency=STRIPE_CURRENCY,
        )
        order.payment_method = "card"
        order.payment_status = "processing"
        order.save(update_fields=["payment_method", "payment_status"])
    if order.order_status == "awaiting_card_payment":
        return JsonResponse({"returnUrl": checkout_session.url})
    return JsonResponse({"sessionId": checkout_session.id})


def _stripe_payment_needs_review(order):
    logger.warning("Could not confirm Stripe payment for order %s", order.pk)
    return redirect(_stripe_review_url(order))


@require_GET
def stripe_payment_verify(request, order_id):
    order = _get_owned_order(request, order_id)
    if order.payment_status in store_models.FINALIZED_PAYMENT_STATUSES:
        snapshot=request.session.get("paid_cart_snapshot")
        if order.payment_status=="paid" and snapshot and snapshot[0]==str(order.order_id):
            conditions=Q(pk__in=[])
            for pk,qty in snapshot[1]:
                conditions |= Q(pk=pk,qty=qty)
            session_cart(request).filter(conditions).delete()
            request.session.pop("paid_cart_snapshot",None)
        return redirect("store:payment_status", order_id)
    if request.GET.get("canceled") == "1":
        if order.order_status == "awaiting_card_payment" and order.prize_free_shipping and request.GET.get("attempt"):
            attempt = order.stripe_checkout_attempts.order_by("-pk").first()
            if attempt and str(attempt.reference) == request.GET["attempt"]:
                action = _resolve_stripe_checkout(order, attempt)
                if action:
                    return redirect(action["returnUrl"])
        if order.payment_status == "failed":
            return redirect("store:payment_status", order_id)
        return redirect("store:checkout", order_id)

    attempt = order.stripe_checkout_attempts.filter(session_id=request.GET.get("session_id")).first()
    if attempt is None:
        return _stripe_payment_needs_review(order)

    try:
        session = stripe.checkout.Session.retrieve(attempt.session_id, api_key=settings.STRIPE_SECRET_KEY)
    except stripe.error.StripeError:
        return _stripe_payment_needs_review(order)

    try:
        posted, clear_basket = confirm_paid_session(order,attempt,session)
    except ValidationError:
        return _stripe_payment_needs_review(order)
    if posted:
        order.refresh_from_db()
        _finish_checkout(request, order, clear_basket=clear_basket)
    return redirect("store:payment_status", order_id)


def confirm_paid_session(order,attempt,session):
    """The browser return and signed webhook claim the same confirmation under the order lock."""
    payment_intent_id = session.get("payment_intent")
    if (
        session.get("id") != attempt.session_id
        or session.get("client_reference_id") != str(order.pk)
        or session.get("mode") != "payment"
        or session.get("payment_status") != "paid"
        or session.get("amount_total") != attempt.amount_minor
        or session.get("currency") != attempt.currency
        or not isinstance(payment_intent_id, str)
        or not payment_intent_id
    ):
        raise ValidationError("The paid session does not match the current checkout.")

    try:
        with transaction.atomic():
            order = store_models.Order.objects.select_for_update().get(pk=order.pk)
            if order.payment_status == "paid" and order.payment_id == payment_intent_id:
                return False, False
            if (
                order.pk != attempt.order_id
                or (not _checkout_open(order) and order.order_status != "awaiting_card_payment")
                or int(order.total * 100) != attempt.amount_minor
                or not _order_ready_for_payment(order)
                or store_models.Order.objects.filter(payment_id=payment_intent_id).exclude(pk=order.pk).exists()
            ):
                raise ValidationError("The paid session does not match the current checkout.")

            linked_attempt = order.stripe_checkout_attempts.filter(pk=attempt.pk).filter(
                Q(payment_intent_id__isnull=True) | Q(payment_intent_id=payment_intent_id)
            )
            if not linked_attempt.update(payment_intent_id=payment_intent_id):
                raise ValidationError("The paid session does not match the current checkout.")
            if order.order_items.filter(listing_no="", packed_item_no="").filter(
                Q(product__inventory_item__isnull=False) | Q(product__items__inventory_item__isnull=False)
                | Q(product__bundle_components__isnull=False)
                | Q(product__items__bundle_components__isnull=False)
            ).exists():
                try:
                    record_packing_codes(order)
                except UnavailableSelection:
                    transaction.set_rollback(True)
                    raise ValidationError("The paid session does not match the current checkout.")
            clear_basket = order.order_status != "awaiting_card_payment"
            if clear_basket:
                claim_paid_shipping_reward(order, attempt)
                order.prize_free_shipping = bool(attempt.quoted_shipping_reward)
            order.payment_id = payment_intent_id
            order.payment_status = "paid"
            order.payment_method = "card"
            order.order_status = "received"
            order.save(update_fields=["payment_id", "payment_status", "payment_method", "order_status", "prize_free_shipping"])
    except (IntegrityError, UnavailableSelection) as exc:
        raise ValidationError("The paid session requires review.") from exc

    return True, clear_basket


@require_GET
def delivery_payment_link(request, order_id, token):
    order = get_object_or_404(store_models.Order, order_id=order_id)
    try:
        if signing.loads(token, salt="store.delivery-payment", max_age=30 * 86400) != order.pk:
            raise signing.BadSignature()
    except signing.BadSignature:
        raise Http404 from None
    if order.customer_id and not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if order.customer_id and request.user.pk != order.customer_id:
        raise Http404
    if not order.customer_id:
        _remember_checkout(request, order)
    if order.order_status == "awaiting_card_payment":
        response = _start_card_payment(request, order)
        result = json.loads(response.content)
        if response.status_code == 200:
            return redirect(result["returnUrl"])
        messages.error(request, result["message"])
    return redirect("store:payment_status", order_id)


@require_GET
def payment_status(request, order_id):
    order = _get_owned_order(request, order_id)
    status = order.payment_status
    if status in ("cash_on_delivery", "cash_at_pickup"):
        status = "paid"
    elif status == "failed" and (request.GET.get("review") == "1" or order.order_status != "initiated"):
        status = "processing"

    context = {"order": order, "payment_status": status}
    if order.order_status in store_models.DELIVERY_REVIEW_STATES:
        context["payment_status"] = "shipping_review"
        if order.order_status == "awaiting_card_payment":
            context["payment_url"] = delivery_payment_url(order)
    elif status == "paid":
        context["items"] = order.order_items.select_related("product__category").prefetch_related("product__colors")
        context["unlocked"] = order.earned_milestone_awards.select_related("milestone")
        context["ladder"] = order_ladder(order.customer)
    return render(request, "store/payment_status.html", context)


@require_POST
@transaction.atomic
def set_payment_method(request, order_id):
    """
    Persist the customer's selected payment method (e.g., 'card' or 'cash_on_delivery')
    without changing payment_status. This lets us restore their choice if they return.

    Distinguishing completed vs not:
    - payment_status remains 'processing' until Stripe success or COD is confirmed.
    - This view only updates order.payment_method.
    """
    order = _get_owned_order(request, order_id, store_models.Order.objects.select_for_update())

    # Accept JSON or form-encoded
    payment_method = None
    if request.content_type and "application/json" in request.content_type:
        try:
            payload = json.loads(request.body or b"{}")
            payment_method = (payload.get("payment_method") or "").strip()
        except Exception:
            payment_method = None
    if not payment_method:
        payment_method = (request.POST.get("payment_method") or "").strip()

    allowed = {"card", "cash_on_delivery"}
    if payment_method not in allowed:
        return JsonResponse({"success": False, "message": "Невалиден метод на плащане."}, status=400)

    if order.order_status != "initiated" or order.payment_status in store_models.FINALIZED_PAYMENT_STATUSES:
        return JsonResponse({"success": False, "message": "Поръчката вече е завършена."}, status=409)

    order.payment_method = payment_method
    order.save(update_fields=["payment_method"])
    return JsonResponse({"success": True, "payment_method": order.payment_method})


def order_tracker_page(request):
    if request.method == "POST":
        if not request.user.is_authenticated:
            messages.error(request, "Моля, влезте в профила си, за да проследите поръчка.")
            return redirect("store:order_tracker_page")

        key = request.POST.get("item_id", "").strip()
        order = store_models.Order.objects.filter(order_id=key).first()
        if not order:
            order = store_models.Order.objects.filter(tracking_id=key).first()

        if not order:
            messages.error(request, "Поръчката не беше намерена.")
            return redirect("store:order_tracker_page")

        owned = get_order_for_customer(request.user, order.order_id)
        if not owned:
            messages.error(
                request,
                "Тази поръчка не е свързана с профила, в който сте влезли. "
                "Влезте с имейла, използван при поръчката, или поръчайте докато сте в профила си.",
            )
            return redirect("store:order_tracker_page")

        return redirect("customer:order_detail", owned.order_id)

    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Проследяване на поръчка", "url": ""},
    ]
    return render(
        request, "store/order_tracker_page.html", {"breadcrumbs": breadcrumbs}
    )


def about(request):
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "За Нас", "url": ""},
    ]
    return render(request, "pages/about.html", {"breadcrumbs": breadcrumbs})


def contact(request):
    form = userauths_forms.ContactForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        userauths_models.ContactMessage.objects.create(
            full_name=form.cleaned_data["full_name"],
            email=form.cleaned_data["email"],
            subject=form.cleaned_data["subject"],
            message=form.cleaned_data["message"],
        )
        send_contact_notification_email(
            form.cleaned_data["full_name"],
            form.cleaned_data["email"],
            form.cleaned_data["subject"],
            form.cleaned_data["message"],
        )
        messages.success(request, "Съобщението е изпратено успешно")
        return redirect("store:contact")

    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Контакти", "url": ""},
    ]
    return render(
        request, "pages/contact.html", {"breadcrumbs": breadcrumbs, "form": form}
    )


def faqs(request):
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Често задавани въпроси", "url": ""},
    ]
    return render(request, "pages/faqs.html", {"breadcrumbs": breadcrumbs})


def privacy_policy(request):
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Политика за поверителност", "url": ""},
    ]
    return render(request, "pages/privacy_policy.html", {"breadcrumbs": breadcrumbs})


def terms_conditions(request):
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Общи условия", "url": ""},
    ]
    return render(request, "pages/terms_conditions.html", {"breadcrumbs": breadcrumbs})


def returns_and_exchanges(request):
    breadcrumbs = [
        {"label": "Начална Страница", "url": reverse("store:index")},
        {"label": "Доставка и връшане", "url": ""},
    ]
    return render(
        request, "pages/returns_and_exchanges.html", {"breadcrumbs": breadcrumbs}
    )


@require_POST
def subscribe_newsletter(request):
    email = request.POST.get("email")
    try:
        validate_email(email)
        # Prevent duplicates
        obj, created = userauths_models.NewsletterSubscription.objects.get_or_create(email=email)
        if created:
            return JsonResponse({"success": True, "message": "Успешно се абонирахте!"})
        else:
            return JsonResponse({"success": False, "message": "Този имейл вече е абониран."})
    except ValidationError:
        return JsonResponse({"success": False, "message": "Невалиден имейл адрес."})


def custom_server_error(request):
    import sys

    exc = sys.exc_info()[1]
    if exc is not None:
        record_server_error(request, exc)
    return render(request, "500.html", status=500)

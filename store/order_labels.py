import base64
import re
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.urls import reverse

from store.pickup_label import pickup_label_pdf
from store.utils import pigeon_headers


class LabelUnavailable(Exception):
    pass


def staff_label_url(order):
    if order.has_pickup_label:
        return reverse("admin:store_order_pickup_label", args=[order.pk])
    if order.has_courier_label:
        return reverse("admin:store_order_courier_label", args=[order.pk])
    return None


def _is_pdf(data):
    return data.startswith(b"%PDF-") and b"%%EOF" in data[-1024:]


def _download(method, url, **kwargs):
    with requests.request(method, url, stream=True, allow_redirects=False, timeout=10, **kwargs) as response:
        if response.status_code != 200:
            raise LabelUnavailable
        data = bytearray()
        for chunk in response.iter_content(64 * 1024):
            data.extend(chunk)
            if len(data) > 8 * 1024 * 1024:
                raise LabelUnavailable
    if not _is_pdf(data):
        raise LabelUnavailable
    return bytes(data)


def _courier_pdf(order, creation_label):
    number = str(order.tracking_id).strip()
    if order.shipping_service == "speedy":
        # Checkout creates one parcel. Its ID is the Speedy shipment number.
        return _download("POST", settings.SPEEDY_API_BASE.rstrip("/") + "/v1/print", json={
            "userName": settings.SPEEDY_USERNAME, "password": settings.SPEEDY_PASSWORD,
            "format": "pdf", "paperSize": "A6", "parcels": [{"parcel": {"id": number}}],
        })
    if order.shipping_service == "pigeon":
        if isinstance(creation_label, str) and len(creation_label) <= 12 * 1024 * 1024:
            try:
                data = base64.b64decode(creation_label, validate=True)
            except ValueError:
                data = b""
            if _is_pdf(data):
                return data
        if not re.fullmatch(r"[A-Za-z0-9_-]+", number):
            raise LabelUnavailable
        return _download("GET", f"{settings.PIGEON_API_BASE.rstrip('/')}/shipments/{number}/label",
                         params={"format": "pdf150"}, headers=pigeon_headers("application/pdf"))

    url = creation_label
    if not url:
        endpoint = settings.ECONT_UPDATE_ORDER_ENDPOINT.rsplit("/", 1)[0] + "/OrdersService.getTrace.json"
        response = requests.post(endpoint, json={"orderNumber": str(order.order_id), "shipmentNumber": number},
                                 headers={"Authorization": settings.ECONT_PRIVATE_KEY, "X-ID-Shop": str(settings.ECONT_SHOP_ID)},
                                 allow_redirects=False, timeout=10)
        if response.status_code != 200:
            raise LabelUnavailable
        status = response.json()
        if not isinstance(status, dict) or str(status.get("shipmentNumber")) != number:
            raise LabelUnavailable
        url = status.get("pdfURL")
    parts = urlsplit(url) if isinstance(url, str) else None
    if not parts or parts.scheme not in ("http", "https") or not re.fullmatch(r"(?:[a-z0-9-]+\.)*econt\.com", parts.netloc, re.I):
        raise LabelUnavailable
    return _download("GET", parts._replace(scheme="https").geturl())


def staff_label(order, creation_label=None):
    if order.has_pickup_label:
        return f"ibands-pickup-{order.order_id}.pdf", pickup_label_pdf(order)
    if not order.has_courier_label:
        raise LabelUnavailable
    try:
        pdf = _courier_pdf(order, creation_label)
    except (requests.RequestException, ValueError):
        raise LabelUnavailable from None
    return f"ibands-{order.shipping_service}-{order.order_id}.pdf", pdf

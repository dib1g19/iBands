import logging
from email.mime.image import MIMEImage
from pathlib import Path
from urllib.parse import quote

from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.urls import reverse
from django.utils import translation
from django.template.loader import render_to_string
from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

from store.order_labels import LabelUnavailable, staff_label, staff_label_url

logger = logging.getLogger(__name__)

def _validated_email(email_value):
    """Return a cleaned, valid email or None if invalid."""
    if not email_value:
        return None
    try:
        candidate = str(email_value).strip()
    except Exception:
        return None
    if not candidate or "@" not in candidate:
        return None
    # Syntactic validation
    try:
        validate_email(candidate)
    except ValidationError:
        return None
    # Extra safety: ensure each domain label length is 1..63 to avoid idna errors
    try:
        domain = candidate.split("@", 1)[1]
        labels = domain.split(".")
        if any(len(label) == 0 or len(label) > 63 for label in labels):
            return None
    except Exception:
        return None
    return candidate


def send_order_notification_email(order, email_heading, email_title, to_email, *, payment_url=None,
                                  include_staff_label=False, creation_label=None):
    site_url = settings.SITE_URL.rstrip("/")
    action_url = site_url + reverse("customer:order_detail", args=[order.order_id])
    action_label = "Виж поръчката" if order.customer_id else "Виж поръчката в профила"
    tracking_prefix = {
        "econt": "https://www.econt.com/services/track-shipment/",
        "speedy": "https://www.speedy.bg/bg/track-shipment?shipmentNumber=",
        "pigeon": "https://track.pigeonexpress.com/?tracking_number=",
    }.get(order.shipping_service)
    if payment_url:
        action_url, action_label = payment_url, "Плати с карта"
    elif order.tracking_id and tracking_prefix:
        action_url = tracking_prefix + quote(str(order.tracking_id), safe="")
        action_label = "Проследи поръчката"
    label_url = staff_label_url(order) if include_staff_label else None
    if label_url:
        action_url, action_label = site_url + label_url, "Печат на етикет"
    context = {
        "order": order,
        "order_items": order.order_items.select_related("product__category").prefetch_related("product__colors"),
        "show_packing_codes": include_staff_label,
        "email_heading": email_heading,
        "email_title": email_title,
        "payment_url": payment_url,
        "site_url": site_url,
        "action_url": action_url,
        "action_label": action_label,
    }
    subject = f"{email_heading}"
    with translation.override("bg"):
        text_body = render_to_string("email/order.txt", context)
        html_body = render_to_string("email/order.html", context)

    cleaned_recipient = _validated_email(to_email)
    if not cleaned_recipient:
        return False
    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[cleaned_recipient],
    )
    msg.attach_alternative(html_body, "text/html")
    # Mail clients can display these storefront icons without loading a webfont or fetching images.
    msg.mixed_subtype = "related"
    for icon in Path(__file__).with_name("email_icons").glob("*.png"):
        image = MIMEImage(icon.read_bytes(), _subtype="png")
        image["Content-ID"] = f"<{icon.stem}@ibands.online>"
        image["Content-Disposition"] = "inline"
        msg.attach(image)
    if label_url:
        try:
            filename, label = staff_label(order, creation_label)
        except LabelUnavailable:
            logger.warning("Staff label unavailable for %s order %s", order.shipping_service, order.pk)
        except Exception:
            logger.exception("Could not prepare the staff label for order %s", order.pk)
        else:
            msg.mixed_subtype = "mixed"
            msg.attach(filename, label, "application/pdf")
    try:
        return msg.send() == 1
    except Exception:
        return False


def delivery_payment_url(order):
    token = signing.dumps(order.pk, salt="store.delivery-payment")
    return reverse("store:delivery_payment_link", args=[order.order_id, token])


def send_card_payment_link(request, order):
    url = request.build_absolute_uri(delivery_payment_url(order))
    heading = f"Плащане с карта за поръчка #{order.order_id}"
    return send_order_notification_email(order, heading, heading, order.address.email, payment_url=url)


def send_contact_notification_email(full_name, email, subject, message):
    recipient = _validated_email(settings.ORDER_NOTIFICATION_EMAIL)
    if not recipient:
        return
    heading = " ".join((subject or full_name or "без основание").split())
    body = "\n".join([
        f"Име: {full_name or ''}",
        f"Имейл: {email or ''}",
        f"Основание: {subject or ''}",
        "",
        message or "",
    ])
    reply_to = _validated_email(email)
    msg = EmailMultiAlternatives(
        subject=f"Съобщение от контакти: {heading}"[:200],
        body=body,
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[recipient],
        reply_to=[reply_to] if reply_to else None,
    )
    try:
        msg.send()
    except Exception:
        pass


def send_welcome_email(user=None, to_email=None, full_name=None):
    """
    Send a welcome email to a newly registered user.
    You can pass a user instance or just to_email/full_name.
    """
    try:
        if user is not None:
            if not to_email:
                to_email = getattr(user, "email", None)
            if not full_name:
                full_name = getattr(user, "full_name", None) or getattr(user, "username", None) or ""
        if not to_email:
            return

        context = {
            "full_name": full_name or "",
            "site_url": settings.SITE_URL,
        }
        subject = "Добре дошли в iBands"
        text_body = render_to_string("email/welcome.txt", context)
        html_body = render_to_string("email/welcome.html", context)

        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[to_email],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send()
    except Exception:
        # Fail silently for welcome emails so registration flow is not interrupted
        pass

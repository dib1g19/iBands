from django.core import signing
from django.core.mail import EmailMultiAlternatives
from django.urls import reverse
from django.utils import translation
from django.template.loader import render_to_string
from django.conf import settings
from django.core.validators import validate_email
from django.core.exceptions import ValidationError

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


def send_order_notification_email(order, email_heading, email_title, to_email, unlocked=None, *, payment_url=None):
    context = {
        "order": order,
        "order_items": order.order_items.select_related("product__category").prefetch_related("product__colors"),
        "email_heading": email_heading,
        "email_title": email_title,
        "unlocked": unlocked or [],
        "payment_url": payment_url,
    }
    subject = f"{email_heading}"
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
    with translation.override("bg"):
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

from django.db import transaction
from django.db.models.signals import pre_save, post_save, post_delete
from django.dispatch import receiver
from .models import Order, Category, CategoryLink
from .emails import send_order_notification_email
from .context_processors import invalidate_category_tree_cache
from .prizes import finish_shipping_reservation, sync_order_milestones

@receiver(pre_save, sender=Order)
def order_status_signal(sender, instance, **kwargs):
    instance._previous_status = None
    if not instance.pk:
        return
    try:
        rows = Order.objects
        fields = kwargs.get("update_fields")
        status_saved = fields is None or "order_status" in fields
        if status_saved:
            rows = rows.select_for_update()
        previous = rows.get(pk=instance.pk)
    except Order.DoesNotExist:
        return
    instance._previous_status = previous.order_status
    if status_saved and previous.order_status == "canceled" and instance.order_status != "canceled":
        from .inventory import record_packing_codes
        record_packing_codes(instance, reserve=False)
    if getattr(instance, "_skip_order_email", False):
        return
    if previous.order_status != "shipped" and instance.order_status == "shipped":
        send_order_notification_email(
            instance,
            f"Поръчка #{instance.order_id} e изпратена",
            "iBands: Пратката е изпратена",
            to_email=instance.address.email,
        )
    if previous.order_status != "ready" and instance.order_status == "ready":
        send_order_notification_email(
            instance,
            f"Поръчка #{instance.order_id} е готова за взимане",
            "iBands: Пратката е готова за взимане",
            to_email=instance.address.email,
        )


@receiver(post_save, sender=Order)
def order_rewards_on_status_change(sender, instance, update_fields=None, **kwargs):
    if update_fields is not None and "order_status" not in update_fields:
        return
    previous = getattr(instance, "_previous_status", None)
    from store.outgoing import live, sync_order
    if live() and previous != instance.order_status:
        sync_order(instance, previous)
    if instance.order_status == "canceled" and previous != "canceled":
        from .inventory import release_order_stock
        release_order_stock(instance)
    if not instance.customer_id or previous == instance.order_status:
        return
    if instance.order_status in ("completed", "canceled") or previous == "completed":
        with transaction.atomic():
            if instance.order_status in ("completed", "canceled"):
                finish_shipping_reservation(instance, redeemed=instance.order_status == "completed" and instance.prize_free_shipping)
            sync_order_milestones(instance.customer, instance if instance.order_status == "completed" else None)


@receiver([post_save, post_delete], sender=Category)
def clear_category_cache(sender, **kwargs):
    transaction.on_commit(invalidate_category_tree_cache)


@receiver([post_save, post_delete], sender=CategoryLink)
def clear_category_link_cache(sender, **kwargs):
    transaction.on_commit(invalidate_category_tree_cache)

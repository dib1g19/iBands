import base64
from io import BytesIO
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from reportlab.pdfgen.canvas import Canvas

from customer.models import Address
from store.models import Order
from store.views import _finish_checkout


@override_settings(ORDER_NOTIFICATION_EMAIL="staff@example.com", PIGEON_PICKUP_OFFICE_ID="10",
                   ECONT_UPDATE_ORDER_ENDPOINT="https://delivery.econt.com/services/OrdersService.updateOrder.json")
class CourierLabelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = get_user_model().objects.create_user(email="staff@example.com", username="packer", is_staff=True)
        cls.staff.user_permissions.add(Permission.objects.get(content_type__app_label="store", codename="view_order"))
        cls.order = Order.objects.create(
            address=Address.objects.create(name="Recipient", phone="0888123456", email="buyer@example.com",
                                           delivery_method="pigeon_office", office_code="42"),
            order_status="received", payment_status="paid", payment_method="card",
        )
        output = BytesIO()
        pdf = Canvas(output)
        pdf.drawString(10, 10, "Test carrier waybill")
        pdf.save()
        cls.pdf = output.getvalue()

    def setUp(self):
        self.url = reverse("admin:store_order_courier_label", args=[self.order.pk])
        self.client.force_login(self.staff)
        self.enterContext(patch("store.views.send_meta_purchase_event"))
        self.download = self.enterContext(patch("store.order_labels.requests.request"))
        response = requests.Response()
        response.status_code = 200
        response._content = self.pdf
        response._content_consumed = True
        self.download.return_value = response

    def assert_staff_copy(self, attached=True):
        customer, staff = mail.outbox
        self.assertEqual(customer.to, ["buyer@example.com"])
        self.assertEqual(staff.to, ["staff@example.com"])
        self.assertNotIn(self.url, customer.body)
        self.assertIn(self.url, staff.body)
        for msg, expected in ((customer, []), (staff, [self.pdf] if attached else [])):
            actual = [part.get_payload(decode=True) for part in msg.message().walk()
                      if part.get_content_type() == "application/pdf"]
            self.assertEqual(actual, expected)

    @patch("store.views.pigeon_request")
    def test_pigeon_attaches_creation_pdf_and_reprints_by_reference(self, create):
        create.return_value = {"success": True, "data": {"reference_number": "PG123",
                               "label_pdf": base64.b64encode(self.pdf).decode()}}
        _finish_checkout(None, self.order, clear_basket=False)
        self.assertEqual(create.call_args.args[2]["label_format"], "pdf150")
        self.assert_staff_copy()
        self.download.assert_not_called()
        self.assertContains(self.client.get(reverse("admin:store_order_changelist")), self.url)
        response = self.client.get(self.url)
        self.assertEqual(response.content, self.pdf)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("inline", response["Content-Disposition"])
        self.assertIn("no-store", response["Cache-Control"])
        method, url = self.download.call_args.args
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/shipments/PG123/label"))
        self.assertEqual(self.download.call_args.kwargs["params"], {"format": "pdf150"})
        create.assert_called_once()

    @patch("store.views.speedy_v1_create_shipment")
    def test_speedy_prints_existing_parcel_at_checkout_and_on_reprint(self, create):
        self.order.address.delivery_method = "speedy_office"
        self.order.address.save()
        create.return_value = {"id": "0123456789", "parcels": [{"id": "0123456789"}]}
        _finish_checkout(None, self.order, clear_basket=False)
        self.assert_staff_copy()
        self.assertEqual(self.client.get(self.url).content, self.pdf)
        self.assertEqual(self.download.call_count, 2)
        for call in self.download.call_args_list:
            self.assertTrue(call.args[1].endswith("/v1/print"))
            self.assertEqual(call.kwargs["json"]["parcels"], [{"parcel": {"id": "0123456789"}}])
            self.assertEqual(call.kwargs["json"]["paperSize"], "A6")
        create.assert_called_once()

    @patch("store.views.requests.post")
    def test_econt_uses_creation_url_then_looks_up_existing_waybill(self, post):
        self.order.address.delivery_method = "econt_office"
        self.order.address.save()
        status = {"shipmentNumber": "123456", "pdfURL": "http://ee.econt.com/documents/example.pdf?token=test"}
        secure_url = "https://ee.econt.com/documents/example.pdf?token=test"
        post.return_value.status_code = 200
        post.return_value.json.return_value = status
        _finish_checkout(None, self.order, clear_basket=False)
        self.assert_staff_copy()
        self.assertEqual(self.download.call_args.args, ("GET", secure_url))
        self.assertEqual(post.call_count, 2)
        self.assertEqual(self.client.get(self.url).content, self.pdf)
        self.assertEqual(post.call_count, 3)
        self.assertTrue(post.call_args.args[0].endswith("/OrdersService.getTrace.json"))
        self.assertEqual(post.call_args.kwargs["json"]["shipmentNumber"], "123456")
        self.assertEqual(self.download.call_args.args, ("GET", secure_url))
        self.assertNotIn("headers", self.download.call_args.kwargs)
        for changed in ({"shipmentNumber": "wrong"}, {"pdfURL": "http://example.com/file"}, {"pdfURL": "ftp://ee.econt.com/file"}):
            post.return_value.json.return_value = {**status, **changed}
            self.assertEqual(self.client.get(self.url).status_code, 503)
        self.assertEqual(self.download.call_count, 2)

    @patch("store.views.pigeon_request")
    def test_failed_download_keeps_receipts_and_staff_can_retry(self, create):
        create.return_value = {"success": True, "data": {"reference_number": "PG123", "label_pdf": "unavailable"}}
        self.download.side_effect = requests.Timeout()
        _finish_checkout(None, self.order, clear_basket=False)
        self.assert_staff_copy(attached=False)
        self.download.side_effect = None
        self.download.return_value._content = b"<html>Temporarily unavailable</html>"
        self.assertEqual(self.client.get(self.url).status_code, 503)
        self.download.return_value._content = self.pdf
        self.assertEqual(self.client.get(self.url).content, self.pdf)
        create.assert_called_once()

    def test_reprint_requires_permission_and_an_active_shipment(self):
        self.assertEqual(self.client.get(self.url).status_code, 404)
        Order.objects.filter(pk=self.order.pk).update(shipping_service="pigeon", tracking_id="PG123", order_status="canceled")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        Order.objects.filter(pk=self.order.pk).update(order_status="received")
        self.staff.user_permissions.clear()
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.download.assert_not_called()

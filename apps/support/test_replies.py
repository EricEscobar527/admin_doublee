from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.applications.models import Application

from .models import SupportReply, SupportTicket

URL = "/api/support/tickets"
INSTALL = "6f1c2a3b-4d5e-4f60-8a71-92b3c4d5e6f7"


@override_settings(SUPPORT_RATE_LIMIT_IP_PER_HOUR=100, SUPPORT_RATE_LIMIT_EMAIL_PER_HOUR=100)
class TicketsByInstallAPITests(TestCase):
    def setUp(self):
        self.app = Application.objects.create(name="ViajeOK", code="viajeok", api_token="tok")
        self.auth = {"HTTP_AUTHORIZATION": "Bearer tok"}

    def ticket(self, **extra):
        data = {"application": self.app, "issue": "alert_not_shown", "email": "a@example.com", "install_id": INSTALL}
        data.update(extra)
        return SupportTicket.objects.create(**data)

    def test_post_saves_install_id_and_keeps_it_optional(self):
        base = {"issue": "other", "email": "a@example.com", "message": "Hola"}
        self.assertEqual(self.client.post(URL, {**base, "install_id": INSTALL}, **self.auth).status_code, 201)
        self.assertEqual(self.client.post(URL, base, **self.auth).status_code, 201)  # versiones anteriores
        self.assertEqual(list(SupportTicket.objects.order_by("pk").values_list("install_id", flat=True)), [INSTALL, ""])

    def test_requires_install_id_and_token(self):
        self.assertEqual(self.client.get(URL, **self.auth).status_code, 400)
        self.assertEqual(self.client.get(URL, {"install_id": " "}, **self.auth).status_code, 400)
        self.assertEqual(self.client.get(URL, {"install_id": INSTALL}).status_code, 401)

    def test_empty_list(self):
        response = self.client.get(URL, {"install_id": INSTALL}, **self.auth)
        self.assertEqual((response.status_code, response.json()), (200, {"tickets": []}))

    def test_returns_only_that_install_and_app_newest_first(self):
        old = self.ticket(message="viejo", status=SupportTicket.Status.RESOLVED)
        new = self.ticket(message="nuevo", status=SupportTicket.Status.IN_REVIEW)
        SupportTicket.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        self.ticket(install_id="otra-instalacion")  # otro teléfono
        self.ticket(install_id="")  # versión anterior sin install_id
        other_app = Application.objects.create(name="Otra", code="otra", api_token="tok2")
        self.ticket(application=other_app)  # mismo install_id, otra app

        body = self.client.get(URL, {"install_id": INSTALL}, **self.auth).json()
        self.assertEqual([t["folio"] for t in body["tickets"]], [new.folio, old.folio])
        self.assertEqual([t["status"] for t in body["tickets"]], ["en_proceso", "resuelto"])
        self.assertEqual(body["tickets"][0]["message"], "nuevo")

    def test_shape_and_replies_without_private_data(self):
        user = get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        ticket = self.ticket(message="Texto completo", admin_notes="nota interna secreta", email="cliente@example.com")
        first = SupportReply.objects.create(ticket=ticket, body="Primera", author=user)
        SupportReply.objects.create(ticket=ticket, body="Segunda", author=user)
        SupportReply.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(hours=1))

        response = self.client.get(URL + "/", {"install_id": INSTALL}, **self.auth)
        item = response.json()["tickets"][0]
        self.assertEqual(set(item), {"folio", "status", "issue", "created_at", "message", "replies"})
        self.assertEqual((item["issue"], item["status"]), ("alert_not_shown", "nuevo"))
        self.assertRegex(item["created_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual([r["body"] for r in item["replies"]], ["Primera", "Segunda"])
        self.assertEqual(set(item["replies"][0]), {"body", "created_at"})
        raw = response.content.decode()
        for private in ("nota interna secreta", "cliente@example.com", "admin@example.com", "admin"):
            self.assertNotIn(private, raw)
        self.assertIn("no-store", response["Cache-Control"])


class ReplyPanelTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        self.client.post(reverse("accounts:login"), {"username": "admin", "password": "S3gura!pass"})
        app = Application.objects.create(name="ViajeOK", code="viajeok")
        self.ticket = SupportTicket.objects.create(application=app, issue="other", email="a@example.com", install_id=INSTALL)

    def test_reply_is_saved_and_moves_new_ticket_to_review(self):
        response = self.client.post(reverse("support:reply", args=[self.ticket.pk]), {"body": "  Activa la batería sin restricciones  "})
        self.assertRedirects(response, reverse("support:detail", args=[self.ticket.pk]))
        reply = SupportReply.objects.get()
        self.assertEqual((reply.body, reply.author.username), ("Activa la batería sin restricciones", "admin"))
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, SupportTicket.Status.IN_REVIEW)
        self.assertContains(self.client.get(reverse("support:detail", args=[self.ticket.pk])), "Activa la batería")

    def test_empty_reply_is_rejected_and_resolved_status_kept(self):
        SupportTicket.objects.filter(pk=self.ticket.pk).update(status=SupportTicket.Status.RESOLVED)
        self.client.post(reverse("support:reply", args=[self.ticket.pk]), {"body": "   "})
        self.assertFalse(SupportReply.objects.exists())
        self.client.post(reverse("support:reply", args=[self.ticket.pk]), {"body": "Ok"})
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, SupportTicket.Status.RESOLVED)

    def test_delete_reply_and_auth(self):
        reply = SupportReply.objects.create(ticket=self.ticket, body="Con error")
        self.assertEqual(self.client.get(reverse("support:reply_delete", args=[reply.pk])).status_code, 405)
        self.client.post(reverse("support:reply_delete", args=[reply.pk]))
        self.assertFalse(SupportReply.objects.exists())
        self.client.post(reverse("accounts:logout"))
        self.assertEqual(self.client.post(reverse("support:reply", args=[self.ticket.pk]), {"body": "x"}).status_code, 302)
        self.assertFalse(SupportReply.objects.exists())

    def test_warns_when_ticket_has_no_install_id(self):
        SupportTicket.objects.filter(pk=self.ticket.pk).update(install_id="")
        self.assertContains(self.client.get(reverse("support:detail", args=[self.ticket.pk])), "anterior a la 1.0.18")

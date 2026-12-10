from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.applications.models import Application

from . import google_play
from .models import Subscription

URL = "/api/subscriptions/verify"
PACKAGE = "cloud.doublee.viajeok"
PRODUCT = "viajeok_mensual"


def google_response(
    state="SUBSCRIPTION_STATE_ACTIVE", days=30, trial=False, acknowledged=True, product=PRODUCT, plan="mensual"
):
    expiry = (timezone.now() + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.123Z")
    offer = {"basePlanId": plan, "offerId": "prueba-1-mes"} if trial else {"basePlanId": plan}
    item = {
        "productId": product,
        "expiryTime": expiry,
        "offerDetails": offer,
        "autoRenewingPlan": {"autoRenewEnabled": state == "SUBSCRIPTION_STATE_ACTIVE"},
        "offerPhase": {"freeTrial": {}} if trial else {"basePrice": {}},
        "latestSuccessfulOrderId": "GPA.1234-5678",
    }
    return {
        "subscriptionState": state,
        "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED" if acknowledged else "ACKNOWLEDGEMENT_STATE_PENDING",
        "lineItems": [item],
    }


class VerifyTests(TestCase):
    def setUp(self):
        self.app = Application.objects.create(
            name="ViajeOK", code="viajeok", api_token="tok", package_name=PACKAGE, subscription_product_id=PRODUCT
        )

    def post(self, token="purchase-token-abc", **extra):
        body = {"package_name": PACKAGE, "product_id": PRODUCT, "purchase_token": token, "install_id": "inst-1", **extra}
        return self.client.post(URL, body, content_type="application/json", HTTP_AUTHORIZATION="Bearer tok")

    @mock.patch.object(google_play, "acknowledge")
    @mock.patch.object(google_play, "get_subscription")
    def test_active_trial_purchase(self, get_sub, ack):
        get_sub.return_value = google_response(trial=True)
        response = self.post()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertTrue(body["active"])
        self.assertTrue(body["in_trial"])
        self.assertRegex(body["expires_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        get_sub.assert_called_once_with(PACKAGE, "purchase-token-abc")
        ack.assert_not_called()
        sub = Subscription.objects.get()
        self.assertEqual((sub.install_id, sub.latest_order_id, sub.application), ("inst-1", "GPA.1234-5678", self.app))

    @mock.patch.object(google_play, "acknowledge")
    @mock.patch.object(google_play, "get_subscription")
    def test_all_base_plans_are_accepted(self, get_sub, ack):
        cases = [  # (plan base, días hasta el vencimiento que da Google, ¿prueba gratis?)
            ("mensual", 30, True),
            ("trimestral", 91, False),
            ("anual", 365, False),
        ]
        for plan, days, trial in cases:
            with self.subTest(plan=plan):
                get_sub.return_value = google_response(plan=plan, days=days, trial=trial)
                body = self.post(token=f"token-{plan}").json()
                self.assertTrue(body["active"])
                self.assertEqual(body["in_trial"], trial)
                expires = timezone.datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
                # Con renovación automática (cualquier plan) se responden 2 días de margen (RENEWAL_GRACE).
                self.assertAlmostEqual((expires - timezone.now()).days, days + 2, delta=1)
                self.assertAlmostEqual((Subscription.objects.get(purchase_token=f"token-{plan}").expires_at - timezone.now()).days, days, delta=1)
                sub = Subscription.objects.get(purchase_token=f"token-{plan}")
                self.assertEqual(sub.base_plan_id, plan)
                self.assertEqual(sub.offer_id, "prueba-1-mes" if trial else "")

    @mock.patch.object(google_play, "acknowledge")
    @mock.patch.object(google_play, "get_subscription")
    def test_acknowledges_pending_purchase(self, get_sub, ack):
        get_sub.return_value = google_response(acknowledged=False)
        self.assertTrue(self.post().json()["active"])
        ack.assert_called_once_with(PACKAGE, PRODUCT, "purchase-token-abc")
        self.assertTrue(Subscription.objects.get().acknowledged)

    @mock.patch.object(google_play, "get_subscription")
    def test_canceled_but_paid_keeps_access(self, get_sub):
        get_sub.return_value = google_response(state="SUBSCRIPTION_STATE_CANCELED", days=5)
        self.assertTrue(self.post().json()["active"])

    @mock.patch.object(google_play, "get_subscription")
    def test_no_grace_when_renewal_canceled(self, get_sub):
        # Renovación cancelada (prueba o plan pagado): sin margen, vence en la fecha real de Google.
        for plan, days, trial in [("mensual", 10, True), ("trimestral", 40, False), ("anual", 200, False)]:
            with self.subTest(plan=plan):
                get_sub.return_value = google_response(
                    state="SUBSCRIPTION_STATE_CANCELED", days=days, trial=trial, plan=plan
                )
                body = self.post(token=f"canceled-{plan}").json()
                self.assertTrue(body["active"])
                expires = timezone.datetime.fromisoformat(body["expires_at"].replace("Z", "+00:00"))
                self.assertAlmostEqual((expires - timezone.now()).days, days, delta=1)

    def replacement_response(self, start_days_ago, expires_in_days, plan="mensual"):
        """Respuesta real de Google (SOP 09/12) de una compra que reemplazó a otra durante la prueba."""
        now = timezone.now()
        return {
            "kind": "androidpublisher#subscriptionPurchaseV2",
            "startTime": (now - timedelta(days=start_days_ago)).strftime("%Y-%m-%dT%H:%M:%S.857Z"),
            "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
            "acknowledgementState": "ACKNOWLEDGEMENT_STATE_ACKNOWLEDGED",
            "linkedPurchaseToken": "token-anterior",
            "latestOrderId": "GPA.3377-4072-8756-79042",
            "lineItems": [{
                "productId": PRODUCT,
                "expiryTime": (now + timedelta(days=expires_in_days)).strftime("%Y-%m-%dT%H:%M:%S.619Z"),
                "offerPhase": {"prorationPeriod": {}},
                "offerDetails": {"basePlanId": plan},
                "itemReplacement": {"offerId": "prueba-1-mes", "productId": PRODUCT, "basePlanId": "mensual",
                                    "replacementMode": "WITHOUT_PRORATION"},
                "autoRenewingPlan": {"recurringPrice": {"units": "90", "currencyCode": "MXN"}, "autoRenewEnabled": True},
            }],
        }

    @mock.patch.object(google_play, "get_subscription")
    def test_trial_detected_without_free_trial_phase(self, get_sub):
        # Mensual con 7 días entre startTime y expiryTime y sin offerPhase.freeTrial: es la prueba.
        get_sub.return_value = self.replacement_response(start_days_ago=0, expires_in_days=7)
        self.assertTrue(self.post().json()["in_trial"])
        self.assertTrue(Subscription.objects.get().in_trial)

    def test_trial_fallback_does_not_mark_paid_periods(self):
        cases = [
            (40, 20, "mensual"),    # mensual ya renovada: entre inicio y vencimiento hay más de 8 días
            (0, 30, "mensual"),     # mensual pagada sin prueba (30 días)
            (0, 7, "trimestral"),   # otro plan: el respaldo solo aplica a "mensual"
        ]
        for start, expires, plan in cases:
            with self.subTest(start=start, expires=expires, plan=plan):
                status = google_play.parse_subscription(self.replacement_response(start, expires, plan), PRODUCT)
                self.assertFalse(status.in_trial)

    @mock.patch.object(google_play, "get_subscription")
    def test_replacement_marks_previous_purchase_as_replaced(self, get_sub):
        Subscription.objects.create(application=self.app, purchase_token="token-anterior", package_name=PACKAGE,
                                    product_id=PRODUCT, state="SUBSCRIPTION_STATE_ACTIVE", active=True,
                                    auto_renewing=True, last_verified_at=timezone.now() - timedelta(days=1))
        get_sub.return_value = self.replacement_response(start_days_ago=0, expires_in_days=7)
        self.post(token="token-nuevo")
        old = Subscription.objects.get(purchase_token="token-anterior")
        self.assertEqual((old.state, old.active, old.auto_renewing), (Subscription.REPLACED, False, False))
        self.assertTrue(Subscription.objects.get(purchase_token="token-nuevo").active)

    @mock.patch.object(google_play, "get_subscription")
    def test_expired_is_inactive(self, get_sub):
        get_sub.return_value = google_response(state="SUBSCRIPTION_STATE_EXPIRED", days=-1)
        self.assertEqual(self.post().json(), {"active": False})

    @mock.patch.object(google_play, "get_subscription")
    def test_invalid_token(self, get_sub):
        get_sub.side_effect = google_play.InvalidPurchase("404")
        self.assertEqual(self.post().json(), {"active": False})
        self.assertEqual(Subscription.objects.get().state, Subscription.INVALID)

    @mock.patch.object(google_play, "get_subscription")
    def test_other_product_is_invalid(self, get_sub):
        get_sub.return_value = google_response(product="otro_producto")
        self.assertEqual(self.post().json(), {"active": False})

    @mock.patch.object(google_play, "get_subscription")
    def test_google_down_returns_503(self, get_sub):
        get_sub.side_effect = google_play.GooglePlayError("timeout")
        self.assertEqual(self.post().status_code, 503)
        self.assertFalse(Subscription.objects.exists())

    @mock.patch.object(google_play, "get_subscription")
    def test_rejects_wrong_package_or_product(self, get_sub):
        self.assertEqual(self.post(package_name="com.otra.app").status_code, 400)
        self.assertEqual(self.post(product_id="otro").status_code, 400)
        get_sub.assert_not_called()

    @mock.patch.object(google_play, "get_subscription")
    def test_recent_verification_is_cached(self, get_sub):
        get_sub.return_value = google_response()
        self.post()
        self.post()
        self.assertEqual(get_sub.call_count, 1)
        Subscription.objects.update(last_verified_at=timezone.now() - timedelta(minutes=5))
        self.post()
        self.assertEqual(get_sub.call_count, 2)

    def test_requires_token(self):
        response = self.client.post(URL, {}, content_type="application/json")
        self.assertEqual(response.status_code, 401)

    def test_missing_service_account_is_503(self):
        google_play._credentials.cache_clear()
        with self.settings(GOOGLE_PLAY_SERVICE_ACCOUNT_FILE="/no/existe.json"):
            self.assertEqual(self.post().status_code, 503)
        google_play._credentials.cache_clear()


class PanelTests(TestCase):
    def test_list_and_detail(self):
        app = Application.objects.create(name="ViajeOK", code="viajeok")
        sub = Subscription.objects.create(
            application=app, purchase_token="t" * 40, package_name=PACKAGE, product_id=PRODUCT,
            state="SUBSCRIPTION_STATE_ACTIVE", active=True, in_trial=True,
        )
        get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        self.client.post(reverse("accounts:login"), {"username": "admin", "password": "S3gura!pass"})
        response = self.client.get(reverse("subscriptions:list"))
        self.assertContains(response, "En prueba")
        self.assertEqual(response.context["stats"]["trial"], 1)
        self.assertContains(self.client.get(reverse("subscriptions:detail", args=[sub.pk])), PRODUCT)

    def test_test_purchases_are_hidden_from_list_and_totals(self):
        app = Application.objects.create(name="ViajeOK", code="viajeok")
        common = {"application": app, "package_name": PACKAGE, "product_id": PRODUCT,
                  "state": "SUBSCRIPTION_STATE_ACTIVE", "active": True}
        Subscription.objects.create(purchase_token="real-1", in_trial=True, install_id="real-inst", base_plan_id="mensual", **common)
        Subscription.objects.create(purchase_token="real-2", in_trial=False, base_plan_id="mensual", **common)
        Subscription.objects.create(purchase_token="test-1", in_trial=True, test_purchase=True,
                                    install_id="test-inst", base_plan_id="anual", **common)
        get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        self.client.post(reverse("accounts:login"), {"username": "admin", "password": "S3gura!pass"})

        response = self.client.get(reverse("subscriptions:list"))
        self.assertEqual(response.context["stats"], {"total": 2, "with_access": 2, "trial": 1, "paying": 1})
        self.assertContains(response, "real-inst")
        self.assertNotContains(response, "test-inst")
        self.assertEqual(response.context["plans"], ["mensual"])  # el plan de la prueba no aparece en el filtro
        self.assertContains(response, "No se muestran 1 compra de prueba")

        tests = self.client.get(reverse("subscriptions:list"), {"pruebas": "1"})
        self.assertEqual(tests.context["stats"]["total"], 1)
        self.assertContains(tests, "test-inst")
        self.assertNotContains(tests, "real-inst")
        self.assertEqual(Subscription.objects.count(), 3)  # siguen guardadas en la base

    def test_filter_by_status(self):
        app = Application.objects.create(name="ViajeOK", code="viajeok")
        common = {"application": app, "package_name": PACKAGE, "product_id": PRODUCT, "state": "SUBSCRIPTION_STATE_ACTIVE"}
        Subscription.objects.create(purchase_token="a", active=True, in_trial=False, install_id="inst-pagando", **common)
        Subscription.objects.create(purchase_token="b", active=True, in_trial=True, install_id="inst-prueba", **common)
        Subscription.objects.create(purchase_token="c", active=False, install_id="inst-vencida", **common)
        get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        self.client.post(reverse("accounts:login"), {"username": "admin", "password": "S3gura!pass"})

        for status, expected in [("activa", "inst-pagando"), ("prueba", "inst-prueba"), ("sin_acceso", "inst-vencida")]:
            with self.subTest(status=status):
                response = self.client.get(reverse("subscriptions:list"), {"estado": status})
                self.assertEqual(response.context["stats"]["total"], 1)
                self.assertContains(response, expected)
        self.assertEqual(self.client.get(reverse("subscriptions:list")).context["stats"]["total"], 3)

    def test_filter_by_renewal(self):
        app = Application.objects.create(name="ViajeOK", code="viajeok")
        common = {"application": app, "package_name": PACKAGE, "product_id": PRODUCT,
                  "state": "SUBSCRIPTION_STATE_ACTIVE", "active": True}
        Subscription.objects.create(purchase_token="renueva", auto_renewing=True, install_id="inst-renueva", **common)
        Subscription.objects.create(purchase_token="cancelada", auto_renewing=False, install_id="inst-cancelada", **common)
        get_user_model().objects.create_user("admin", "admin@example.com", "S3gura!pass")
        self.client.post(reverse("accounts:login"), {"username": "admin", "password": "S3gura!pass"})

        renews = self.client.get(reverse("subscriptions:list"), {"renueva": "1"})
        self.assertContains(renews, "inst-renueva")
        self.assertNotContains(renews, "inst-cancelada")
        canceled = self.client.get(reverse("subscriptions:list"), {"renueva": "0"})
        self.assertContains(canceled, "inst-cancelada")
        self.assertNotContains(canceled, "inst-renueva")
        self.assertEqual(canceled.context["stats"]["total"], 1)

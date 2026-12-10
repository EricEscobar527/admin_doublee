from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, render

from apps.accounts.decorators import admin_required
from apps.applications.models import Application

from .models import Subscription


@admin_required
def subscription_list(request):
    # Las compras de prueba (cuentas de "Prueba de licencias") se guardan, pero no se mezclan con las
    # reales: no se listan ni cuentan en los totales salvo que se pidan con ?pruebas=1.
    show_tests = request.GET.get("pruebas") == "1"
    base = Subscription.objects.filter(test_purchase=show_tests)
    subscriptions = base.select_related("application")
    app = request.GET.get("app", "")
    status = request.GET.get("estado", "")
    plan = request.GET.get("plan", "")
    renews = request.GET.get("renueva", "")
    # order_by() quita el orden por fecha del modelo; sin eso, distinct() repite cada plan.
    plans = base.exclude(base_plan_id="").order_by().values_list("base_plan_id", flat=True).distinct()
    if app.isdigit():
        subscriptions = subscriptions.filter(application_id=int(app))
    # Mismos grupos que la etiqueta de la tabla y los recuadros de arriba.
    status_filters = {
        "activa": Q(active=True, in_trial=False),
        "prueba": Q(active=True, in_trial=True),
        "sin_acceso": Q(active=False),
    }
    if status in status_filters:
        subscriptions = subscriptions.filter(status_filters[status])
    if plan:
        subscriptions = subscriptions.filter(base_plan_id=plan)
    if renews in ("1", "0"):
        subscriptions = subscriptions.filter(auto_renewing=renews == "1")

    stats = subscriptions.aggregate(
        total=Count("id"),
        with_access=Count("id", filter=Q(active=True)),
        trial=Count("id", filter=Q(active=True, in_trial=True)),
        paying=Count("id", filter=Q(active=True, in_trial=False)),
    )
    filters = request.GET.copy()
    filters.pop("page", None)
    return render(
        request,
        "subscriptions/list.html",
        {
            "page": Paginator(subscriptions, 25).get_page(request.GET.get("page")),
            "stats": stats,
            "app": app,
            "status": status,
            "plan": plan,
            "renews": renews,
            "plans": sorted(plans),
            "show_tests": show_tests,
            "test_count": Subscription.objects.filter(test_purchase=True).count(),
            "applications": Application.objects.order_by("name"),
            "querystring": filters.urlencode(),
            "active_menu": "subscriptions",
        },
    )


@admin_required
def subscription_detail(request, pk):
    subscription = get_object_or_404(Subscription.objects.select_related("application"), pk=pk)
    return render(request, "subscriptions/detail.html", {"subscription": subscription, "active_menu": "subscriptions"})

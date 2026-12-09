"""
The sync diagnostics' pages, for the ``data`` role, behind the admin's login and look.

    /admin/sync/               what api-ocpp has that api-gateway lacks (locations, tariffs)
    /admin/sync/tariffs/       why each given tariff is missing or out of date in the gateway
    /admin/sync/locations/     the same for locations
    /admin/sync/gireve/        why Gireve may not keep each given (CPO) location

api-ocpp is read in the tenant chosen in the header. Everything is read live and nothing is
written: pushing a tariff or a location again stays with workflow's ``diagnostics.sync_*``.
"""

from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import NamedTuple

from django.contrib import admin
from django.http import Http404
from django.http import HttpRequest
from django.http import HttpResponse
from django.template.response import TemplateResponse
from django.utils import timezone

from config.tenancy import get_current_tenant
from sync.common import GATEWAY
from sync.common import GIREVE
from sync.common import Diagnosis
from sync.common import configured
from sync.common import parse_ids
from sync.gireve import diagnose_gireve_locations
from sync.locations import diagnose_locations
from sync.report import LOCATION_COLUMNS
from sync.report import TARIFF_COLUMNS
from sync.report import build_report
from sync.tariffs import diagnose_tariffs

TARIFFS = "tariffs"
LOCATIONS = "locations"


class Kind(NamedTuple):
    title: str
    # The service whose database the diagnosis needs besides api-ocpp's.
    service: str
    ids_label: str
    per_tenant: bool


KINDS = {
    TARIFFS: Kind("Tariffs: api-ocpp to gateway", GATEWAY, "Tariff ids from api-ocpp", True),
    LOCATIONS: Kind("Locations: api-ocpp to gateway", GATEWAY, "Location ids from api-ocpp", True),
    GIREVE: Kind("Locations on Gireve (CPO)", GIREVE, "OCPI location ids", False),
}

GATEWAY_DIAGNOSES: dict[str, Callable[[str, list[str], datetime], list[Diagnosis]]] = {
    TARIFFS: diagnose_tariffs,
    LOCATIONS: diagnose_locations,
}


def sync_report(request: HttpRequest) -> HttpResponse:
    """Locations and tariffs of the header's tenant that api-gateway lacks.

    ``only_syncable`` keeps what the sync is expected to push; ``include_pending`` also lists
    the rows changed since the last daily sync, which tonight's run should push. Each row links
    to its diagnosis.

    **Template:** :template:`sync/report.html`
    """
    tenant = get_current_tenant()
    only_syncable = "only_syncable" in request.GET
    include_pending = "include_pending" in request.GET
    context = admin.site.each_context(request) | {
        "title": "Sync report: api-ocpp to gateway",
        "tenant": tenant,
        "only_syncable": only_syncable,
        "include_pending": include_pending,
        "available": configured(GATEWAY),
        "kinds": KINDS,
    }
    if context["available"]:
        report = build_report(tenant, timezone.now(), only_syncable, include_pending)
        context["entities"] = [
            (LOCATIONS, LOCATION_COLUMNS, report.locations),
            (TARIFFS, TARIFF_COLUMNS, report.tariffs),
        ]
    return TemplateResponse(request, "sync/report.html", context)


def sync_diagnosis(request: HttpRequest, kind: str) -> HttpResponse:
    """One verdict per id, with the reasons: BLOCKED, NOT PICKED UP, OUT OF DATE or OK.

    ``kind`` is ``tariffs`` or ``locations`` (api-ocpp's, in the header's tenant, against
    api-gateway) or ``gireve`` (what api-gireve serves Gireve, against OCPI 2.1.1). ``ids`` come
    in the query string or, for long lists, by POST; ``gireve`` also takes ``all`` and
    ``only_problems``.

    **Template:** :template:`sync/diagnosis.html`
    """
    if kind not in KINDS:
        raise Http404("No such diagnosis.")
    params = request.POST if request.method == "POST" else request.GET
    ids = parse_ids(params.get("ids", ""))
    everything = kind == GIREVE and "all" in params
    only_problems = "only_problems" in params
    tenant = get_current_tenant()
    available = configured(KINDS[kind].service)

    diagnoses: list[Diagnosis] = []
    if available and kind == GIREVE and (ids or everything):
        diagnoses = diagnose_gireve_locations(None if everything else ids, only_problems)
    elif available and ids:
        diagnoses = GATEWAY_DIAGNOSES[kind](tenant, ids, timezone.now())

    context = admin.site.each_context(request) | {
        "title": KINDS[kind].title,
        "kind": kind,
        "kinds": KINDS,
        "current": KINDS[kind],
        "tenant": tenant,
        "ids": "\n".join(ids),
        "everything": everything,
        "only_problems": only_problems,
        "asked": bool(ids or everything),
        "available": available,
        "diagnoses": diagnoses,
        "counts": sorted(Counter(diagnosis.verdict for diagnosis in diagnoses).items()),
    }
    return TemplateResponse(request, "sync/diagnosis.html", context)

# What api-ocpp has that api-gateway lacks: locations and tariffs, compared by id.
#
# How the ids line up (api-ocpp core/ocpi.py + libft transforms): api-ocpp's locations.id and
# tariffs.id are the gateway's locations.id and tariffs.id.
from datetime import datetime
from typing import Any
from typing import NamedTuple

from django.db.models import Count
from django.db.models import Q
from django.db.models import QuerySet

from diagnostics.snapshot import ocpp_alias
from services.gateway.models import Location as GatewayLocation
from services.gateway.models import Tariff as GatewayTariff
from services.ocpp.models import Location
from services.ocpp.models import Tariff
from sync.common import GATEWAY
from sync.common import waiting_for_delta

LOCATION_COLUMNS = (
    "id",
    "name",
    "client",
    "sync_ocpi",
    "charge_points",
    "active_charge_points",
    "last_updated",
    "created_at",
)
TARIFF_COLUMNS = (
    "id",
    "name",
    "customer",
    "family",
    "type",
    "active_charge_points",
    "last_updated",
    "created_at",
)


class Missing(NamedTuple):
    """One entity's rows: how many were checked, and the ones the gateway lacks."""

    checked: int
    missing: list[dict[str, Any]]
    # Missing rows changed since the last daily sync: tonight's run should push them. They are
    # only in `missing` when asked for.
    pending: int


class Report(NamedTuple):
    locations: Missing
    tariffs: Missing


def rows(queryset: QuerySet[Any, Any], columns: tuple[str, ...]) -> list[dict[str, Any]]:
    # values() puts annotations last: the pages show the columns in this order.
    return [{column: row[column] for column in columns} for row in queryset.values(*columns)]


def ocpp_locations(tenant: str) -> list[dict[str, Any]]:
    return rows(
        Location.objects.using(ocpp_alias(tenant))
        .annotate(
            charge_points=Count("chargepointv16"),
            active_charge_points=Count("chargepointv16", filter=Q(chargepointv16__is_active=True)),
        )
        .order_by("-created_at"),
        LOCATION_COLUMNS,
    )


def ocpp_tariffs(tenant: str) -> list[dict[str, Any]]:
    return rows(
        Tariff.objects.using(ocpp_alias(tenant))
        .annotate(
            # The link's key is composite, so its charge point is what gets counted.
            active_charge_points=Count(
                "chargepointtarifflink__charge_point",
                filter=Q(chargepointtarifflink__charge_point__is_active=True),
            )
        )
        .order_by("-created_at"),
        TARIFF_COLUMNS,
    )


def gateway_ids(model: type[GatewayLocation] | type[GatewayTariff]) -> set[str]:
    ids = model.objects.using(GATEWAY).values_list("record_id", flat=True).iterator()
    return {id_ for id_ in ids if id_ is not None}


def compare(
    rows: list[dict[str, Any]], in_gateway: set[str], now: datetime, include_pending: bool
) -> Missing:
    missing = [row for row in rows if str(row["id"]) not in in_gateway]
    # NULL last_updated: never synced by the delta, so not pending.
    pending = [
        row
        for row in missing
        if row["last_updated"] and waiting_for_delta(row["last_updated"], now)
    ]
    if not include_pending:
        missing = [row for row in missing if row not in pending]
    return Missing(len(rows), missing, len(pending))


def build_report(
    tenant: str, now: datetime, only_syncable: bool = False, include_pending: bool = False
) -> Report:
    """Locations and tariffs of a tenant that are not in the gateway.

    `only_syncable` keeps what the sync is expected to push (workflow
    dags/gateway/csms_to_gateway.py): locations with sync_ocpi and an active charge point, and
    tariffs linked to an active charge point (the sync pushes every tariff; this narrows the list
    to the ones in use).
    """
    # api-ocpp first, the gateway second: anything created in between is then already in the
    # gateway's ids instead of showing up as a false "missing".
    locations = ocpp_locations(tenant)
    tariffs = ocpp_tariffs(tenant)
    if only_syncable:
        locations = [
            location
            for location in locations
            if location["sync_ocpi"] and location["active_charge_points"]
        ]
        tariffs = [tariff for tariff in tariffs if tariff["active_charge_points"]]
    return Report(
        locations=compare(locations, gateway_ids(GatewayLocation), now, include_pending),
        tariffs=compare(tariffs, gateway_ids(GatewayTariff), now, include_pending),
    )

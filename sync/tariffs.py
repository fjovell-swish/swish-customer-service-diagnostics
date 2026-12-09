# Why an api-ocpp tariff is missing from (or out of date in) api-gateway, and which locations a
# missing tariff holds back.
#
# What each check mirrors:
#     selection   workflow csms_gateway_tariffs_* DAGs: every tariff is listed, with no filter;
#                 the daily delta (02:00 UTC) takes those whose last_updated fell on the previous
#                 UTC day, the monthly full sync takes all of them
#     validation  api-ocpp's tariff responses (TariffOut) need type, elements and
#                 tariff_alt_text; api-gateway needs last_updated, and tariff_alt_text as a list
#                 of string-to-string objects
#     locations   api-gateway evses.tariff_id is a foreign key to tariffs.id, so a location whose
#                 EVSEs carry a tariff the gateway doesn't have fails to write. An EVSE carries
#                 its charge point's linked ROAMING tariff on a roaming charger and its DEFAULT
#                 tariff otherwise (api-ocpp get_default_cp_tariff_id); two of the same kind make
#                 api-ocpp fail to build the location.
import uuid
from collections import Counter
from datetime import datetime
from typing import Any
from typing import NamedTuple

from django.db.models import Count

from diagnostics.snapshot import ocpp_alias
from services.gateway.models import Evse
from services.gateway.models import Tariff as GatewayTariff
from services.ocpp.models import ChargePointTariffLink
from services.ocpp.models import ChargePointV16
from services.ocpp.models import Tariff
from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import GATEWAY
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import WARNING
from sync.common import Diagnosis
from sync.common import Finding
from sync.common import conclude
from sync.common import describe_timing
from sync.common import same_instant
from sync.common import uuids

MAX_LISTED_LOCATIONS = 5

ROAMING = "ROAMING"
DEFAULT = "DEFAULT"

NEXT_STEPS = {
    BLOCKED: "Fix the BLOCKER items in OCPP, then push it (workflow's diagnostics.sync_tariffs).",
    NOT_PICKED_UP: "Nothing blocks it: push it (workflow's diagnostics.sync_tariffs).",
    OUT_OF_DATE: "Push it (workflow's diagnostics.sync_tariffs).",
    OK: "Nothing to do.",
}


class GatewayUsage(NamedTuple):
    evses: int
    locations: int


class OcppTariffs(NamedTuple):
    tariffs: dict[str, Tariff]
    # Links of the given tariffs to active charge points of synced locations.
    links: list[ChargePointTariffLink]
    # Per charge point, how many tariffs of each type it is linked to.
    linked_types: dict[uuid.UUID, Counter[str]]


class GatewayTariffs(NamedTuple):
    last_updated: dict[str, datetime]
    usage: dict[str, GatewayUsage]


def evse_tariff_kind(charge_point: ChargePointV16) -> str:
    """The type of the tariff a charger's EVSEs carry (api-ocpp get_default_cp_tariff_id)."""
    return ROAMING if charge_point.charger_type.upper() == ROAMING else DEFAULT


def tariff_types_by_charge_point(
    tenant: str, charge_point_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Counter[str]]:
    linked: dict[uuid.UUID, Counter[str]] = {}
    rows = (
        ChargePointTariffLink.objects.using(ocpp_alias(tenant))
        .filter(charge_point_id__in=charge_point_ids)
        .values_list("charge_point_id", "tariff__type")
    )
    for charge_point_id, tariff_type in rows:
        linked.setdefault(charge_point_id, Counter())[(tariff_type or "").upper()] += 1
    return linked


def read_ocpp(tenant: str, ids: list[str]) -> OcppTariffs:
    alias = ocpp_alias(tenant)
    keys = uuids(ids)
    tariffs = {
        str(tariff.id): tariff for tariff in Tariff.objects.using(alias).filter(id__in=keys)
    }
    links = list(
        ChargePointTariffLink.objects.using(alias)
        .filter(
            tariff_id__in=keys,
            charge_point__is_active=True,
            charge_point__location__sync_ocpi=True,
        )
        .select_related("charge_point__location")
        .order_by("charge_point__location__name", "charge_point__identity")
    )
    linked_types = tariff_types_by_charge_point(
        tenant, list({link.charge_point_id for link in links})
    )
    return OcppTariffs(tariffs, links, linked_types)


def read_gateway(ids: list[str]) -> GatewayTariffs:
    last_updated = dict(
        GatewayTariff.objects.using(GATEWAY)
        .filter(record_id__in=ids)
        .values_list("record_id", "last_updated")
    )
    usage = {
        # The key is the tariff's OCPI id (a string), whatever the stubs make of `to_field`.
        str(row["tariff_id"]): GatewayUsage(row["evses"], row["locations"])
        for row in Evse.objects.using(GATEWAY)
        .filter(tariff_id__in=ids)
        .values("tariff_id")
        .annotate(evses=Count("id_db"), locations=Count("location_id", distinct=True))
    }
    return GatewayTariffs(last_updated, usage)


def is_display_text_list(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(item, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in item.items())
        for item in value
    )


def describe_locations(links: list[ChargePointTariffLink]) -> str:
    locations = dict.fromkeys(
        f"{link.charge_point.location_id} ({link.charge_point.location.name or 'no name'})"
        for link in links
        # The query only returns charge points of a location.
        if link.charge_point.location is not None
    )
    listed = list(locations)[:MAX_LISTED_LOCATIONS]
    more = len(locations) - len(listed)
    return ", ".join(listed) + (f" and {more} more" if more > 0 else "")


def diagnose(
    tariff_id: str, ocpp: OcppTariffs, gateway: GatewayTariffs, now: datetime
) -> Diagnosis:
    findings: list[Finding] = []
    tariff = ocpp.tariffs.get(tariff_id)
    if tariff is None:
        findings.append(Finding(BLOCKER, "Not found in api-ocpp (wrong id or wrong tenant)."))
        return conclude(tariff_id, "", findings, False, False, NEXT_STEPS)
    in_gateway = tariff_id in gateway.last_updated
    in_sync = in_gateway and same_instant(gateway.last_updated[tariff_id], tariff.last_updated)
    tariff_type = (tariff.type or "").upper()

    # --- validation ---
    for column in ("type", "elements", "tariff_alt_text"):
        if getattr(tariff, column) is None:
            findings.append(
                Finding(
                    BLOCKER,
                    f"{column} is NULL: api-ocpp can't serialize the tariff, so the scheduled"
                    " sync fails on the page that lists it and the manual sync answers 500.",
                )
            )
    if tariff.last_updated is None:
        findings.append(Finding(BLOCKER, "last_updated is NULL: the gateway requires it."))
    if tariff.tariff_alt_text is not None and not is_display_text_list(tariff.tariff_alt_text):
        findings.append(
            Finding(
                BLOCKER,
                "tariff_alt_text is not a list of text objects with string values: the gateway"
                " rejects the tariff (422).",
            )
        )
    if tariff.elements == []:
        findings.append(
            Finding(WARNING, "elements is empty: the gateway gets a tariff with no prices.")
        )

    # --- gateway state ---
    if in_gateway and not in_sync and tariff.last_updated is not None:
        findings.append(
            Finding(WARNING, "Changed in OCPP since the gateway's copy (last_updated differs).")
        )
    if not in_sync and tariff.last_updated is not None:
        findings.append(
            Finding(INFO, describe_timing(tariff.last_updated, now, "csms_gateway_tariffs_delta"))
        )
    usage = gateway.usage.get(tariff_id)
    if usage:
        findings.append(
            Finding(
                INFO,
                f"Used by {usage.evses} EVSE(s) at {usage.locations} location(s) in the gateway.",
            )
        )

    # --- locations: the EVSE tariff is a foreign key in the gateway ---
    links = [link for link in ocpp.links if str(link.tariff_id) == tariff_id]
    on_evses = [link for link in links if evse_tariff_kind(link.charge_point) == tariff_type]
    if not links:
        findings.append(
            Finding(INFO, "Not linked to any active charge point of a synced location.")
        )
    elif not on_evses:
        findings.append(
            Finding(
                INFO,
                "Not the tariff of any EVSE: an EVSE carries its charger's DEFAULT tariff"
                f" (ROAMING on roaming chargers), and this one is {tariff_type}.",
            )
        )
    elif not in_gateway:
        held_back = len({link.charge_point.location_id for link in on_evses})
        findings.append(
            Finding(
                WARNING,
                f"Holds back {held_back} location(s): their EVSEs reference it and gateway"
                " evses.tariff_id is a foreign key, so they fail to write until it is in the"
                f" gateway: {describe_locations(on_evses)}.",
            )
        )
    for link in on_evses:
        same_kind = ocpp.linked_types[link.charge_point_id][tariff_type]
        if same_kind > 1:
            findings.append(
                Finding(
                    WARNING,
                    f"Charge point {link.charge_point.identity} at"
                    f" {link.charge_point.location_id} has {same_kind} {tariff_type} tariffs"
                    " linked: api-ocpp fails to build that location ('Multiple tariffs found'),"
                    " so it can't sync.",
                )
            )
    return conclude(tariff_id, tariff.name or "", findings, in_gateway, in_sync, NEXT_STEPS)


def diagnose_tariffs(tenant: str, ids: list[str], now: datetime) -> list[Diagnosis]:
    ocpp = read_ocpp(tenant, ids)
    gateway = read_gateway(ids)
    return [diagnose(tariff_id, ocpp, gateway, now) for tariff_id in ids]

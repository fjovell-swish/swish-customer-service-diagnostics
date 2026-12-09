# Why an api-ocpp location is missing from (or out of date in) api-gateway, by replaying every
# step of the location sync against the data.
#
# What each check mirrors:
#     selection   workflow dags/gateway/csms_to_gateway.py: lists locations with an active charge
#                 point and skips sync_ocpi=false; the daily delta only picks locations whose
#                 last_updated falls on the previous UTC day
#     api-ocpp    get_default_cp_tariff_id: an EVSE carries its charger's linked DEFAULT tariff
#                 (ROAMING on a roaming charger); two of the same kind fail the whole location
#     validation  libft schema/gateway.py Location: last_updated, address, city and country are
#                 required
#     transform   libft transforms/cpo/location.py: since OCPP-787 (libft #129) a connector
#                 without connector_type or format is left out, and a charger without a tariff or
#                 a location without coordinates passes. An older libft rejects the whole
#                 location instead (and fails the whole page on missing coordinates), so these are
#                 warnings that say so.
#     gateway     api-gateway evses.evse_id is unique and evses.tariff_id is a foreign key to
#                 tariffs.id: a duplicate or already-used EVSE id, or an EVSE tariff the gateway
#                 doesn't have, fails the whole location write
#
# api-ocpp only bumps a location's last_updated when the location itself is edited, and never a
# charger's or connector's timestamps on edits, so only added chargers and connectors show up as
# changes.
import uuid
from collections import Counter
from collections import defaultdict
from datetime import datetime
from typing import Any
from typing import NamedTuple

from diagnostics.snapshot import ocpp_alias
from services.gateway.models import Evse
from services.gateway.models import Location as GatewayLocation
from services.gateway.models import Tariff as GatewayTariff
from services.ocpp.models import ChargePointTariffLink
from services.ocpp.models import ChargePointV16
from services.ocpp.models import ConnectorV16
from services.ocpp.models import Location
from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import EVSE_ID_PREFIX
from sync.common import GATEWAY
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import WARNING
from sync.common import Diagnosis
from sync.common import Finding
from sync.common import changed_after
from sync.common import conclude
from sync.common import describe_timing
from sync.common import uuids
from sync.tariffs import evse_tariff_kind

OLD_LIBFT = "a libft from before OCPP-787 (libft #129) rejects the whole location instead"

NEXT_STEPS = {
    BLOCKED: "Fix the BLOCKER items (in OCPP, or sync the tariff named), then push it"
    " (workflow's diagnostics.sync_locations).",
    NOT_PICKED_UP: "Nothing blocks it: push it (workflow's diagnostics.sync_locations).",
    OUT_OF_DATE: "Push it (workflow's diagnostics.sync_locations).",
    OK: "Nothing to do.",
}


class OcppLocations(NamedTuple):
    locations: dict[str, Location]
    charge_points: list[ChargePointV16]
    # Connectors of the active charge points.
    connectors: list[ConnectorV16]
    # Per charge point, the linked tariffs of the kind its EVSEs carry.
    evse_tariff_ids: dict[uuid.UUID, list[str]]


class GatewayLocations(NamedTuple):
    updated_at: dict[str, datetime]
    evse_owner: dict[str, str]
    tariffs: set[str]


def evse_id_for(connector: ConnectorV16) -> str:
    # Same string libft builds; a NULL evse_id becomes the literal "None".
    return f"{EVSE_ID_PREFIX}{connector.evse_id}"


def changed_at(row: ChargePointV16 | ConnectorV16) -> datetime | None:
    return max((value for value in (row.created_at, row.updated_at) if value), default=None)


def has_coordinates(coordinates: Any) -> bool:
    return bool(
        isinstance(coordinates, dict)
        and coordinates.get("latitude")
        and coordinates.get("longitude")
    )


def read_ocpp(tenant: str, ids: list[str]) -> OcppLocations:
    alias = ocpp_alias(tenant)
    keys = uuids(ids)
    locations = {
        str(location.id): location
        for location in Location.objects.using(alias).filter(id__in=keys)
    }
    charge_points = list(
        ChargePointV16.objects.using(alias).filter(location_id__in=keys).order_by("identity")
    )
    kinds = {charge_point.id: evse_tariff_kind(charge_point) for charge_point in charge_points}
    evse_tariff_ids: dict[uuid.UUID, list[str]] = defaultdict(list)
    links = (
        ChargePointTariffLink.objects.using(alias)
        .filter(charge_point_id__in=list(kinds))
        .order_by("tariff_id")
        .values_list("charge_point_id", "tariff_id", "tariff__type")
    )
    for charge_point_id, tariff_id, tariff_type in links:
        if (tariff_type or "").upper() == kinds[charge_point_id]:
            evse_tariff_ids[charge_point_id].append(str(tariff_id))
    connectors = list(
        ConnectorV16.objects.using(alias).filter(
            charge_point_id__in=[cp.id for cp in charge_points if cp.is_active]
        )
    )
    return OcppLocations(locations, charge_points, connectors, dict(evse_tariff_ids))


def read_gateway(ids: list[str], ocpp: OcppLocations) -> GatewayLocations:
    evse_ids = {evse_id_for(connector) for connector in ocpp.connectors}
    tariff_ids = {tariff_id for ids_ in ocpp.evse_tariff_ids.values() for tariff_id in ids_}
    return GatewayLocations(
        updated_at={
            str(id_): updated_at
            for id_, updated_at in GatewayLocation.objects.using(GATEWAY)
            .filter(record_id__in=ids)
            .values_list("record_id", "updated_at")
        },
        # An EVSE's location_id is the location's OCPI id (a string).
        evse_owner={
            evse_id: str(location_id)
            for evse_id, location_id in Evse.objects.using(GATEWAY)
            .filter(evse_id__in=evse_ids)
            .values_list("evse_id", "location_id")
        },
        tariffs=set(
            GatewayTariff.objects.using(GATEWAY)
            .filter(record_id__in=tariff_ids)
            .values_list("record_id", flat=True)
        ),
    )


def diagnose(
    location_id: str, ocpp: OcppLocations, gateway: GatewayLocations, now: datetime
) -> Diagnosis:
    findings: list[Finding] = []
    location = ocpp.locations.get(location_id)
    if location is None:
        findings.append(Finding(BLOCKER, "Not found in api-ocpp (wrong id or wrong tenant)."))
        return conclude(location_id, "", findings, False, False, NEXT_STEPS)
    in_gateway = location_id in gateway.updated_at
    in_sync = False

    # --- selection ---
    if not location.sync_ocpi:
        findings.append(
            Finding(BLOCKER, "sync_ocpi is false: the gateway sync skips this location.")
        )
    charge_points = [cp for cp in ocpp.charge_points if str(cp.location_id) == location_id]
    active = [cp for cp in charge_points if cp.is_active]
    if not charge_points:
        findings.append(
            Finding(BLOCKER, "No charge points: the sync only lists locations with an active one.")
        )
    elif not active:
        names = ", ".join(cp.identity for cp in charge_points)
        findings.append(
            Finding(
                BLOCKER,
                f"None of its {len(charge_points)} charge point(s) is active ({names}): the"
                " sync only lists locations with an active one.",
            )
        )

    # --- validation ---
    if location.last_updated is None:
        findings.append(
            Finding(BLOCKER, "last_updated is NULL: fails gateway validation (required field).")
        )
    for column in ("address", "city", "country"):
        if not getattr(location, column):
            findings.append(
                Finding(BLOCKER, f"{column} is empty: fails gateway validation (required field).")
            )
    if not has_coordinates(location.coordinates):
        findings.append(
            Finding(
                WARNING,
                "No coordinates: the gateway takes it, but it won't show on the map. A libft"
                " from before OCPP-787 (libft #129) fails the whole transform page instead,"
                " which stops every scheduled run at this location.",
            )
        )

    # --- transform: which EVSEs get built ---
    identity_of: dict[uuid.UUID | None, str] = {cp.id: cp.identity for cp in active}
    connectors = [c for c in ocpp.connectors if c.charge_point_id in identity_of]
    included = [c for c in connectors if c.connector_type and c.format]
    if active and not connectors:
        findings.append(
            Finding(WARNING, "Active charge points have no connectors: pushed with no EVSEs.")
        )
    for connector in connectors:
        missing = [
            column for column in ("connector_type", "format") if not getattr(connector, column)
        ]
        if missing:
            findings.append(
                Finding(
                    WARNING,
                    f"Connector {connector.evse_id or connector.id} of"
                    f" {identity_of[connector.charge_point_id]} has no {' or '.join(missing)}:"
                    f" it is left out of the gateway; {OLD_LIBFT}.",
                )
            )
    if connectors and not included:
        findings.append(
            Finding(WARNING, "No connector has a connector_type and format: pushed with no EVSEs.")
        )

    # --- EVSE tariffs: api-ocpp picks one per charger, the gateway needs it ---
    with_evses = {c.charge_point_id for c in included}
    missing_tariffs: dict[str, list[str]] = defaultdict(list)
    for cp in active:
        tariff_ids = ocpp.evse_tariff_ids.get(cp.id, [])
        kind = evse_tariff_kind(cp)
        if len(tariff_ids) > 1:
            findings.append(
                Finding(
                    BLOCKER,
                    f"Charge point {cp.identity} has {len(tariff_ids)} {kind} tariffs linked:"
                    " api-ocpp fails to build the location ('Multiple tariffs found').",
                )
            )
        elif not tariff_ids and cp.id in with_evses:
            findings.append(
                Finding(
                    WARNING,
                    f"Charge point {cp.identity} has no {kind} tariff linked: its EVSEs reach"
                    f" the gateway without one, so the app can't show a price; {OLD_LIBFT}.",
                )
            )
        elif tariff_ids and cp.id in with_evses and tariff_ids[0] not in gateway.tariffs:
            missing_tariffs[tariff_ids[0]].append(cp.identity)
    for tariff_id, identities in missing_tariffs.items():
        findings.append(
            Finding(
                BLOCKER,
                f"Tariff {tariff_id} of {', '.join(identities)} is not in the gateway, and"
                " gateway evses.tariff_id is a foreign key, so the write fails. Sync the tariff"
                " first.",
            )
        )

    # --- gateway write: evses.evse_id must be unique ---
    null_evse = [c for c in included if c.evse_id is None]
    if null_evse:
        findings.append(
            Finding(
                BLOCKER,
                f"{len(null_evse)} connector(s) have no evse_id, so their EVSE id becomes"
                f" '{EVSE_ID_PREFIX}None', which collides with every other such connector.",
            )
        )
    counts = Counter(evse_id_for(c) for c in included if c.evse_id is not None)
    for evse_id, count in counts.items():
        if count > 1:
            findings.append(
                Finding(
                    BLOCKER, f"EVSE id {evse_id} is used by {count} connectors of this location."
                )
            )
    for evse_id in counts:
        owner = gateway.evse_owner.get(evse_id)
        if owner and owner != location_id:
            findings.append(
                Finding(
                    BLOCKER,
                    f"EVSE id {evse_id} already belongs to gateway location {owner} (charger"
                    " moved?): the unique constraint rejects the write.",
                )
            )

    # --- state and timing ---
    changes = [changed_at(cp) for cp in active] + [changed_at(c) for c in connectors]
    added_at = [at for at in changes if at]
    last_updated = location.last_updated
    latest_change = max(added_at + ([last_updated] if last_updated else []), default=None)
    if last_updated and added_at and max(added_at) > last_updated:
        findings.append(
            Finding(
                INFO,
                f"Charge points or connectors were added ({max(added_at):%Y-%m-%d %H:%M}) after"
                f" the location's last_updated ({last_updated:%Y-%m-%d %H:%M}). The daily delta"
                " selects by location last_updated, so only the monthly full sync"
                " (csms_gateway_locations_full) picks them up.",
            )
        )
    if in_gateway:
        gateway_updated = gateway.updated_at[location_id]
        in_sync = latest_change is None or not changed_after(latest_change, gateway_updated)
        findings.append(
            Finding(
                INFO,
                f"Present in the gateway, last written {gateway_updated:%Y-%m-%d %H:%M}"
                " (gateway clock).",
            )
        )
        if not in_sync:
            findings.append(Finding(WARNING, "Changed in OCPP after the gateway's last write."))
    if not in_sync and last_updated:
        findings.append(
            Finding(INFO, describe_timing(last_updated, now, "csms_gateway_locations_delta"))
        )
    return conclude(location_id, location.name or "", findings, in_gateway, in_sync, NEXT_STEPS)


def diagnose_locations(tenant: str, ids: list[str], now: datetime) -> list[Diagnosis]:
    ocpp = read_ocpp(tenant, ids)
    gateway = read_gateway(ids, ocpp)
    return [diagnose(location_id, ocpp, gateway, now) for location_id in ids]

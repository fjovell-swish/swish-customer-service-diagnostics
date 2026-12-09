# Why Gireve may not keep one of our (CPO) locations, by checking what api-gireve serves it
# against OCPI 2.1.1.
#
# Gireve pulls our locations from api-gireve (GET /ocpi/cpo/2.1.1/locations, which reads
# locations_cpo) and never tells us when it rejects one: the location just isn't on Gireve.
#
# What each check mirrors:
#     api-gireve  a location missing from locations_cpo never reached api-gireve, so Gireve can't
#                 pull it: the CSMS -> CPO sync (csms_cpo_locations_sync_*) only sends roaming,
#                 active charge points of sync_ocpi locations
#     OCPI 2.1.1  required fields, string lengths, enum values, and coordinates with exactly 6
#                 decimals. libft #132 (ROT-1257) formats coordinates that way; locations synced
#                 before it still have them as typed.
#     Gireve      EVSEs need an eMI3 evse_id (FR*SWI*E<evse_id>), and a connector's tariff has to
#                 be one Gireve can pull from tariffs_cpo
import re
from typing import Any
from typing import NamedTuple

from services.gireve.models import CPOLocation
from services.gireve.models import CPOTariff
from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import GIREVE
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import WARNING
from sync.common import Diagnosis
from sync.common import Finding
from sync.common import conclude

# OCPI 2.1.1 values (mod_locations)
LOCATION_TYPES = {
    "ON_STREET",
    "PARKING_GARAGE",
    "UNDERGROUND_GARAGE",
    "PARKING_LOT",
    "OTHER",
    "UNKNOWN",
}
EVSE_STATUSES = {
    "AVAILABLE",
    "BLOCKED",
    "CHARGING",
    "INOPERATIVE",
    "OUTOFORDER",
    "PLANNED",
    "REMOVED",
    "RESERVED",
    "UNKNOWN",
}
CAPABILITIES = {
    "CHARGING_PROFILE_CAPABLE",
    "CREDIT_CARD_PAYABLE",
    "REMOTE_START_STOP_CAPABLE",
    "RESERVABLE",
    "RFID_READER",
    "UNLOCK_CAPABLE",
}
STANDARDS = {
    "CHADEMO",
    *(f"DOMESTIC_{letter}" for letter in "ABCDEFGHIJKL"),
    "IEC_60309_2_single_16",
    "IEC_60309_2_three_16",
    "IEC_60309_2_three_32",
    "IEC_60309_2_three_64",
    "IEC_62196_T1",
    "IEC_62196_T1_COMBO",
    "IEC_62196_T2",
    "IEC_62196_T2_COMBO",
    "IEC_62196_T3A",
    "IEC_62196_T3C",
    "TESLA_R",
    "TESLA_S",
}
FORMATS = {"SOCKET", "CABLE"}
POWER_TYPES = {"AC_1_PHASE", "AC_3_PHASE", "DC"}

# GeoLocation: exactly 6 decimals in 2.1.1 (2.2 relaxed this to 5-7)
LATITUDE = re.compile(r"^-?[0-9]{1,2}\.[0-9]{6}$")
LONGITUDE = re.compile(r"^-?[0-9]{1,3}\.[0-9]{6}$")
# ISO 3166-1 alpha-3 in 2.1.1 (alpha-2 only from 2.2)
COUNTRY = re.compile(r"^[A-Z]{3}$")
# eMI3 EVSE id, e.g. FR*SWI*E1007
EVSE_ID = re.compile(r"^[A-Z]{2}\*?[A-Z0-9]{3}\*?E[A-Z0-9*]{1,30}$")

# Model fields; the OCPI location id is `record_id` (the column `id`).
LOCATION_REQUIRED = {
    "record_id": "id",
    "type": "type",
    "address": "address",
    "city": "city",
    "postal_code": "postal_code",
    "country": "country",
    "coordinates": "coordinates",
    "last_updated": "last_updated",
}
EVSE_REQUIRED = ("uid", "status", "connectors", "last_updated")
CONNECTOR_REQUIRED = (
    "id",
    "standard",
    "format",
    "power_type",
    "voltage",
    "amperage",
    "last_updated",
)
MAX_LENGTHS = {"record_id": 39, "name": 255, "address": 45, "city": 45, "postal_code": 10}

NEXT_STEPS = {
    BLOCKED: "Fix the BLOCKER items in api-ocpp (location and charge points), bump the"
    " location's last_updated, run csms_cpo_locations_sync_delta, then ask Gireve to pull it"
    " again.",
    NOT_PICKED_UP: "Check it in api-ocpp with the location diagnosis, fix it, then run"
    " csms_cpo_locations_sync_delta.",
    OUT_OF_DATE: "Run csms_cpo_locations_sync_delta.",
    OK: "Nothing breaks OCPI 2.1.1. If Gireve still lacks it, ask Gireve for the rejection"
    " reason.",
}


class GireveLocations(NamedTuple):
    locations: dict[str, CPOLocation]
    # The tariffs Gireve can pull.
    tariffs: set[str]


def read_gireve(ids: list[str] | None) -> GireveLocations:
    """locations_cpo rows (all of them when ids is None) and the tariff ids Gireve can pull."""
    locations = CPOLocation.objects.using(GIREVE).order_by("name")
    if ids is not None:
        locations = locations.filter(record_id__in=ids)
    return GireveLocations(
        locations={location.record_id: location for location in locations},
        tariffs=set(CPOTariff.objects.using(GIREVE).values_list("record_id", flat=True)),
    )


def is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def check_coordinates(coordinates: Any, where: str) -> list[Finding]:
    if not isinstance(coordinates, dict):
        return [Finding(BLOCKER, f"{where}: no coordinates (required).")]
    findings = []
    for axis, pattern in (("latitude", LATITUDE), ("longitude", LONGITUDE)):
        value = coordinates.get(axis)
        if not isinstance(value, str) or not pattern.match(value):
            findings.append(
                Finding(BLOCKER, f"{where}: {axis} {value!r} does not have exactly 6 decimals.")
            )
    return findings


def check_connector(connector: dict[str, Any], where: str, tariffs: set[str]) -> list[Finding]:
    findings = [
        Finding(BLOCKER, f"{where}: {column} is empty (required).")
        for column in CONNECTOR_REQUIRED
        if is_empty(connector.get(column))
    ]
    for column, allowed in (
        ("standard", STANDARDS),
        ("format", FORMATS),
        ("power_type", POWER_TYPES),
    ):
        value = connector.get(column)
        if value and value not in allowed:
            findings.append(
                Finding(BLOCKER, f"{where}: {column} {value!r} is not an OCPI 2.1.1 value.")
            )
    for column in ("voltage", "amperage"):
        value = connector.get(column)
        if value is not None and not isinstance(value, int):
            findings.append(Finding(BLOCKER, f"{where}: {column} {value!r} is not an integer."))

    # tariff_id is optional in OCPI, but without it eMSPs can't show or charge a price.
    tariff_id = connector.get("tariff_id")
    if not tariff_id:
        findings.append(Finding(WARNING, f"{where}: no tariff_id, so eMSPs have no price for it."))
    elif tariff_id not in tariffs:
        findings.append(
            Finding(
                WARNING,
                f"{where}: tariff {tariff_id} is not in tariffs_cpo, so Gireve cannot pull it"
                " (csms_cpo_tariffs_sync_*).",
            )
        )
    return findings


def check_evse(evse: dict[str, Any], tariffs: set[str]) -> list[Finding]:
    where = f"EVSE {evse.get('uid')}"
    findings = [
        Finding(BLOCKER, f"{where}: {column} is empty (required).")
        for column in EVSE_REQUIRED
        if is_empty(evse.get(column))
    ]
    status = evse.get("status")
    if status and status not in EVSE_STATUSES:
        findings.append(
            Finding(BLOCKER, f"{where}: status {status!r} is not an OCPI 2.1.1 value.")
        )
    evse_id = evse.get("evse_id")
    if evse_id is None:
        findings.append(Finding(BLOCKER, f"{where}: no evse_id; Gireve identifies EVSEs by it."))
    elif not EVSE_ID.match(evse_id):
        findings.append(Finding(BLOCKER, f"{where}: evse_id {evse_id!r} is not in eMI3 format."))
    findings.extend(
        Finding(BLOCKER, f"{where}: capability {capability!r} is not an OCPI 2.1.1 value.")
        for capability in evse.get("capabilities") or []
        if capability not in CAPABILITIES
    )
    # Optional on an EVSE, but checked like the location's when present.
    if evse.get("coordinates") is not None:
        findings.extend(check_coordinates(evse["coordinates"], where))
    for connector in evse.get("connectors") or []:
        findings.extend(
            check_connector(connector, f"{where} connector {connector.get('id')}", tariffs)
        )
    return findings


def diagnose(location_id: str, gireve: GireveLocations) -> Diagnosis:
    location = gireve.locations.get(location_id)
    if location is None:
        finding = Finding(
            INFO,
            "Not in api-gireve locations_cpo, so Gireve cannot pull it. Run the location"
            " diagnosis on it in api-ocpp: the CPO sync only sends roaming, active charge points"
            " of sync_ocpi locations.",
        )
        return conclude(location_id, "", [finding], False, True, NEXT_STEPS)

    findings = [
        Finding(BLOCKER, f"{column} is empty (required).")
        for field, column in LOCATION_REQUIRED.items()
        if is_empty(getattr(location, field))
    ]
    for field, limit in MAX_LENGTHS.items():
        value = getattr(location, field)
        if isinstance(value, str) and len(value) > limit:
            findings.append(
                Finding(
                    BLOCKER,
                    f"{LOCATION_REQUIRED.get(field, field)} is {len(value)} characters"
                    f" (max {limit}).",
                )
            )
    if location.type and location.type not in LOCATION_TYPES:
        findings.append(Finding(BLOCKER, f"type {location.type!r} is not an OCPI 2.1.1 value."))
    if location.country and not COUNTRY.match(location.country):
        findings.append(
            Finding(BLOCKER, f"country {location.country!r} is not an ISO 3166-1 alpha-3 code.")
        )
    if location.coordinates is not None:
        findings.extend(check_coordinates(location.coordinates, "location"))

    evses: list[dict[str, Any]] = location.evses or []
    if not evses:
        findings.append(Finding(WARNING, "No EVSEs: there is nothing to charge at on Gireve."))
    seen = set()
    for evse in evses:
        if evse.get("uid") in seen:
            findings.append(Finding(BLOCKER, f"EVSE uid {evse.get('uid')} appears twice."))
        seen.add(evse.get("uid"))
        findings.extend(check_evse(evse, gireve.tariffs))

    findings.append(
        Finding(
            INFO,
            f"{len(evses)} EVSE(s), last_updated {location.last_updated}: Gireve only sees a"
            " change when its pull covers that date.",
        )
    )
    # Present in api-gireve counts as in sync: nothing tells us what Gireve holds.
    return conclude(location_id, location.name or "", findings, True, True, NEXT_STEPS)


def diagnose_gireve_locations(
    ids: list[str] | None, only_problems: bool = False
) -> list[Diagnosis]:
    """The given locations, or every location of locations_cpo when ids is None."""
    gireve = read_gireve(ids)
    diagnoses = [
        diagnose(location_id, gireve)
        for location_id in (list(gireve.locations) if ids is None else ids)
    ]
    if only_problems:
        diagnoses = [diagnosis for diagnosis in diagnoses if diagnosis.verdict != OK]
    return diagnoses

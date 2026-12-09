"""Why a location is missing from, or out of date in, the gateway."""

import uuid
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from typing import Any

import pytest
from django.db.models import Model

from services.gateway.models import Evse as GatewayEvse
from services.gateway.models import Location as GatewayLocation
from services.gateway.models import Tariff as GatewayTariff
from services.ocpp.models import ChargePointTariffLink
from services.ocpp.models import ChargePointV16
from services.ocpp.models import ConnectorV16
from services.ocpp.models import Location
from services.ocpp.models import Tariff
from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import WARNING
from sync.common import Diagnosis
from sync.locations import GatewayLocations
from sync.locations import OcppLocations
from sync.locations import diagnose
from sync.locations import diagnose_locations
from sync.locations import has_coordinates
from sync.locations import read_gateway
from sync.locations import read_ocpp


@pytest.fixture
def location(make_location: Callable[..., Location]) -> Location:
    return make_location()


@pytest.fixture
def tariff_id() -> str:
    return str(uuid.uuid4())


@pytest.fixture
def make_site(
    make_charge_point: Callable[..., ChargePointV16],
    make_connector: Callable[..., ConnectorV16],
    now: datetime,
) -> Callable[..., OcppLocations]:
    """What api-ocpp holds on a location: by default one active charger with one good connector.

    `tariffs`: the EVSE tariff ids of the charger; `connector`/`charge_point`: field overrides.
    """

    def factory(
        location: Location,
        tariffs: tuple[str, ...] = (),
        connectors: int = 1,
        connector: dict[str, Any] | None = None,
        charge_point: dict[str, Any] | None = None,
    ) -> OcppLocations:
        long_ago = now - timedelta(days=20)
        cp = make_charge_point(
            **{"location": location, "created_at": long_ago, "updated_at": None}
            | (charge_point or {})
        )
        rows = [
            make_connector(
                **{
                    "charge_point": cp,
                    "evse_id": 1000 + index,
                    "connector_type": "IEC_62196_T2",
                    "format": "SOCKET",
                    "created_at": long_ago,
                    "updated_at": None,
                }
                | (connector or {})
            )
            for index in range(connectors)
        ]
        return OcppLocations(
            {str(location.id): location},
            [cp],
            rows if cp.is_active else [],
            {cp.id: list(tariffs)} if tariffs else {},
        )

    return factory


@pytest.fixture
def make_gateway(location: Location, now: datetime) -> Callable[..., GatewayLocations]:
    """The gateway's side: by default it has the location, written yesterday."""

    def factory(
        present: bool = True,
        written: datetime | None = None,
        evse_owner: dict[str, str] | None = None,
        tariffs: tuple[str, ...] = (),
    ) -> GatewayLocations:
        updated_at = {str(location.id): written or now - timedelta(days=1)} if present else {}
        return GatewayLocations(updated_at, evse_owner or {}, set(tariffs))

    return factory


def test_location_unknown_id_is_blocked(
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    diagnosis = diagnose("nope", OcppLocations({}, [], [], {}), make_gateway(), now)

    assert diagnosis.verdict == BLOCKED
    assert messages(diagnosis, BLOCKER) == ["Not found in api-ocpp (wrong id or wrong tenant)."]


def test_location_in_sync_is_ok(
    location: Location,
    tariff_id: str,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, tariffs=(tariff_id,))

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(tariffs=(tariff_id,)), now)

    assert diagnosis.verdict == OK
    assert diagnosis.name == "Parking Nord"
    assert messages(diagnosis, BLOCKER) == messages(diagnosis, WARNING) == []
    assert messages(diagnosis, INFO) == [
        "Present in the gateway, last written 2026-11-17 12:00 (gateway clock)."
    ]


def test_location_missing_is_not_picked_up(
    location: Location,
    tariff_id: str,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, tariffs=(tariff_id,))
    gateway = make_gateway(present=False, tariffs=(tariff_id,))

    diagnosis = diagnose(str(location.id), ocpp, gateway, now)

    assert diagnosis.verdict == NOT_PICKED_UP
    assert "csms_gateway_locations_delta run of 2026-11-16" in messages(diagnosis, INFO)[0]


def test_location_edited_after_the_gateway_write_is_out_of_date(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    gateway = make_gateway(written=now - timedelta(days=10))

    diagnosis = diagnose(str(location.id), make_site(location), gateway, now)

    assert diagnosis.verdict == OUT_OF_DATE
    assert "Changed in OCPP after the gateway's last write." in messages(diagnosis, WARNING)


def test_location_with_added_connectors_waits_for_the_full_sync(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, connector={"created_at": now - timedelta(hours=2)})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert diagnosis.verdict == OUT_OF_DATE
    assert "only the monthly full sync" in messages(diagnosis, INFO)[0]


def test_location_not_synced_is_blocked(
    make_location: Callable[..., Location],
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    location = make_location(sync_ocpi=False)

    diagnosis = diagnose(str(location.id), make_site(location), make_gateway(), now)

    assert diagnosis.verdict == BLOCKED
    assert messages(diagnosis, BLOCKER) == [
        "sync_ocpi is false: the gateway sync skips this location."
    ]


def test_location_without_charge_points_is_blocked(
    location: Location,
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = OcppLocations({str(location.id): location}, [], [], {})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert messages(diagnosis, BLOCKER) == [
        "No charge points: the sync only lists locations with an active one."
    ]
    assert diagnosis.verdict == BLOCKED


def test_location_with_only_inactive_charge_points_is_blocked(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, charge_point={"is_active": False, "identity": "CP-OFF"})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert messages(diagnosis, BLOCKER) == [
        "None of its 1 charge point(s) is active (CP-OFF): the sync only lists locations with"
        " an active one."
    ]


@pytest.mark.parametrize("column", ["address", "city", "country", "last_updated"])
def test_location_missing_required_field_is_blocked(
    make_location: Callable[..., Location],
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
    column: str,
) -> None:
    location = make_location(**{column: None})

    diagnosis = diagnose(str(location.id), make_site(location), make_gateway(present=False), now)

    (blocker,) = messages(diagnosis, BLOCKER)
    assert blocker.startswith(f"{column} is ")
    assert "fails gateway validation" in blocker


def test_location_without_coordinates_only_warns(
    make_location: Callable[..., Location],
    tariff_id: str,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    location = make_location(coordinates={"latitude": "48.85", "longitude": ""})
    ocpp = make_site(location, tariffs=(tariff_id,))

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(tariffs=(tariff_id,)), now)

    assert messages(diagnosis, BLOCKER) == []
    assert messages(diagnosis, WARNING)[0].startswith("No coordinates")


@pytest.mark.parametrize(
    ("coordinates", "expected"),
    [
        ({"latitude": "48.85", "longitude": "2.35"}, True),
        ({"latitude": "48.85"}, False),
        (None, False),
        ("48.85,2.35", False),
    ],
)
def test_location_has_coordinates(coordinates: Any, expected: bool) -> None:
    assert has_coordinates(coordinates) is expected


def test_location_active_charger_without_connectors_warns(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    diagnosis = diagnose(str(location.id), make_site(location, connectors=0), make_gateway(), now)

    assert messages(diagnosis, WARNING) == [
        "Active charge points have no connectors: pushed with no EVSEs."
    ]


def test_location_connector_without_type_is_left_out(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, connector={"connector_type": None, "format": ""})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    left_out, no_evses = messages(diagnosis, WARNING)
    assert left_out.startswith("Connector 1000 of FR*SWI*CP001 has no connector_type or format")
    assert no_evses == "No connector has a connector_type and format: pushed with no EVSEs."


def test_location_charger_with_two_evse_tariffs_is_blocked(
    location: Location,
    tariff_id: str,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, tariffs=(tariff_id, str(uuid.uuid4())))

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert messages(diagnosis, BLOCKER) == [
        "Charge point FR*SWI*CP001 has 2 DEFAULT tariffs linked: api-ocpp fails to build the"
        " location ('Multiple tariffs found')."
    ]


def test_location_charger_without_a_tariff_warns(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, charge_point={"charger_type": "ROAMING"})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    (warning,) = messages(diagnosis, WARNING)
    assert warning.startswith("Charge point FR*SWI*CP001 has no ROAMING tariff linked")


def test_location_tariff_missing_in_the_gateway_is_blocked(
    location: Location,
    tariff_id: str,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, tariffs=(tariff_id,))

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    (blocker,) = messages(diagnosis, BLOCKER)
    assert blocker.startswith(f"Tariff {tariff_id} of FR*SWI*CP001 is not in the gateway")


def test_location_connectors_without_evse_id_are_blocked(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, connectors=2, connector={"evse_id": None})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert messages(diagnosis, BLOCKER)[0].startswith("2 connector(s) have no evse_id")
    assert "'FR*SWI*ENone'" in messages(diagnosis, BLOCKER)[0]


def test_location_duplicate_evse_id_is_blocked(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_site(location, connectors=2, connector={"evse_id": 7})

    diagnosis = diagnose(str(location.id), ocpp, make_gateway(), now)

    assert "EVSE id FR*SWI*E7 is used by 2 connectors of this location." in messages(
        diagnosis, BLOCKER
    )


def test_location_evse_id_owned_by_another_gateway_location_is_blocked(
    location: Location,
    make_site: Callable[..., OcppLocations],
    make_gateway: Callable[..., GatewayLocations],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    gateway = make_gateway(evse_owner={"FR*SWI*E1000": "OTHER", "FR*SWI*E1001": str(location.id)})

    diagnosis = diagnose(str(location.id), make_site(location, connectors=2), gateway, now)

    (blocker,) = messages(diagnosis, BLOCKER)
    assert "EVSE id FR*SWI*E1000 already belongs to gateway location OTHER" in blocker


# --- the queries ---


@pytest.fixture
def saved(
    save: Callable[[str, Model], Model],
    make_location: Callable[..., Location],
    make_tariff: Callable[..., Tariff],
    make_charge_point: Callable[..., ChargePointV16],
    make_connector: Callable[..., ConnectorV16],
    make_tariff_link: Callable[[ChargePointV16, Tariff], ChargePointTariffLink],
) -> dict[str, Any]:
    """In api-ocpp: a location with an active public charger (DEFAULT and ROAMING tariffs linked,
    one good connector), an inactive charger with a connector, and another location's charger."""
    location, other = make_location(), make_location(name="Other")
    default, roaming = make_tariff(type="DEFAULT"), make_tariff(type="ROAMING")
    active = make_charge_point(identity="CP-A", location=location)
    inactive = make_charge_point(identity="CP-B", location=location, is_active=False)
    elsewhere = make_charge_point(identity="CP-C", location=other)
    good = {"evse_id": 42, "connector_type": "IEC_62196_T2", "format": "SOCKET"}
    connector = make_connector(charge_point=active, **good)
    rows = [location, other, default, roaming, active, inactive, elsewhere, connector]
    rows.append(make_connector(charge_point=inactive, evse_id=43))
    rows.append(make_connector(charge_point=elsewhere, evse_id=44))
    rows.extend(make_tariff_link(active, tariff) for tariff in (default, roaming))
    for row in rows:
        save("public", row)
    return {"location": location, "default": default, "active": active, "connector": connector}


@pytest.mark.django_db(databases="__all__")
def test_location_read_ocpp(saved: dict[str, Any]) -> None:
    location_id = str(saved["location"].id)

    ocpp = read_ocpp("public", [location_id, "not-a-uuid"])

    assert list(ocpp.locations) == [location_id]
    assert [cp.identity for cp in ocpp.charge_points] == ["CP-A", "CP-B"]
    assert [connector.id for connector in ocpp.connectors] == [saved["connector"].id]
    assert ocpp.evse_tariff_ids == {saved["active"].id: [str(saved["default"].id)]}


@pytest.mark.django_db(databases="__all__")
def test_location_read_gateway_looks_up_its_evse_ids_and_tariffs(
    saved: dict[str, Any],
    make_gateway_location: Callable[..., GatewayLocation],
    make_gateway_tariff: Callable[..., GatewayTariff],
    make_gateway_evse: Callable[..., GatewayEvse],
    now: datetime,
) -> None:
    location_id, tariff_id = str(saved["location"].id), str(saved["default"].id)
    make_gateway_tariff(tariff_id)
    make_gateway_tariff("UNRELATED")
    make_gateway_evse("FR*SWI*E42", make_gateway_location("OLD-SITE"))
    make_gateway_evse("FR*SWI*E99", make_gateway_location(location_id))

    gateway = read_gateway([location_id], read_ocpp("public", [location_id]))

    assert gateway.updated_at == {location_id: now}
    assert gateway.evse_owner == {"FR*SWI*E42": "OLD-SITE"}
    assert gateway.tariffs == {tariff_id}


@pytest.mark.django_db(databases="__all__")
def test_locations_diagnosed_in_the_order_given(
    saved: dict[str, Any],
    make_gateway_tariff: Callable[..., GatewayTariff],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    location_id = str(saved["location"].id)
    make_gateway_tariff(str(saved["default"].id))

    unknown, diagnosis = diagnose_locations("public", ["nope", location_id], now)

    assert unknown.verdict == BLOCKED
    assert diagnosis.verdict == NOT_PICKED_UP
    assert messages(diagnosis, BLOCKER) == []

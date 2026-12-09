"""Why Gireve may not keep one of our locations: what api-gireve serves, against OCPI 2.1.1."""

from collections.abc import Callable
from typing import Any

import pytest

from services.gireve.models import CPOLocation
from services.gireve.models import CPOTariff
from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import WARNING
from sync.common import Diagnosis
from sync.gireve import GireveLocations
from sync.gireve import diagnose
from sync.gireve import diagnose_gireve_locations
from sync.gireve import read_gireve


@pytest.fixture
def check(
    messages: Callable[[Diagnosis, str], list[str]],
) -> Callable[[CPOLocation, str], list[str]]:
    """The findings of one level for a location, with TARIFF-1 as the only tariff to pull."""

    def findings(location: CPOLocation, level: str) -> list[str]:
        gireve = GireveLocations({location.record_id: location}, {"TARIFF-1"})
        return messages(diagnose(location.record_id, gireve), level)

    return findings


def test_gireve_valid_location_is_ok(make_cpo_location: Callable[..., CPOLocation]) -> None:
    location = make_cpo_location()

    diagnosis = diagnose(
        location.record_id, GireveLocations({location.record_id: location}, {"TARIFF-1"})
    )

    assert diagnosis.verdict == OK
    assert diagnosis.name == "Parking Nord"
    assert [finding.level for finding in diagnosis.findings] == [INFO]
    assert diagnosis.findings[0].message.startswith("1 EVSE(s), last_updated 2026-11-15")


def test_gireve_location_not_in_api_gireve_is_not_picked_up() -> None:
    diagnosis = diagnose("LOC-404", GireveLocations({}, set()))

    assert diagnosis.verdict == NOT_PICKED_UP
    assert diagnosis.findings[0].message.startswith("Not in api-gireve locations_cpo")


@pytest.mark.parametrize(
    "column", ["type", "address", "city", "postal_code", "country", "coordinates", "last_updated"]
)
def test_gireve_location_required_fields(
    make_cpo_location: Callable[..., CPOLocation],
    check: Callable[[CPOLocation, str], list[str]],
    column: str,
) -> None:
    assert check(make_cpo_location(**{column: None}), BLOCKER) == [
        f"{column} is empty (required)."
    ]


def test_gireve_location_without_an_id_is_blocked(
    make_cpo_location: Callable[..., CPOLocation], check: Callable[[CPOLocation, str], list[str]]
) -> None:
    assert check(make_cpo_location(record_id=""), BLOCKER) == ["id is empty (required)."]


def test_gireve_location_too_long_fields_are_blocked(
    make_cpo_location: Callable[..., CPOLocation], check: Callable[[CPOLocation, str], list[str]]
) -> None:
    location = make_cpo_location(record_id="L" * 40, address="A" * 46, name="N" * 256)

    assert check(location, BLOCKER) == [
        "id is 40 characters (max 39).",
        "name is 256 characters (max 255).",
        "address is 46 characters (max 45).",
    ]


def test_gireve_location_type_and_country_must_be_ocpi_values(
    make_cpo_location: Callable[..., CPOLocation], check: Callable[[CPOLocation, str], list[str]]
) -> None:
    assert check(make_cpo_location(type="GARAGE", country="FR"), BLOCKER) == [
        "type 'GARAGE' is not an OCPI 2.1.1 value.",
        "country 'FR' is not an ISO 3166-1 alpha-3 code.",
    ]


@pytest.mark.parametrize(
    ("coordinates", "blockers"),
    [
        (
            {"latitude": "48.8566", "longitude": 2.3522},
            [
                "location: latitude '48.8566' does not have exactly 6 decimals.",
                "location: longitude 2.3522 does not have exactly 6 decimals.",
            ],
        ),
        ("48.856600,2.352200", ["location: no coordinates (required)."]),
    ],
)
def test_gireve_location_coordinates_need_six_decimals(
    make_cpo_location: Callable[..., CPOLocation],
    check: Callable[[CPOLocation, str], list[str]],
    coordinates: Any,
    blockers: list[str],
) -> None:
    assert check(make_cpo_location(coordinates=coordinates), BLOCKER) == blockers


def test_gireve_location_without_evses_warns(
    make_cpo_location: Callable[..., CPOLocation], check: Callable[[CPOLocation, str], list[str]]
) -> None:
    assert check(make_cpo_location(evses=None), WARNING) == [
        "No EVSEs: there is nothing to charge at on Gireve."
    ]


def test_gireve_evse_uid_twice_is_blocked(
    make_cpo_location: Callable[..., CPOLocation],
    make_ocpi_evse: Callable[..., dict[str, Any]],
    check: Callable[[CPOLocation, str], list[str]],
) -> None:
    location = make_cpo_location(evses=[make_ocpi_evse(), make_ocpi_evse()])

    assert check(location, BLOCKER) == ["EVSE uid 1007 appears twice."]


def test_gireve_evse_checks(
    make_cpo_location: Callable[..., CPOLocation],
    make_ocpi_evse: Callable[..., dict[str, Any]],
    check: Callable[[CPOLocation, str], list[str]],
) -> None:
    evse = make_ocpi_evse(
        status="FREE",
        evse_id="1007",
        capabilities=["RFID_READER", "NFC"],
        coordinates={"latitude": "48.856600", "longitude": "2.35"},
        connectors=[],
    )

    assert check(make_cpo_location(evses=[evse]), BLOCKER) == [
        "EVSE 1007: connectors is empty (required).",
        "EVSE 1007: status 'FREE' is not an OCPI 2.1.1 value.",
        "EVSE 1007: evse_id '1007' is not in eMI3 format.",
        "EVSE 1007: capability 'NFC' is not an OCPI 2.1.1 value.",
        "EVSE 1007: longitude '2.35' does not have exactly 6 decimals.",
    ]


def test_gireve_evse_without_evse_id_is_blocked(
    make_cpo_location: Callable[..., CPOLocation],
    make_ocpi_evse: Callable[..., dict[str, Any]],
    check: Callable[[CPOLocation, str], list[str]],
) -> None:
    location = make_cpo_location(evses=[make_ocpi_evse(evse_id=None)])

    assert check(location, BLOCKER) == ["EVSE 1007: no evse_id; Gireve identifies EVSEs by it."]


def test_gireve_connector_checks(
    make_cpo_location: Callable[..., CPOLocation],
    make_ocpi_evse: Callable[..., dict[str, Any]],
    make_ocpi_connector: Callable[..., dict[str, Any]],
    check: Callable[[CPOLocation, str], list[str]],
) -> None:
    connector = make_ocpi_connector(
        standard="TYPE_2", format="PLUG", power_type=None, voltage="230", amperage=32.5
    )
    location = make_cpo_location(evses=[make_ocpi_evse(connectors=[connector])])

    assert check(location, BLOCKER) == [
        "EVSE 1007 connector 1: power_type is empty (required).",
        "EVSE 1007 connector 1: standard 'TYPE_2' is not an OCPI 2.1.1 value.",
        "EVSE 1007 connector 1: format 'PLUG' is not an OCPI 2.1.1 value.",
        "EVSE 1007 connector 1: voltage '230' is not an integer.",
        "EVSE 1007 connector 1: amperage 32.5 is not an integer.",
    ]


@pytest.mark.parametrize(
    ("tariff_id", "warning"),
    [
        (None, "EVSE 1007 connector 1: no tariff_id, so eMSPs have no price for it."),
        (
            "TARIFF-2",
            "EVSE 1007 connector 1: tariff TARIFF-2 is not in tariffs_cpo, so Gireve cannot pull"
            " it (csms_cpo_tariffs_sync_*).",
        ),
    ],
)
def test_gireve_connector_tariff_only_warns(
    make_cpo_location: Callable[..., CPOLocation],
    make_ocpi_evse: Callable[..., dict[str, Any]],
    make_ocpi_connector: Callable[..., dict[str, Any]],
    check: Callable[[CPOLocation, str], list[str]],
    tariff_id: str | None,
    warning: str,
) -> None:
    connector = make_ocpi_connector(tariff_id=tariff_id)
    location = make_cpo_location(evses=[make_ocpi_evse(connectors=[connector])])

    assert check(location, WARNING) == [warning]
    assert check(location, BLOCKER) == []


# --- the queries ---


@pytest.fixture
def served(
    make_cpo_location: Callable[..., CPOLocation], make_cpo_tariff: Callable[..., CPOTariff]
) -> dict[str, CPOLocation]:
    """In api-gireve: a valid location, one that breaks OCPI, and the tariff they use."""
    make_cpo_tariff("TARIFF-1")
    locations = {
        "good": make_cpo_location(name="A good one"),
        "bad": make_cpo_location(name="Bad country", country="FR"),
    }
    for location in locations.values():
        location.save(force_insert=True)
    return locations


@pytest.mark.django_db(databases="__all__")
def test_gireve_read_the_given_locations(served: dict[str, CPOLocation]) -> None:
    gireve = read_gireve([served["bad"].record_id, "LOC-404"])

    assert list(gireve.locations) == [served["bad"].record_id]
    assert gireve.tariffs == {"TARIFF-1"}


@pytest.mark.django_db(databases="__all__")
def test_gireve_diagnose_given_ids_in_order(served: dict[str, CPOLocation]) -> None:
    ids = ["LOC-404", served["bad"].record_id, served["good"].record_id]

    diagnoses = diagnose_gireve_locations(ids)

    assert [diagnosis.verdict for diagnosis in diagnoses] == [NOT_PICKED_UP, BLOCKED, OK]


@pytest.mark.django_db(databases="__all__")
def test_gireve_diagnose_every_location_by_name(served: dict[str, CPOLocation]) -> None:
    diagnoses = diagnose_gireve_locations(None)

    assert [diagnosis.name for diagnosis in diagnoses] == ["A good one", "Bad country"]


@pytest.mark.django_db(databases="__all__")
def test_gireve_diagnose_only_problems(served: dict[str, CPOLocation]) -> None:
    diagnoses = diagnose_gireve_locations(None, only_problems=True)

    assert [diagnosis.id for diagnosis in diagnoses] == [served["bad"].record_id]

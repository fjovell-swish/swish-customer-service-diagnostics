"""Why a tariff is missing from, or out of date in, the gateway."""

from collections import Counter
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
from sync.tariffs import GatewayTariffs
from sync.tariffs import GatewayUsage
from sync.tariffs import OcppTariffs
from sync.tariffs import describe_locations
from sync.tariffs import diagnose
from sync.tariffs import diagnose_tariffs
from sync.tariffs import is_display_text_list
from sync.tariffs import read_gateway
from sync.tariffs import read_ocpp


@pytest.fixture
def tariff(make_tariff: Callable[..., Tariff]) -> Tariff:
    return make_tariff()


@pytest.fixture
def location(make_location: Callable[..., Location]) -> Location:
    return make_location()


@pytest.fixture
def make_ocpp(
    make_charge_point: Callable[..., ChargePointV16],
    make_tariff_link: Callable[[ChargePointV16, Tariff], ChargePointTariffLink],
    location: Location,
) -> Callable[..., OcppTariffs]:
    """What api-ocpp holds on a tariff: `chargers` (charger_type each) at one location link it."""

    def factory(tariff: Tariff, chargers: tuple[str, ...] = (), same_kind: int = 1) -> OcppTariffs:
        links, linked_types = [], {}
        for index, charger_type in enumerate(chargers):
            charge_point = make_charge_point(
                identity=f"CP-{index}", charger_type=charger_type, location=location
            )
            links.append(make_tariff_link(charge_point, tariff))
            linked_types[charge_point.id] = Counter({(tariff.type or "").upper(): same_kind})
        return OcppTariffs({str(tariff.id): tariff}, links, linked_types)

    return factory


@pytest.fixture
def in_sync_gateway(tariff: Tariff) -> GatewayTariffs:
    return GatewayTariffs({str(tariff.id): tariff.last_updated}, {})  # type: ignore[dict-item]


@pytest.fixture
def empty_gateway() -> GatewayTariffs:
    return GatewayTariffs({}, {})


def test_tariff_unknown_id_is_blocked(
    empty_gateway: GatewayTariffs, now: datetime, messages: Callable[[Diagnosis, str], list[str]]
) -> None:
    diagnosis = diagnose("not-a-tariff", OcppTariffs({}, [], {}), empty_gateway, now)

    assert diagnosis.verdict == BLOCKED
    assert messages(diagnosis, BLOCKER) == ["Not found in api-ocpp (wrong id or wrong tenant)."]


def test_tariff_in_sync_is_ok(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    in_sync_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), in_sync_gateway, now)

    assert diagnosis.verdict == OK
    assert diagnosis.name == "Public AC"
    assert diagnosis.next_step == "Nothing to do."
    assert messages(diagnosis, INFO) == [
        "Not linked to any active charge point of a synced location."
    ]


def test_tariff_missing_is_not_picked_up_and_says_when_it_should_have_synced(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), empty_gateway, now)

    assert diagnosis.verdict == NOT_PICKED_UP
    assert "csms_gateway_tariffs_delta run of 2026-11-16" in messages(diagnosis, INFO)[0]


def test_tariff_changed_since_the_gateway_copy_is_out_of_date(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    gateway = GatewayTariffs({str(tariff.id): now - timedelta(days=10)}, {})

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), gateway, now)

    assert diagnosis.verdict == OUT_OF_DATE
    assert messages(diagnosis, WARNING) == [
        "Changed in OCPP since the gateway's copy (last_updated differs)."
    ]


@pytest.mark.parametrize("column", ["type", "elements", "tariff_alt_text"])
def test_tariff_null_column_blocks(
    make_tariff: Callable[..., Tariff],
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    column: str,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff = make_tariff(**{column: None})

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), empty_gateway, now)

    assert diagnosis.verdict == BLOCKED
    assert messages(diagnosis, BLOCKER)[0].startswith(f"{column} is NULL")


def test_tariff_without_last_updated_blocks_and_has_no_timing(
    make_tariff: Callable[..., Tariff],
    make_ocpp: Callable[..., OcppTariffs],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff = make_tariff(last_updated=None)
    gateway = GatewayTariffs({str(tariff.id): now}, {})

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), gateway, now)

    assert messages(diagnosis, BLOCKER) == ["last_updated is NULL: the gateway requires it."]
    assert messages(diagnosis, WARNING) == []
    assert len(messages(diagnosis, INFO)) == 1


def test_tariff_alt_text_must_be_text_objects(
    make_tariff: Callable[..., Tariff],
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff = make_tariff(tariff_alt_text=[{"language": "en", "text": 35}])

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), empty_gateway, now)

    assert "the gateway rejects the tariff (422)" in messages(diagnosis, BLOCKER)[0]


def test_tariff_without_elements_warns(
    make_tariff: Callable[..., Tariff],
    make_ocpp: Callable[..., OcppTariffs],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff = make_tariff(elements=[])
    gateway = GatewayTariffs({str(tariff.id): tariff.last_updated}, {})  # type: ignore[dict-item]

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), gateway, now)

    assert diagnosis.verdict == OK
    assert messages(diagnosis, WARNING) == [
        "elements is empty: the gateway gets a tariff with no prices."
    ]


def test_tariff_gateway_usage_is_reported(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    gateway = GatewayTariffs(
        {str(tariff.id): tariff.last_updated},  # type: ignore[dict-item]
        {str(tariff.id): GatewayUsage(evses=4, locations=2)},
    )

    diagnosis = diagnose(str(tariff.id), make_ocpp(tariff), gateway, now)

    assert "Used by 4 EVSE(s) at 2 location(s) in the gateway." in messages(diagnosis, INFO)


def test_tariff_missing_holds_back_its_locations(
    tariff: Tariff,
    location: Location,
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_ocpp(tariff, chargers=("PUBLIC", "PRIVATE"))

    diagnosis = diagnose(str(tariff.id), ocpp, empty_gateway, now)

    (warning,) = messages(diagnosis, WARNING)
    assert warning.startswith("Holds back 1 location(s)")
    assert f"{location.id} (Parking Nord)" in warning


def test_tariff_of_another_kind_than_the_chargers_is_on_no_evse(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_ocpp(tariff, chargers=("ROAMING",))

    diagnosis = diagnose(str(tariff.id), ocpp, empty_gateway, now)

    assert messages(diagnosis, WARNING) == []
    assert "Not the tariff of any EVSE" in messages(diagnosis, INFO)[-1]
    assert "this one is DEFAULT" in messages(diagnosis, INFO)[-1]


def test_tariff_roaming_on_a_roaming_charger_is_its_evse_tariff(
    make_tariff: Callable[..., Tariff],
    make_ocpp: Callable[..., OcppTariffs],
    empty_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff = make_tariff(type="ROAMING")

    diagnosis = diagnose(
        str(tariff.id), make_ocpp(tariff, chargers=("Roaming",)), empty_gateway, now
    )

    assert messages(diagnosis, WARNING)[0].startswith("Holds back 1 location(s)")


def test_tariff_warns_about_chargers_with_two_of_its_kind(
    tariff: Tariff,
    make_ocpp: Callable[..., OcppTariffs],
    in_sync_gateway: GatewayTariffs,
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    ocpp = make_ocpp(tariff, chargers=("PUBLIC",), same_kind=2)

    diagnosis = diagnose(str(tariff.id), ocpp, in_sync_gateway, now)

    assert diagnosis.verdict == OK
    (warning,) = messages(diagnosis, WARNING)
    assert "Charge point CP-0" in warning
    assert "has 2 DEFAULT tariffs linked" in warning


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([{"language": "en", "text": "hi"}], True),
        ([], True),
        ([{"language": "en", "text": None}], False),
        (["hi"], False),
        ({"language": "en"}, False),
    ],
)
def test_tariff_display_text_list(value: Any, expected: bool) -> None:
    assert is_display_text_list(value) is expected


def test_tariff_describe_locations_lists_five_and_counts_the_rest(
    tariff: Tariff,
    make_location: Callable[..., Location],
    make_charge_point: Callable[..., ChargePointV16],
    make_tariff_link: Callable[[ChargePointV16, Tariff], ChargePointTariffLink],
) -> None:
    links = [
        make_tariff_link(
            make_charge_point(location=make_location(name=None if index == 0 else f"L{index}")),
            tariff,
        )
        for index in range(7)
    ]

    description = describe_locations(links)

    assert "(no name)" in description
    assert "(L4)" in description
    assert "(L5)" not in description
    assert description.endswith(" and 2 more")


# --- the queries ---


@pytest.fixture
def saved(
    save: Callable[[str, Model], Model],
    make_tariff: Callable[..., Tariff],
    make_location: Callable[..., Location],
    make_charge_point: Callable[..., ChargePointV16],
    make_tariff_link: Callable[[ChargePointV16, Tariff], ChargePointTariffLink],
) -> dict[str, Any]:
    """In api-ocpp: a tariff linked to chargers of a synced and of an unsynced location.

    The synced location's active charger also carries a second DEFAULT and a ROAMING tariff.
    """
    tariff, second, roaming = (
        make_tariff(),
        make_tariff(type="default"),
        make_tariff(type="ROAMING"),
    )
    synced, unsynced = make_location(name="Synced"), make_location(sync_ocpi=False)
    active = make_charge_point(identity="CP-ACTIVE", location=synced)
    inactive = make_charge_point(identity="CP-INACTIVE", location=synced, is_active=False)
    elsewhere = make_charge_point(identity="CP-UNSYNCED", location=unsynced)
    for row in (tariff, second, roaming, synced, unsynced, active, inactive, elsewhere):
        save("public", row)
    for charge_point, linked in (
        (active, tariff),
        (active, second),
        (active, roaming),
        (inactive, tariff),
        (elsewhere, tariff),
    ):
        save("public", make_tariff_link(charge_point, linked))
    return {"tariff": tariff, "second": second, "active": active, "synced": synced}


@pytest.mark.django_db(databases="__all__")
def test_tariff_read_ocpp_keeps_active_chargers_of_synced_locations(saved: dict[str, Any]) -> None:
    tariff_id = str(saved["tariff"].id)

    ocpp = read_ocpp("public", [tariff_id, "not-a-uuid"])

    assert list(ocpp.tariffs) == [tariff_id]
    assert [link.charge_point.identity for link in ocpp.links] == ["CP-ACTIVE"]
    assert ocpp.linked_types == {saved["active"].id: Counter({"DEFAULT": 2, "ROAMING": 1})}


@pytest.mark.django_db(databases="__all__")
def test_tariff_read_gateway_counts_evses_and_locations(
    make_gateway_tariff: Callable[..., GatewayTariff],
    make_gateway_location: Callable[..., GatewayLocation],
    make_gateway_evse: Callable[..., GatewayEvse],
    now: datetime,
) -> None:
    tariff = make_gateway_tariff("T-1", last_updated=now)
    first, second = make_gateway_location("L-1"), make_gateway_location("L-2")
    make_gateway_evse("FR*SWI*E1", first, tariff=tariff)
    make_gateway_evse("FR*SWI*E2", first, tariff=tariff)
    make_gateway_evse("FR*SWI*E3", second, tariff=tariff)
    make_gateway_evse("FR*SWI*E4", second)

    gateway = read_gateway(["T-1", "T-2"])

    assert gateway.last_updated == {"T-1": now}
    assert gateway.usage == {"T-1": GatewayUsage(evses=3, locations=2)}


@pytest.mark.django_db(databases="__all__")
def test_tariffs_diagnosed_in_the_order_given(
    saved: dict[str, Any],
    make_gateway_tariff: Callable[..., GatewayTariff],
    now: datetime,
    messages: Callable[[Diagnosis, str], list[str]],
) -> None:
    tariff, second = saved["tariff"], saved["second"]
    make_gateway_tariff(str(second.id), last_updated=second.last_updated)

    diagnoses = diagnose_tariffs("public", [str(second.id), "nope", str(tariff.id)], now)

    assert [diagnosis.verdict for diagnosis in diagnoses] == [OK, BLOCKED, NOT_PICKED_UP]
    held_back, two_of_a_kind = messages(diagnoses[2], WARNING)
    assert f"{saved['synced'].id} (Synced)" in held_back
    assert "CP-ACTIVE" in two_of_a_kind

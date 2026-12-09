"""The sync report: what api-ocpp has that api-gateway lacks."""

import uuid
from collections.abc import Callable
from datetime import datetime
from datetime import timedelta
from typing import Any

import pytest
from django.db.models import Model

from services.gateway.models import Location as GatewayLocation
from services.gateway.models import Tariff as GatewayTariff
from services.ocpp.models import ChargePointTariffLink
from services.ocpp.models import ChargePointV16
from services.ocpp.models import Location
from services.ocpp.models import Tariff
from sync.report import LOCATION_COLUMNS
from sync.report import TARIFF_COLUMNS
from sync.report import build_report
from sync.report import compare

pytestmark = pytest.mark.django_db(databases="__all__")


@pytest.fixture
def make_row(now: datetime) -> Callable[..., dict[str, Any]]:
    def factory(**overrides: Any) -> dict[str, Any]:
        values: dict[str, Any] = {"id": uuid.uuid4(), "last_updated": now - timedelta(days=3)}
        return values | overrides

    return factory


@pytest.fixture
def synced_location(
    save: Callable[[str, Model], Model],
    make_location: Callable[..., Location],
    make_charge_point: Callable[..., ChargePointV16],
    make_gateway_location: Callable[..., GatewayLocation],
) -> Location:
    """A location with an active and an inactive charger, already in the gateway."""
    location = make_location(name="Synced")
    save("public", location)
    save("public", make_charge_point(identity="CP-A", location=location))
    save("public", make_charge_point(identity="CP-B", location=location, is_active=False))
    make_gateway_location(str(location.id))
    return location


@pytest.fixture
def missing_location(
    save: Callable[[str, Model], Model],
    make_location: Callable[..., Location],
    make_charge_point: Callable[..., ChargePointV16],
) -> Location:
    """A location the sync should have pushed, absent from the gateway."""
    location = make_location(name="Missing")
    save("public", location)
    save("public", make_charge_point(identity="CP-M", location=location))
    return location


@pytest.fixture
def unsynced_location(
    save: Callable[[str, Model], Model], make_location: Callable[..., Location]
) -> Location:
    """A location the sync skips (sync_ocpi off, no charger), absent from the gateway."""
    location = make_location(name="Private", sync_ocpi=False)
    save("public", location)
    return location


@pytest.fixture
def missing_tariff(
    save: Callable[[str, Model], Model],
    make_tariff: Callable[..., Tariff],
    make_tariff_link: Callable[[ChargePointV16, Tariff], ChargePointTariffLink],
    make_charge_point: Callable[..., ChargePointV16],
) -> Tariff:
    """A tariff linked to an active and an inactive charger, absent from the gateway."""
    tariff = make_tariff(name="In use")
    save("public", tariff)
    for identity, is_active in (("CP-T1", True), ("CP-T2", False)):
        charge_point = make_charge_point(identity=identity, is_active=is_active)
        save("public", charge_point)
        save("public", make_tariff_link(charge_point, tariff))
    return tariff


@pytest.fixture
def unused_tariff(
    save: Callable[[str, Model], Model], make_tariff: Callable[..., Tariff]
) -> Tariff:
    tariff = make_tariff(name="Unused")
    save("public", tariff)
    return tariff


def test_report_compare_lists_rows_the_gateway_lacks(
    make_row: Callable[..., dict[str, Any]], now: datetime
) -> None:
    present, absent = make_row(), make_row()

    result = compare([present, absent], {str(present["id"])}, now, include_pending=False)

    assert result.checked == 2
    assert result.missing == [absent]
    assert result.pending == 0


def test_report_compare_counts_pending_rows_without_listing_them(
    make_row: Callable[..., dict[str, Any]], now: datetime
) -> None:
    changed_today = make_row(last_updated=now - timedelta(hours=1))

    result = compare([changed_today], set(), now, include_pending=False)

    assert result.missing == []
    assert result.pending == 1


def test_report_compare_lists_pending_rows_when_asked(
    make_row: Callable[..., dict[str, Any]], now: datetime
) -> None:
    changed_today = make_row(last_updated=now - timedelta(hours=1))

    result = compare([changed_today], set(), now, include_pending=True)

    assert result.missing == [changed_today]
    assert result.pending == 1


def test_report_compare_never_synced_rows_are_not_pending(
    make_row: Callable[..., dict[str, Any]], now: datetime
) -> None:
    never_updated = make_row(last_updated=None)

    result = compare([never_updated], set(), now, include_pending=False)

    assert result.missing == [never_updated]
    assert result.pending == 0


def test_report_locations_missing_in_gateway(
    synced_location: Location,
    missing_location: Location,
    unsynced_location: Location,
    now: datetime,
) -> None:
    locations = build_report("public", now).locations

    assert locations.checked == 3
    assert {row["id"] for row in locations.missing} == {missing_location.id, unsynced_location.id}
    assert all(tuple(row) == LOCATION_COLUMNS for row in locations.missing)


def test_report_locations_count_their_charge_points(
    synced_location: Location, now: datetime
) -> None:
    GatewayLocation.objects.all().delete()

    (row,) = build_report("public", now).locations.missing

    assert (row["charge_points"], row["active_charge_points"]) == (2, 1)


def test_report_only_syncable_keeps_what_the_sync_pushes(
    synced_location: Location,
    missing_location: Location,
    unsynced_location: Location,
    missing_tariff: Tariff,
    unused_tariff: Tariff,
    now: datetime,
) -> None:
    report = build_report("public", now, only_syncable=True)

    assert report.locations.checked == 2
    assert [row["id"] for row in report.locations.missing] == [missing_location.id]
    assert report.tariffs.checked == 1
    assert [row["id"] for row in report.tariffs.missing] == [missing_tariff.id]


def test_report_tariffs_missing_in_gateway(
    missing_tariff: Tariff,
    unused_tariff: Tariff,
    make_gateway_tariff: Callable[..., GatewayTariff],
    now: datetime,
) -> None:
    make_gateway_tariff(str(unused_tariff.id))

    tariffs = build_report("public", now).tariffs

    assert tariffs.checked == 2
    (row,) = tariffs.missing
    assert row["id"] == missing_tariff.id
    assert row["active_charge_points"] == 1
    assert tuple(row) == TARIFF_COLUMNS


def test_report_reads_the_given_tenant(
    missing_location: Location, tenants: list[str], now: datetime, service_tables: None
) -> None:
    other = next(tenant for tenant in tenants if tenant != "public")

    assert build_report(other, now).locations.checked == 0


def test_report_ignores_gateway_locations_without_an_ocpi_id(
    missing_location: Location,
    make_gateway_location: Callable[..., GatewayLocation],
    now: datetime,
) -> None:
    make_gateway_location(None)

    assert len(build_report("public", now).locations.missing) == 1

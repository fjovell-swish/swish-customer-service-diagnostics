"""seed_fake_data: fills the local tenants, again and again, and never a real api-ocpp."""

from collections.abc import Callable
from collections.abc import Iterator
from datetime import datetime
from datetime import timedelta
from io import StringIO
from types import SimpleNamespace

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.utils import timezone

from config.roles import DATA
from config.roles import SUPPORT
from config.roles import user_roles
from diagnostics.checks import run_checks
from diagnostics.snapshot import collect
from diagnostics.snapshot import find_chargers
from diagnostics.snapshot import ocpp_alias
from diagnostics.workflow import EARLIER_LOOKBACK
from diagnostics.workflow import Situation
from diagnostics.workflow import diagnose
from diagnostics.workflow import next_question
from services.gateway.models import Evse
from services.gireve.models import CPOLocation
from services.gireve.models import CPOToken
from services.ocpp.management.commands import seed_fake_data
from services.ocpp.models import ChargePointV16
from services.ocpp.models import Location
from services.ocpp.models import Tariff
from sync.common import BLOCKED
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import Diagnosis
from sync.gireve import diagnose_gireve_locations
from sync.locations import diagnose_locations
from sync.report import build_report
from sync.tariffs import diagnose_tariffs

# The command recreates tables, which SQLite can't do inside a test's transaction.
pytestmark = [
    pytest.mark.django_db(databases="__all__", transaction=True),
    pytest.mark.usefixtures("ocpp_tables"),
]


@pytest.fixture
def local_tenants(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Seeding allowed whatever the backend (CI's Postgres too); empty tables afterwards."""
    monkeypatch.setattr(seed_fake_data, "is_local", lambda connection: True)
    yield
    for tenant in settings.OCPP_TENANTS:
        seed_fake_data.Command().reset_tables(connections[ocpp_alias(tenant)], "ocpp")


@pytest.fixture
def seed(local_tenants: None) -> str:
    out = StringIO()
    call_command("seed_fake_data", stdout=out)
    return out.getvalue()


def test_seed_fake_data_fills_every_tenant(seed: str, tenants: list[str]) -> None:
    counts = [ChargePointV16.objects.using(ocpp_alias(t)).count() for t in tenants]

    assert counts == [23, 2]
    assert f"{ocpp_alias(tenants[0])}: 23 fake chargers" in seed


@pytest.mark.parametrize(
    ("username", "roles"),
    [("support", {SUPPORT}), ("data", {DATA}), ("admin", {DATA, SUPPORT})],
)
def test_seed_fake_data_creates_a_user_per_way_in(
    seed: str, username: str, roles: set[str]
) -> None:
    user = User.objects.get(username=username)

    assert user.check_password(username) and user.is_staff
    assert user_roles(user) == roles
    assert f"Created the user {username} / {username}" in seed


def test_seed_fake_data_runs_again(seed: str, tenants: list[str]) -> None:
    out = StringIO()

    call_command("seed_fake_data", stdout=out)

    assert ChargePointV16.objects.using(ocpp_alias(tenants[0])).count() == 23
    assert "Created the user" not in out.getvalue()


@pytest.mark.parametrize(
    ("identity", "finding"),
    [
        ("SEED-OK-01", None),
        ("SEED-OFFLINE-01", "Charger offline"),
        ("SEED-SILENT-01", "Connected but silent"),
        ("SEED-FLAKY-01", "Unstable connection"),
        ("SEED-FAULT-01", "Connector 1 faulted: ground_failure"),
        ("SEED-BADGE-01", "Badge BADGE-PRIVATE refused: PRIVATE_CHARGER"),
        ("SEED-CAR-01", "Connector 1: the car isn't taking power"),
        ("SEED-STUCK-01", "still open after 3 days"),
        ("SEED-INACTIVE-01", "Charger not activated"),
        ("SEED-OFFSERVICE-01", "Charger set to inoperative"),
        ("SEED-FIRMWARE-01", "Last firmware update download_failed"),
        ("SEED-NOCONN-01", "No connectors known"),
        ("SEED-SIGNAL-01", "Connector 1 reports weak_signal"),
        ("SEED-FAILED-01", "failed"),
        ("SEED-UPDATING-01", "Firmware update in progress (downloading)"),
        ("SEED-LASTWEEK-01", None),
        ("SEED-NETWORK-01", None),
        ("SEED-TENANT-01", "Badge BADGE-EMSP refused: EMSP_REJECTION"),
        ("SEED-TENANT-02", "the charger is holding back power"),
    ],
)
def test_seed_fake_data_each_charger_shows_its_problem(
    seed: str, identity: str, finding: str | None
) -> None:
    [match] = find_chargers(identity)
    now = timezone.now()

    titles = [f.title for f in run_checks(collect(match.tenant, match.charge_point, now), now)]

    if finding is None:
        assert titles == ["Online"]
    else:
        assert any(finding in title for title in titles), titles


def test_seed_fake_data_last_week_shows_before_today(seed: str) -> None:
    [match] = find_chargers("SEED-LASTWEEK-01")
    now = timezone.now()
    snapshot = collect(match.tenant, match.charge_point, now, EARLIER_LOOKBACK)

    titles = [f.title for f in run_checks(snapshot, now)]

    assert "Badge BADGE-BLOCKED refused: RFID_NOT_ACCEPTED" in titles
    assert any("ended with no energy" in title for title in titles), titles


def test_seed_fake_data_network_drops_fool_the_rules(seed: str) -> None:
    """The demo of Claude's assessment: the rules blame the car, the data the network."""
    [match] = find_chargers("SEED-NETWORK-01")
    now = timezone.now()
    snapshot = collect(match.tenant, match.charge_point, now)
    answers = {"when": "now", "symptom": "stops", "start": "swish_app", "other_chargers": "yes"}
    situation = Situation(snapshot, run_checks(snapshot, now), answers, now)

    assert next_question(situation) is None
    assert diagnose(situation).likely_cause == "The last session was stopped (ev_disconnected)"
    for transaction in snapshot.transactions:
        drop = min(abs(i.started_at - transaction.ended_at) for i in snapshot.incidents)
        assert drop < timedelta(minutes=1)


def test_seed_fake_data_refuses_a_real_api_ocpp(
    monkeypatch: pytest.MonkeyPatch, tenants: list[str]
) -> None:
    monkeypatch.setattr(seed_fake_data, "is_local", lambda connection: False)

    with pytest.raises(CommandError, match="Refusing to write"):
        call_command("seed_fake_data", stdout=StringIO())

    assert ChargePointV16.objects.using(ocpp_alias(tenants[0])).count() == 0


@pytest.fixture
def seeded_services(seed: str) -> Iterator[str]:
    """The seed, with api-gateway's and api-gireve's tables emptied afterwards."""
    yield seed
    for service in settings.SERVICE_DATABASES:
        seed_fake_data.Command().reset_tables(connections[service], service)


def test_seed_fake_data_fills_local_gateway_and_gireve(seeded_services: str) -> None:
    assert Evse.objects.count() == 3
    assert CPOLocation.objects.count() == 2
    assert CPOToken.objects.count() == 0
    assert "gateway: the sync diagnostics' fake locations and tariffs" in seeded_services
    assert "gireve: the sync diagnostics' fake locations and tariffs" in seeded_services


def test_seed_fake_data_sync_report_lists_what_the_gateway_lacks(
    seeded_services: str, tenants: list[str]
) -> None:
    report = build_report(tenants[0], timezone.now())

    assert (report.locations.checked, report.locations.pending) == (7, 1)
    assert sorted(row["name"] for row in report.locations.missing) == [
        "Sync: charger moved here from another location",
        "Sync: its tariff is not in the gateway",
        "Sync: never picked up",
        "Sync: sync_ocpi off",
    ]
    assert sorted(row["name"] for row in report.tariffs.missing) == [
        "Sync: never reached the gateway",
        "Sync: no elements, can't be serialized",
    ]


@pytest.mark.parametrize(
    ("diagnose_all", "model", "verdicts"),
    [
        (
            diagnose_locations,
            Location,
            {
                "Sync: in the gateway": OK,
                "Sync: never picked up": NOT_PICKED_UP,
                "Sync: its tariff is not in the gateway": BLOCKED,
                "Sync: sync_ocpi off": BLOCKED,
                "Sync: charger moved here from another location": BLOCKED,
                "Sync: connector added after the last sync": OUT_OF_DATE,
                "Sync: edited today": NOT_PICKED_UP,
            },
        ),
        (
            diagnose_tariffs,
            Tariff,
            {
                "Sync: in the gateway": OK,
                "Sync: never reached the gateway": NOT_PICKED_UP,
                "Sync: edited since its last sync": OUT_OF_DATE,
                "Sync: no elements, can't be serialized": BLOCKED,
            },
        ),
    ],
)
def test_seed_fake_data_sync_shows_every_verdict(
    seeded_services: str,
    tenants: list[str],
    diagnose_all: Callable[[str, list[str], datetime], list[Diagnosis]],
    model: type[Location] | type[Tariff],
    verdicts: dict[str, str],
) -> None:
    ids = [
        str(id_)
        for id_ in model.objects.using(ocpp_alias(tenants[0])).values_list("id", flat=True)
    ]

    diagnoses = diagnose_all(tenants[0], ids, timezone.now())

    assert {diagnosis.name: diagnosis.verdict for diagnosis in diagnoses} == verdicts


def test_seed_fake_data_gireve_serves_a_good_and_a_broken_location(seeded_services: str) -> None:
    verdicts = {diagnosis.name: diagnosis.verdict for diagnosis in diagnose_gireve_locations(None)}

    assert verdicts == {
        "Sync: in the gateway": OK,
        "Sync: coordinates as typed, country in alpha-2": BLOCKED,
    }


def test_seed_fake_data_leaves_a_real_gateway_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        seed_fake_data, "is_local", lambda connection: connection.alias != "gateway"
    )
    out = StringIO()

    call_command("seed_fake_data", stdout=out)

    assert "gateway:" not in out.getvalue()
    assert "gireve: the sync diagnostics' fake locations and tariffs" in out.getvalue()
    for tenant in settings.OCPP_TENANTS:
        seed_fake_data.Command().reset_tables(connections[ocpp_alias(tenant)], "ocpp")


@pytest.mark.parametrize(("vendor", "local"), [("sqlite", True), ("postgresql", False)])
def test_is_local_only_for_sqlite(vendor: str, local: bool) -> None:
    connection = SimpleNamespace(vendor=vendor)

    assert seed_fake_data.is_local(connection) is local  # type: ignore[arg-type]


def test_seed_fake_data_creates_missing_tables(local_tenants: None, tenants: list[str]) -> None:
    """The first run on a fresh local SQLite file: api-ocpp's tables don't exist yet."""
    connection = connections[ocpp_alias(tenants[0])]
    with connection.schema_editor() as editor:
        editor.delete_model(ChargePointV16)

    call_command("seed_fake_data", stdout=StringIO())

    assert ChargePointV16.objects.using(ocpp_alias(tenants[0])).count() == 23

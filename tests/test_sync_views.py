"""The sync diagnostics' pages (/admin/sync/): the report and the three diagnoses."""

from collections.abc import Callable
from http import HTTPStatus

import pytest
from django.db.models import Model
from django.test import Client
from django.urls import reverse

from config.roles import DATA
from config.roles import SUPPORT
from services.gateway.models import Tariff as GatewayTariff
from services.gireve.models import CPOLocation
from services.gireve.models import CPOTariff
from services.ocpp.models import ChargePointV16
from services.ocpp.models import Location
from services.ocpp.models import Tariff
from sync import views
from sync.common import NOT_PICKED_UP
from sync.common import OK

pytestmark = [
    pytest.mark.django_db(databases="__all__"),
    pytest.mark.usefixtures("ocpp_tables", "service_tables"),
]


@pytest.fixture
def data_client(make_client: Callable[..., Client]) -> Client:
    return make_client(DATA)


@pytest.fixture
def report_url() -> str:
    return reverse("sync-report")


@pytest.fixture
def diagnosis_url() -> Callable[[str], str]:
    def url(kind: str) -> str:
        return reverse("sync-diagnosis", args=[kind])

    return url


@pytest.fixture
def without_databases(monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment without api-gateway's and api-gireve's databases."""
    monkeypatch.setattr(views, "configured", lambda service: False)


@pytest.fixture
def missing_location(
    save: Callable[[str, Model], Model],
    make_location: Callable[..., Location],
    make_charge_point: Callable[..., ChargePointV16],
) -> Location:
    location = make_location(name="Parking Sud")
    save("public", location)
    save("public", make_charge_point(location=location))
    return location


@pytest.fixture
def synced_tariff(
    save: Callable[[str, Model], Model],
    make_tariff: Callable[..., Tariff],
    make_gateway_tariff: Callable[..., GatewayTariff],
) -> Tariff:
    tariff = make_tariff(name="Night rate")
    save("public", tariff)
    make_gateway_tariff(str(tariff.id), last_updated=tariff.last_updated)
    return tariff


@pytest.fixture
def served_location(
    make_cpo_location: Callable[..., CPOLocation], make_cpo_tariff: Callable[..., CPOTariff]
) -> CPOLocation:
    make_cpo_tariff("TARIFF-1")
    location = make_cpo_location(name="On Gireve")
    location.save(force_insert=True)
    return location


@pytest.mark.parametrize("kind", [None, "tariffs", "locations", "gireve"])
def test_sync_pages_need_the_data_role(
    make_client: Callable[..., Client],
    report_url: str,
    diagnosis_url: Callable[[str], str],
    kind: str | None,
) -> None:
    url = diagnosis_url(kind) if kind else report_url

    assert make_client(SUPPORT).get(url).status_code == HTTPStatus.FORBIDDEN


def test_sync_pages_need_a_sign_in(report_url: str) -> None:
    assert Client().get(report_url).status_code == HTTPStatus.FOUND


def test_sync_linked_from_the_admin_home_and_header(data_client: Client, report_url: str) -> None:
    content = data_client.get(reverse("admin:index")).content.decode()

    assert content.count(f'href="{report_url}"') == 2


def test_sync_report_lists_what_is_missing_with_its_diagnosis_link(
    data_client: Client,
    report_url: str,
    diagnosis_url: Callable[[str], str],
    missing_location: Location,
    synced_tariff: Tariff,
) -> None:
    response = data_client.get(report_url)

    content = response.content.decode()
    assert response.status_code == HTTPStatus.OK
    assert "Parking Sud" in content
    assert f'href="{diagnosis_url("locations")}?ids={missing_location.id}"' in content
    assert "Night rate" not in content
    assert "Diagnose all 1" in content
    locations, tariffs = response.context["entities"]
    assert (locations[2].checked, len(locations[2].missing)) == (1, 1)
    assert (tariffs[2].checked, len(tariffs[2].missing)) == (1, 0)


def test_sync_report_options_come_from_the_query(
    data_client: Client, report_url: str, missing_location: Location
) -> None:
    response = data_client.get(report_url, {"only_syncable": "on", "include_pending": "on"})

    assert response.context["only_syncable"] is True
    assert response.context["include_pending"] is True
    assert b"Only locations with sync_ocpi and an active charge point" in response.content


def test_sync_report_reads_the_tenant_of_the_header(
    data_client: Client, report_url: str, missing_location: Location, tenants: list[str]
) -> None:
    other = next(tenant for tenant in tenants if tenant != "public")
    data_client.post(reverse("switch-tenant"), {"tenant": other})

    response = data_client.get(report_url)

    assert response.context["tenant"] == other
    assert response.context["entities"][0][2].checked == 0


def test_sync_report_without_the_gateway_database(
    data_client: Client, report_url: str, without_databases: None
) -> None:
    response = data_client.get(report_url)

    assert response.status_code == HTTPStatus.OK
    assert b"has no api-gateway database" in response.content
    assert "entities" not in response.context


def test_sync_diagnosis_unknown_kind_is_not_found(
    data_client: Client, diagnosis_url: Callable[[str], str]
) -> None:
    assert data_client.get(diagnosis_url("sessions")).status_code == HTTPStatus.NOT_FOUND


@pytest.mark.parametrize("kind", ["tariffs", "locations", "gireve"])
def test_sync_diagnosis_without_ids_only_asks_for_them(
    data_client: Client, diagnosis_url: Callable[[str], str], kind: str
) -> None:
    response = data_client.get(diagnosis_url(kind))

    assert response.status_code == HTTPStatus.OK
    assert response.context["asked"] is False
    assert b"<textarea" in response.content
    assert b'class="sync-table"' not in response.content


def test_sync_diagnosis_of_a_location_from_its_link(
    data_client: Client, diagnosis_url: Callable[[str], str], missing_location: Location
) -> None:
    response = data_client.get(diagnosis_url("locations"), {"ids": str(missing_location.id)})

    (diagnosis,) = response.context["diagnoses"]
    assert diagnosis.verdict == NOT_PICKED_UP
    assert response.context["counts"] == [(NOT_PICKED_UP, 1)]
    content = response.content.decode()
    assert "badge-not-picked-up" in content
    assert "Parking Sud" in content
    assert "of the tenant <strong>public</strong>" in content


def test_sync_diagnosis_of_tariffs_posted_as_a_list(
    data_client: Client, diagnosis_url: Callable[[str], str], synced_tariff: Tariff
) -> None:
    response = data_client.post(
        diagnosis_url("tariffs"), {"ids": f"{synced_tariff.id}  # Night rate\nnope"}
    )

    assert [diagnosis.verdict for diagnosis in response.context["diagnoses"]] == [OK, "BLOCKED"]
    assert response.context["ids"] == f"{synced_tariff.id}\nnope"
    assert b"2 diagnoses" in response.content


def test_sync_diagnosis_of_gireve_locations_by_id(
    data_client: Client, diagnosis_url: Callable[[str], str], served_location: CPOLocation
) -> None:
    response = data_client.get(diagnosis_url("gireve"), {"ids": served_location.record_id})

    (diagnosis,) = response.context["diagnoses"]
    assert (diagnosis.name, diagnosis.verdict) == ("On Gireve", OK)
    assert b"1 diagnosis " in response.content
    assert b"of the tenant" not in response.content


def test_sync_diagnosis_of_every_gireve_location_with_problems(
    data_client: Client, diagnosis_url: Callable[[str], str], served_location: CPOLocation
) -> None:
    response = data_client.post(diagnosis_url("gireve"), {"all": "on", "only_problems": "on"})

    assert response.context["asked"] is True
    assert response.context["diagnoses"] == []
    assert b"0 diagnoses" in response.content


def test_sync_diagnosis_all_is_only_for_gireve(
    data_client: Client, diagnosis_url: Callable[[str], str], synced_tariff: Tariff
) -> None:
    response = data_client.get(diagnosis_url("tariffs"), {"all": "on"})

    assert response.context["asked"] is False
    assert response.context["diagnoses"] == []


@pytest.mark.parametrize(("kind", "service"), [("locations", "gateway"), ("gireve", "gireve")])
def test_sync_diagnosis_without_its_database(
    data_client: Client,
    diagnosis_url: Callable[[str], str],
    without_databases: None,
    kind: str,
    service: str,
) -> None:
    response = data_client.get(diagnosis_url(kind), {"ids": "a-location", "all": "on"})

    assert response.status_code == HTTPStatus.OK
    assert f"has no api-{service} database".encode() in response.content
    assert response.context["diagnoses"] == []

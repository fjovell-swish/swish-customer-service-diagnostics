"""
Fill the LOCAL api-ocpp databases with fake chargers to try the workflow on, one per problem the
diagnosis knows about (offline, faulted, refused badge, car not charging, ...).

    python manage.py migrate
    python manage.py seed_fake_data
    python manage.py runserver        # sign in (below), search "SEED"

It also creates a local user per way in (password = username): `support` (customer service:
diagnostics and cases), `data` (query the data: the tables and deployments) and `admin` (both,
and the admin's users).

It (re)creates api-ocpp's tables from the generated models in every tenant's local SQLite file, so
it can run again at any time, and does the same for the local api-gateway and api-gireve SQLite
files; a real one (GATEWAY_/GIREVE_DATABASE_URL) is left alone. The first tenant, the gateway and
api-gireve also get locations and tariffs in every state the sync diagnostics (sync/) tell apart:
see /admin/sync/ as `data`.
It refuses anything but SQLite: this app must never write to a real api-ocpp (with
OCPP_DATABASE_URL set, the tenants are a real, read-only Postgres).
"""

import uuid
from datetime import datetime
from datetime import timedelta
from typing import Any
from typing import NamedTuple

from django.apps import apps
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Model
from django.utils import timezone

from config.roles import DATA
from config.roles import SUPPORT
from config.roles import set_roles
from services.gateway.models import Client as GatewayClient
from services.gateway.models import Evse as GatewayEvse
from services.gateway.models import Location as GatewayLocation
from services.gateway.models import Tariff as GatewayTariff
from services.gireve.models import CPOLocation
from services.gireve.models import CPOTariff
from services.ocpp.models import ChargePointTariffLink
from services.ocpp.models import ChargePointV16
from services.ocpp.models import ConnectorV16
from services.ocpp.models import FirmwareV16
from services.ocpp.models import Incident
from services.ocpp.models import Location
from services.ocpp.models import Maintenance
from services.ocpp.models import RejectedRfid
from services.ocpp.models import Tariff
from services.ocpp.models import TransactionV16
from sync.common import EVSE_ID_PREFIX
from sync.common import GATEWAY
from sync.common import GIREVE

# Local users, one per way in (config/roles.py): username (= password) -> roles; None: superuser.
USERS: dict[str, set[str] | None] = {"support": {SUPPORT}, "data": {DATA}, "admin": None}
# A finished session's energy, in Wh: enough not to look like "no energy".
NORMAL_SESSION_WH = 18_000.0
FLAPPING_DISCONNECTS = 6
# When the sync diagnostics' locations and tariffs were last edited, unless a scenario says so.
SYNCED_AGO = timedelta(days=5)
SYNC_COORDINATES = {"latitude": "48.856600", "longitude": "2.352200"}


class SyncSeed(NamedTuple):
    """The first tenant's locations and tariffs for the sync diagnostics, by what they show."""

    locations: dict[str, Location]
    tariffs: dict[str, Tariff]


def is_local(connection: BaseDatabaseWrapper) -> bool:
    return connection.vendor == "sqlite"


class Seeder:
    """Writes one tenant's fake chargers. Times are relative to `now`, so the data looks fresh."""

    def __init__(self, alias: str, now: datetime) -> None:
        self.alias = alias
        self.now = now
        self.transaction_id = 0

    def ago(self, **delta: float) -> datetime:
        return self.now - timedelta(**delta)

    def save[M: Model](self, instance: M) -> M:
        instance.save(using=self.alias, force_insert=True)
        return instance

    def charge_point(self, identity: str, name: str, **fields: Any) -> ChargePointV16:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "identity": identity,
            "charger_name": name,
            "customer_name": "Fake Parkings Inc.",
            "address": "1 Rue de l'Exemple",
            "postal_code": "75001",
            "city": "Paris",
            "vendor": "FakeVendor",
            "model": "FV-22",
            "serial_number": f"SN-{identity}",
            "firmware_version": "2.4.1",
            "iccid": "8933000000000000001",
            "charger_type": "PUBLIC",
            "ocpp_version": "OcppV16",
            "is_active": True,
            "connected": True,
            "last_heartbeat": self.ago(seconds=20),
            "availability": "operative",
            "status": "available",
            "super_charger": False,
            "is_plug_and_charge": False,
            "is_double_authentication": False,
            "availability_rating_enabled": False,
            "created_at": self.ago(days=200),
        }
        return self.save(ChargePointV16(**(values | fields)))

    def connector(self, charge_point: ChargePointV16, index: int, **fields: Any) -> ConnectorV16:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "charge_point": charge_point,
            "index": index,
            "status": "available",
            "error_code": "no_error",
            "availability": "operative",
            "connected": True,
            "connector_type": "IEC_62196_T2",
            "power_type": "AC_3_PHASE",
            "updated_at": self.ago(minutes=5),
        }
        return self.save(ConnectorV16(**(values | fields)))

    def transaction(self, connector: ConnectorV16, **fields: Any) -> TransactionV16:
        self.transaction_id += 1
        started = fields.pop("started_at", self.ago(hours=3))
        values: dict[str, Any] = {
            "id": self.transaction_id,
            "uid": uuid.uuid4(),
            "connector": connector,
            "connector_index": connector.index,
            "timestamp": started.isoformat(),
            "work_place": "PUBLIC",
            "status": "FINISHED",
            "id_tag": "BADGE-OK",
            "created_at": started,
            "started_at": started,
            "ended_at": started + timedelta(hours=1),
            "energy_delivered": NORMAL_SESSION_WH,
            "reason": "local",
        }
        return self.save(TransactionV16(**(values | fields)))

    def disconnected(self, charge_point: ChargePointV16, at: datetime) -> None:
        self.save(
            Incident(
                id=uuid.uuid4(),
                identity=charge_point.identity,
                event="disconnected",
                started_at=at,
            )
        )

    def refused(self, charge_point: ChargePointV16, badge: str, kind: str, **fields: Any) -> None:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "identity": charge_point.identity,
            "id_token": badge,
            "reason_kind": kind,
            "created_at": self.ago(minutes=40),
        }
        self.save(RejectedRfid(**(values | fields)))

    def location(self, name: str, **fields: Any) -> Location:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "name": name,
            "address": "1 Rue de l'Exemple",
            "postal_code": "75001",
            "city": "Paris",
            "country": "FRA",
            "location_type": "PARKING_LOT",
            "coordinates": SYNC_COORDINATES,
            "charger_type": "PUBLIC",
            "work_place": "PUBLIC",
            "client": "Fake Parkings Inc.",
            "sync_ocpi": True,
            "created_at": self.ago(days=200),
            "last_updated": self.now - SYNCED_AGO,
        }
        return self.save(Location(**(values | fields)))

    def tariff(self, name: str, **fields: Any) -> Tariff:
        values: dict[str, Any] = {
            "id": uuid.uuid4(),
            "name": name,
            "currency": "EUR",
            "customer": "Fake Parkings Inc.",
            "type": "DEFAULT",
            "elements": [{"price_components": [{"type": "ENERGY", "price": 0.35}]}],
            "tariff_alt_text": [{"language": "en", "text": "0.35 EUR/kWh"}],
            "created_at": self.ago(days=200),
            "last_updated": self.now - SYNCED_AGO,
        }
        return self.save(Tariff(**(values | fields)))

    def site(self, location: Location, identity: str, evse_id: int, tariff: Tariff) -> None:
        """A synced location's charger: one connector, one tariff, nothing changed lately."""
        charge_point = self.charge_point(identity, location.name, location=location)
        self.connector(
            charge_point,
            1,
            evse_id=evse_id,
            format="SOCKET",
            created_at=self.ago(days=200),
            updated_at=self.ago(days=20),
        )
        self.save(ChargePointTariffLink(charge_point=charge_point, tariff=tariff))

    def seed_sync(self) -> SyncSeed:
        """Locations and tariffs for /admin/sync/: one per verdict and common cause."""
        tariffs = {
            "in_sync": self.tariff("Sync: in the gateway"),
            "never_synced": self.tariff("Sync: never reached the gateway"),
            "edited": self.tariff(
                "Sync: edited since its last sync", last_updated=self.ago(days=2)
            ),
            "no_elements": self.tariff("Sync: no elements, can't be serialized", elements=None),
        }
        locations = {
            "in_sync": self.location("Sync: in the gateway"),
            "never_synced": self.location("Sync: never picked up"),
            "missing_tariff": self.location("Sync: its tariff is not in the gateway"),
            "private": self.location("Sync: sync_ocpi off", sync_ocpi=False),
            "moved_charger": self.location("Sync: charger moved here from another location"),
            "added_connector": self.location("Sync: connector added after the last sync"),
            "edited_today": self.location("Sync: edited today", last_updated=self.ago(hours=1)),
        }
        self.site(locations["in_sync"], "SYNC-OK-01", 9001, tariffs["in_sync"])
        self.site(locations["never_synced"], "SYNC-NEW-01", 9002, tariffs["in_sync"])
        self.site(locations["missing_tariff"], "SYNC-TARIFF-01", 9003, tariffs["never_synced"])
        self.site(locations["moved_charger"], "SYNC-MOVED-01", 9005, tariffs["in_sync"])
        self.site(locations["added_connector"], "SYNC-ADDED-01", 9006, tariffs["edited"])
        self.site(locations["edited_today"], "SYNC-TODAY-01", 9007, tariffs["in_sync"])
        added_to = ChargePointV16.objects.using(self.alias).get(identity="SYNC-ADDED-01")
        added = {"created_at": self.ago(days=1), "updated_at": self.ago(days=1)}
        self.connector(added_to, 2, evse_id=9016, format="SOCKET", **added)
        return SyncSeed(locations, tariffs)

    def seed_public(self) -> None:
        healthy = self.charge_point("SEED-OK-01", "Healthy charger")
        connector = self.connector(healthy, 1)
        self.connector(healthy, 2, status="charging")
        self.transaction(connector)

        offline = self.charge_point(
            "SEED-OFFLINE-01", "Offline charger", connected=False, last_heartbeat=self.ago(hours=3)
        )
        self.connector(offline, 1)
        self.disconnected(offline, self.ago(hours=3))

        silent = self.charge_point(
            "SEED-SILENT-01", "Connected but silent", last_heartbeat=self.ago(minutes=30)
        )
        self.connector(silent, 1)

        flaky = self.charge_point("SEED-FLAKY-01", "Unstable connection")
        self.connector(flaky, 1)
        for hours in range(FLAPPING_DISCONNECTS):
            self.disconnected(flaky, self.ago(hours=hours * 3 + 1))

        faulted = self.charge_point("SEED-FAULT-01", "Faulted connector", status="faulted")
        self.connector(faulted, 1, status="faulted", error_code="ground_failure")
        self.connector(faulted, 2)

        badges = self.charge_point("SEED-BADGE-01", "Refused badges", charger_type="PRIVATE")
        self.connector(badges, 1, status="preparing", updated_at=self.ago(minutes=40))
        self.refused(badges, "BADGE-PRIVATE", "PRIVATE_CHARGER")
        self.refused(badges, "BADGE-UNKNOWN", "RFID_DOES_NOT_EXIST", created_at=self.ago(hours=2))

        car = self.charge_point("SEED-CAR-01", "Car not taking power")
        connector = self.connector(
            car, 1, status="suspended_ev", last_suspended_ev=self.ago(minutes=30)
        )
        self.transaction(
            connector,
            status="PENDING",
            started_at=self.ago(minutes=30),
            ended_at=None,
            energy_delivered=None,
            reason=None,
        )

        stuck = self.charge_point("SEED-STUCK-01", "Session open for days")
        connector = self.connector(stuck, 1, status="finishing")
        self.transaction(
            connector, status="ONGOING", started_at=self.ago(days=3), ended_at=None, reason=None
        )

        self.connector(self.charge_point("SEED-INACTIVE-01", "Not activated", is_active=False), 1)

        out_of_service = self.charge_point(
            "SEED-OFFSERVICE-01", "Out of service", availability="inoperative"
        )
        self.connector(out_of_service, 1, status="unavailable", availability="inoperative")

        firmware = self.charge_point("SEED-FIRMWARE-01", "Failed firmware update")
        self.connector(firmware, 1)
        self.save(
            FirmwareV16(
                id=uuid.uuid4(),
                charge_point=firmware,
                status="download_failed",
                firmware_version="2.5.0",
                error="HTTP 404 on the firmware URL",
                created_at=self.ago(hours=5),
                updated_at=self.ago(hours=4),
            )
        )

        # Booted, but never sent a StatusNotification: api-ocpp has no connector for it.
        self.charge_point("SEED-NOCONN-01", "No connectors reported")

        signal = self.charge_point("SEED-SIGNAL-01", "Weak network signal")
        self.connector(signal, 1, error_code="weak_signal")

        failed = self.charge_point("SEED-FAILED-01", "Failed session")
        connector = self.connector(failed, 1)
        self.transaction(
            connector,
            status="FAILED",
            started_at=self.ago(minutes=50),
            ended_at=None,
            energy_delivered=None,
            reason=None,
        )

        updating = self.charge_point("SEED-UPDATING-01", "Firmware update in progress")
        self.connector(updating, 1, status="unavailable")
        self.save(
            FirmwareV16(
                id=uuid.uuid4(),
                charge_point=updating,
                status="downloading",
                firmware_version="2.5.0",
                created_at=self.ago(minutes=10),
                updated_at=self.ago(minutes=8),
            )
        )

        # Healthy today: the problems only show when the rep answers "Before today" (7 days).
        last_week = self.charge_point("SEED-LASTWEEK-01", "Problems before today only")
        connector = self.connector(last_week, 1)
        self.refused(last_week, "BADGE-BLOCKED", "RFID_NOT_ACCEPTED", created_at=self.ago(days=3))
        self.transaction(
            connector,
            started_at=self.ago(days=2),
            energy_delivered=40.0,
            reason="ev_disconnected",
        )

        self.seed_network_drops()

    def seed_network_drops(self) -> None:
        """For Claude's assessment: the rules' first match is wrong, the raw data tells why.

        Each of today's sessions ended "ev_disconnected" within a minute of the charger dropping
        off the network, with energy still flowing. Answered "stops early" / Swish app / charges
        elsewhere, the rules blame the car being unplugged; the timestamps point at the network.
        Fewer disconnections than the checks call unstable, so no check flags them either.
        """
        charge_point = self.charge_point("SEED-NETWORK-01", "Stops when the network drops")
        connector = self.connector(charge_point, 1)
        for hours, energy in [(2, 6_400.0), (7, 3_100.0), (13, 9_800.0)]:
            started = self.ago(hours=hours + 1)
            ended = self.ago(hours=hours)
            self.transaction(
                connector,
                started_at=started,
                ended_at=ended,
                energy_delivered=energy,
                reason="ev_disconnected",
            )
            self.disconnected(charge_point, ended - timedelta(seconds=40))

    def seed_other_tenant(self) -> None:
        # Searching "SEED" also finds these: support doesn't need to know the tenant.
        broken = self.charge_point(
            "SEED-TENANT-01",
            "Other tenant: offline and faulted",
            connected=False,
            status="faulted",
            last_heartbeat=self.ago(hours=6),
        )
        self.connector(broken, 1, status="faulted", error_code="over_current_failure")
        self.disconnected(broken, self.ago(hours=6))
        self.refused(broken, "BADGE-EMSP", "EMSP_REJECTION", reason="Token blocked by its eMSP")
        self.save(
            Maintenance(
                id=uuid.uuid4(),
                identity=broken.identity,
                maintainer="Fake Technician",
                reason="Replaced the residual-current device",
                maintenance_at=self.ago(hours=20),
            )
        )

        stops = self.charge_point("SEED-TENANT-02", "Other tenant: power held back, stops early")
        connector = self.connector(stops, 1, status="suspended_evse")
        self.transaction(connector, energy_delivered=50.0, reason="power_loss")


def seed_gateway(sync: SyncSeed, now: datetime) -> None:
    """api-gateway's copy: what the sync diagnostics compare the first tenant with."""
    timestamps = {"created_at": now, "updated_at": now}
    client = GatewayClient.objects.create(id_db=uuid.uuid4(), name="Fake Parkings", **timestamps)

    def location(key: str, updated_at: datetime = now) -> GatewayLocation:
        return GatewayLocation.objects.create(
            id_db=uuid.uuid4(),
            record_id=str(sync.locations[key].id),
            name=sync.locations[key].name,
            client=client,
            created_at=now,
            updated_at=updated_at,
        )

    def tariff(key: str, last_updated: datetime) -> GatewayTariff:
        return GatewayTariff.objects.create(
            id_db=uuid.uuid4(),
            record_id=str(sync.tariffs[key].id),
            currency="EUR",
            last_updated=last_updated,
            **timestamps,
        )

    def evse(evse_id: int, at: GatewayLocation, carrying: GatewayTariff) -> None:
        GatewayEvse.objects.create(
            id_db=uuid.uuid4(),
            evse_id=f"{EVSE_ID_PREFIX}{evse_id}",
            uid=str(evse_id),
            status="AVAILABLE",
            location=at,
            tariff=carrying,
            **timestamps,
        )

    # The same instant as api-ocpp's copy: that is what "in sync" means for a tariff.
    in_sync = tariff("in_sync", now - SYNCED_AGO)
    edited = tariff("edited", now - timedelta(days=30))
    synced = location("in_sync")
    evse(9001, synced, in_sync)
    # The moved charger's EVSE is still under its old location here.
    evse(9005, synced, in_sync)
    evse(9006, location("added_connector", now - timedelta(days=10)), edited)


def seed_gireve(sync: SyncSeed, now: datetime) -> None:
    """What api-gireve serves Gireve: one location that is fine and one that breaks OCPI."""
    timestamps = {"created_at": now, "updated_at": now}
    tariff_id = str(sync.tariffs["in_sync"].id)
    CPOTariff.objects.create(
        id_db=uuid.uuid4(), record_id=tariff_id, currency="EUR", last_updated=now, **timestamps
    )

    def location(key: str, evse_id: int, **fields: Any) -> None:
        last_updated = now.isoformat()
        connector = {
            "id": "1",
            "standard": "IEC_62196_T2",
            "format": "SOCKET",
            "power_type": "AC_3_PHASE",
            "voltage": 230,
            "amperage": 32,
            "tariff_id": tariff_id,
            "last_updated": last_updated,
        }
        values: dict[str, Any] = {
            "id_db": uuid.uuid4(),
            "record_id": str(sync.locations[key].id),
            "name": sync.locations[key].name,
            "type": "PARKING_LOT",
            "address": "1 Rue de l'Exemple",
            "city": "Paris",
            "postal_code": "75001",
            "country": "FRA",
            "coordinates": SYNC_COORDINATES,
            "evses": [
                {
                    "uid": str(evse_id),
                    "evse_id": f"{EVSE_ID_PREFIX}{evse_id}",
                    "status": "AVAILABLE",
                    "connectors": [connector],
                    "last_updated": last_updated,
                }
            ],
            "last_updated": now,
        }
        CPOLocation.objects.create(**(values | timestamps | fields))

    location("in_sync", 9001)
    # As typed in the CSMS before libft #132: Gireve drops it without telling us.
    location(
        "never_synced",
        9002,
        name="Sync: coordinates as typed, country in alpha-2",
        country="FR",
        coordinates={"latitude": "48.8566", "longitude": "2.35"},
    )


class Command(BaseCommand):
    help = "Fill the local api-ocpp databases (SQLite) with fake chargers. Never a real one."

    def handle(self, **options: Any) -> None:
        aliases = [f"ocpp_{tenant}" for tenant in settings.OCPP_TENANTS]
        not_local = [alias for alias in aliases if not is_local(connections[alias])]
        if not_local:
            raise CommandError(
                f"Refusing to write to {', '.join(not_local)}: only local SQLite tenants are"
                " seeded. Unset OCPP_DATABASE_URL to use them."
            )

        now = timezone.now()
        for position, alias in enumerate(aliases):
            self.reset_tables(connections[alias], "ocpp")
            seeder = Seeder(alias, now)
            # The first tenant gets every scenario; the others show the cross-tenant search.
            if position == 0:
                seeder.seed_public()
                sync = seeder.seed_sync()
            else:
                seeder.seed_other_tenant()
            count = ChargePointV16.objects.using(alias).count()
            self.stdout.write(f"{alias}: {count} fake chargers")

        for service, seed in ((GATEWAY, seed_gateway), (GIREVE, seed_gireve)):
            if is_local(connections[service]):
                self.reset_tables(connections[service], service)
                seed(sync, now)
                self.stdout.write(f"{service}: the sync diagnostics' fake locations and tariffs")

        for username, roles in USERS.items():
            if User.objects.filter(username=username).exists():
                continue
            if roles is None:
                User.objects.create_superuser(username, f"{username}@example.com", username)
            else:
                user = User.objects.create_user(username, password=username, is_staff=True)
                set_roles(user, roles)
            self.stdout.write(f"Created the user {username} / {username}")
        self.stdout.write(self.style.SUCCESS('Done: search "SEED" on the diagnostics page.'))

    def reset_tables(self, connection: BaseDatabaseWrapper, app_label: str) -> None:
        models = list(apps.get_app_config(app_label).get_models())
        existing = set(connection.introspection.table_names())
        with connection.schema_editor() as editor:
            for model in models:
                if model._meta.db_table in existing:
                    editor.delete_model(model)
            for model in models:
                editor.create_model(model)

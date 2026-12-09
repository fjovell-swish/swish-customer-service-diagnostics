# Shared by the sync diagnoses: ids as people paste them, the gateway's timestamps, the daily
# sync's schedule, and the diagnosis every check returns.
import re
import uuid
from datetime import UTC
from datetime import datetime
from datetime import time
from datetime import timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from django.conf import settings

BLOCKER = "BLOCKER"
WARNING = "WARNING"
INFO = "INFO"

BLOCKED = "BLOCKED"
NOT_PICKED_UP = "NOT PICKED UP"
OUT_OF_DATE = "OUT OF DATE"
OK = "OK"

GATEWAY = "gateway"
GIREVE = "gireve"

# api-gateway stamps its times with datetime.now(Europe/Paris) (core.utils.get_current_time)
# into columns without a time zone, and doesn't pin its session time zone. So a stored value is
# UTC or Paris wall time, depending on the database's default time zone.
GATEWAY_TIMEZONE = ZoneInfo("Europe/Paris")

# workflow dags/gateway/csms_to_gateway.py: schedule_interval_delta = '0 2 * * *'
DELTA_RUN_TIME = time(2, 0, tzinfo=UTC)

# The EVSE id libft builds from a connector's evse_id (api-ocpp OCPI_COUNTRY_CODE and
# OCPI_PARTY_ID; libft transforms/cpo/location.py).
EVSE_ID_PREFIX = "FR*SWI*E"

ID_SEPARATORS = re.compile(r"[\s,;]+")


class Finding(NamedTuple):
    level: str
    message: str


class Diagnosis(NamedTuple):
    id: str
    name: str
    verdict: str
    findings: list[Finding]
    next_step: str


def conclude(
    id: str,
    name: str,
    findings: list[Finding],
    in_gateway: bool,
    in_sync: bool,
    next_steps: dict[str, str],
) -> Diagnosis:
    # Warnings explain; only blockers and the other side's copy decide the verdict.
    if any(finding.level == BLOCKER for finding in findings):
        verdict = BLOCKED
    elif not in_gateway:
        verdict = NOT_PICKED_UP
    elif not in_sync:
        verdict = OUT_OF_DATE
    else:
        verdict = OK
    return Diagnosis(id, name, verdict, findings, next_steps[verdict])


def configured(service: str) -> bool:
    """Whether this deployment reads the service's database (optional: config/settings)."""
    return service in settings.DATABASES


# --- input ---------------------------------------------------------------------------------


def parse_ids(text: str) -> list[str]:
    """Ids as pasted: separated by spaces, commas or lines; '#' starts a comment."""
    ids: list[str] = []
    for line in text.splitlines():
        ids.extend(part for part in ID_SEPARATORS.split(line.split("#", 1)[0]) if part)
    # Keep the order given, drop duplicates; api-ocpp's ids are lowercase uuids.
    return list(dict.fromkeys(id_.lower() for id_ in ids))


def uuids(ids: list[str]) -> list[uuid.UUID]:
    """The ids that are uuids: api-ocpp's keys are, so anything else can't be one of its rows."""
    valid = []
    for id_ in ids:
        try:
            valid.append(uuid.UUID(id_))
        except ValueError:
            continue
    return valid


# --- gateway timestamps ----------------------------------------------------------------------


def gateway_instants(value: datetime) -> list[datetime]:
    """The instants a gateway timestamp can mean (see GATEWAY_TIMEZONE)."""
    if value.tzinfo is not None:
        return [value]
    return [value.replace(tzinfo=UTC), value.replace(tzinfo=GATEWAY_TIMEZONE)]


def same_instant(gateway_value: datetime | None, ocpp_value: datetime | None) -> bool:
    if gateway_value is None or ocpp_value is None:
        return False
    return ocpp_value in gateway_instants(gateway_value)


def changed_after(ocpp_value: datetime, gateway_value: datetime) -> bool:
    """Whether an OCPP change came after a gateway write.

    The gateway value counts as the earliest instant it can mean, so a change is never missed
    (at worst, a change up to two hours before the write is reported as after it).
    """
    return ocpp_value > min(gateway_instants(gateway_value))


# --- daily sync schedule ---------------------------------------------------------------------


def next_delta_run(now: datetime) -> datetime:
    today_run = datetime.combine(now.astimezone(UTC).date(), DELTA_RUN_TIME)
    return today_run if now < today_run else today_run + timedelta(days=1)


def waiting_for_delta(changed: datetime, now: datetime) -> bool:
    """Whether a change falls in a day the daily delta hasn't synced yet.

    A run covers the UTC day before it.
    """
    changed_on = changed.astimezone(UTC).date()
    return changed_on >= next_delta_run(now).date() - timedelta(days=1)


def describe_timing(changed: datetime, now: datetime, delta_dag_id: str) -> str:
    changed_on = changed.astimezone(UTC).date()
    if waiting_for_delta(changed, now):
        return (
            f"Changed on {changed_on}: the daily delta syncs it at"
            f" {next_delta_run(now):%Y-%m-%d %H:%M} UTC, so it may just not have run yet."
        )
    return (
        f"Changed on {changed_on}: the {delta_dag_id} run of"
        f" {changed_on + timedelta(days=1)} 02:00 UTC should have pushed it. Check that run and"
        " that the DAG is unpaused; otherwise only the monthly full sync picks it up."
    )

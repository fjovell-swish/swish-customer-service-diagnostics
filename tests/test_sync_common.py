"""The sync diagnoses' shared pieces: ids, gateway timestamps, the daily schedule, verdicts."""

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest

from sync.common import BLOCKED
from sync.common import BLOCKER
from sync.common import GATEWAY
from sync.common import GATEWAY_TIMEZONE
from sync.common import INFO
from sync.common import NOT_PICKED_UP
from sync.common import OK
from sync.common import OUT_OF_DATE
from sync.common import WARNING
from sync.common import Finding
from sync.common import changed_after
from sync.common import conclude
from sync.common import configured
from sync.common import describe_timing
from sync.common import gateway_instants
from sync.common import next_delta_run
from sync.common import parse_ids
from sync.common import same_instant
from sync.common import uuids
from sync.common import waiting_for_delta


@pytest.fixture
def next_steps() -> dict[str, str]:
    return {verdict: f"do {verdict}" for verdict in (BLOCKED, NOT_PICKED_UP, OUT_OF_DATE, OK)}


@pytest.fixture
def naive_noon() -> datetime:
    return datetime(2026, 11, 18, 12, 0)


def test_parse_ids_takes_lines_commas_and_comments() -> None:
    text = "AAA  # Parking Nord\nbbb, ccc;ddd\n\n# only a comment\n  eee  "

    assert parse_ids(text) == ["aaa", "bbb", "ccc", "ddd", "eee"]


def test_parse_ids_drops_duplicates_keeping_the_order() -> None:
    assert parse_ids("b a B\na") == ["b", "a"]


def test_uuids_skips_what_cannot_be_an_api_ocpp_key() -> None:
    valid = "0d0e7f0a-58a2-4e3f-9a55-2f9f1f6f3a10"

    assert [str(value) for value in uuids([valid, "LOC-1", ""])] == [valid]


def test_configured_is_having_the_database() -> None:
    assert configured(GATEWAY)
    assert not configured("billing")


def test_gateway_instants_of_a_naive_value_are_utc_and_paris(naive_noon: datetime) -> None:
    assert gateway_instants(naive_noon) == [
        naive_noon.replace(tzinfo=UTC),
        naive_noon.replace(tzinfo=GATEWAY_TIMEZONE),
    ]


def test_gateway_instants_of_an_aware_value_is_itself(now: datetime) -> None:
    assert gateway_instants(now) == [now]


def test_same_instant_accepts_either_reading(naive_noon: datetime) -> None:
    utc_reading = naive_noon.replace(tzinfo=UTC)
    paris_reading = naive_noon.replace(tzinfo=GATEWAY_TIMEZONE)

    assert same_instant(naive_noon, utc_reading)
    assert same_instant(naive_noon, paris_reading)
    assert not same_instant(naive_noon, utc_reading + timedelta(seconds=1))


@pytest.mark.parametrize("missing", ["gateway", "ocpp"])
def test_same_instant_is_false_without_a_value(now: datetime, missing: str) -> None:
    values = {"gateway": now, "ocpp": now} | {missing: None}

    assert not same_instant(values["gateway"], values["ocpp"])


def test_changed_after_counts_the_gateway_value_as_its_earliest_reading(
    naive_noon: datetime,
) -> None:
    # Paris wall time 12:00 is 11:00 UTC: a change at 11:30 UTC may have come after the write.
    assert changed_after(datetime(2026, 11, 18, 11, 30, tzinfo=UTC), naive_noon)
    assert not changed_after(datetime(2026, 11, 18, 10, 30, tzinfo=UTC), naive_noon)


def test_next_delta_run_is_today_before_two_and_tomorrow_after() -> None:
    before = datetime(2026, 11, 18, 1, 0, tzinfo=UTC)
    after = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)

    assert next_delta_run(before) == datetime(2026, 11, 18, 2, 0, tzinfo=UTC)
    assert next_delta_run(after) == datetime(2026, 11, 19, 2, 0, tzinfo=UTC)


def test_waiting_for_delta_covers_today_and_not_synced_days(now: datetime) -> None:
    assert waiting_for_delta(now - timedelta(hours=1), now)
    assert not waiting_for_delta(now - timedelta(days=1), now)


def test_waiting_for_delta_before_the_run_includes_yesterday() -> None:
    early = datetime(2026, 11, 18, 1, 0, tzinfo=UTC)

    assert waiting_for_delta(early - timedelta(hours=3), early)


def test_describe_timing_of_a_pending_change_names_the_next_run(now: datetime) -> None:
    message = describe_timing(now - timedelta(hours=1), now, "csms_gateway_tariffs_delta")

    assert "2026-11-19 02:00 UTC" in message
    assert "may just not have run yet" in message


def test_describe_timing_of_a_missed_change_names_the_run_to_check(now: datetime) -> None:
    message = describe_timing(now - timedelta(days=3), now, "csms_gateway_tariffs_delta")

    assert "csms_gateway_tariffs_delta run of 2026-11-16 02:00 UTC" in message


@pytest.mark.parametrize(
    ("levels", "in_gateway", "in_sync", "verdict"),
    [
        ([BLOCKER, WARNING], True, True, BLOCKED),
        ([WARNING], False, False, NOT_PICKED_UP),
        ([WARNING], True, False, OUT_OF_DATE),
        ([WARNING, INFO], True, True, OK),
    ],
)
def test_conclude_only_blockers_and_the_copy_decide(
    next_steps: dict[str, str], levels: list[str], in_gateway: bool, in_sync: bool, verdict: str
) -> None:
    findings = [Finding(level, f"a {level}") for level in levels]

    diagnosis = conclude("id-1", "Name", findings, in_gateway, in_sync, next_steps)

    assert diagnosis.verdict == verdict
    assert diagnosis.next_step == f"do {verdict}"
    assert diagnosis.findings == findings

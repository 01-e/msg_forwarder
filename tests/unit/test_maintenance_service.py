import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfoNotFoundError

import pytest
from test_alert_service import Channel, Journal

from fwd.application import maintenance_service as maintenance
from fwd.application.alert_service import AlertService
from fwd.application.maintenance_service import (
    CleanupCounts,
    CleanupStats,
    MaintenanceService,
    ReportDelivery,
    ReportFacts,
    SessionChange,
    SourceFacts,
)
from fwd.domain.models import (
    DeliveryStatus as Status,
)
from fwd.domain.models import (
    DispatchMode,
    EnableStatus,
    SessionStatus,
    SourceChannel,
    SourceType,
)

SHANGHAI = timezone(timedelta(hours=8))
HOUR = 3_600_000
DAY = 24 * HOUR
SECRET = "abcdPRIVATEvalue1234"


def ms(value):
    return int(
        datetime.fromisoformat(value).replace(tzinfo=SHANGHAI).timestamp() * 1000
    )


def monday(t):
    return ms(f"2026-11-23 {t}")


@dataclass
class Repository(Journal):
    checkpoints: dict = field(default_factory=dict)
    facts: ReportFacts = field(default_factory=lambda: ReportFacts({}, []))
    sources: dict = field(default_factory=dict)
    report_bounds: list = field(default_factory=list)
    report_error: Exception | None = None

    async def read_report_facts(self, start_ms, end_ms, week_start_ms):
        self.report_bounds.append((start_ms, end_ms, week_start_ms))
        if self.report_error:
            raise self.report_error
        return self.facts

    async def list_source_ids(self):
        return tuple(self.sources)

    async def read_source_facts(self, source_id):
        return self.sources.get(source_id)

    async def get_checkpoint(self, name, scope):
        return self.checkpoints.get((name, scope))

    async def set_checkpoint(self, name, scope, value):
        self.checkpoints[name, scope] = value


class Store:
    def __init__(self):
        self.data = Repository()
        self.lock = asyncio.Lock()
        self.abort_record = False

    @asynccontextmanager
    async def transaction(self):
        async with self.lock:
            working = replace(
                self.data,
                rows=self.data.rows.copy(),
                checkpoints=self.data.checkpoints.copy(),
            )
            yield working
            if self.abort_record and working.next_id > self.data.next_id:
                assert self.data.checkpoints != working.checkpoints
                raise RuntimeError("commit failed")
            self.data = working


class IO:
    def __init__(self):
        self.sample = (0.0, 0.0)
        self.sample_count = 0
        self.list_calls = []
        self.candidates = []
        self.delete_calls = []
        self.history_calls = []

    async def sample_resources(self):
        self.sample_count += 1
        if isinstance(self.sample, BaseException):
            raise self.sample
        return self.sample

    async def list_media_candidates(self, cutoff_ms, batch_size):
        self.list_calls.append((cutoff_ms, batch_size))
        return self.candidates

    async def delete_media_if_safe(self, candidate, cutoff_ms, batch_size):
        self.delete_calls.append((candidate, cutoff_ms, batch_size))
        if candidate == "error":
            raise OSError(f"password={SECRET}")
        return candidate != "shared"

    async def prune_history(self, cutoff_ms, batch_size):
        self.history_calls.append((cutoff_ms, batch_size))
        return CleanupCounts(2, 1, 0)


class Lab:
    def __init__(self):
        self.now = monday("09:00")
        self.store = Store()
        self.io = IO()
        self.primary = Channel()
        self.fallback = Channel()
        self.restart()

    def restart(self, **kwargs):
        self.alerts = AlertService(
            self.store,
            primary=self.primary,
            fallback=self.fallback,
            clock_ms=lambda: self.now,
        )
        self.service = MaintenanceService(
            self.store,
            self.alerts,
            self.io,
            clock_ms=kwargs.pop("clock_ms", lambda: self.now),
            **kwargs,
        )
        return self.service

    def source(self, source_id="s", recovered=None, **kwargs):
        channel = SourceChannel(
            source_id=source_id,
            source_type=SourceType.FEISHU_CHAT,
            target_endpoint="source",
            **kwargs,
        )
        self.store.data.sources[source_id] = SourceFacts(channel, recovered)


@pytest.fixture
def lab():
    return Lab()


async def test_report_cohort_formula_nearest_rank_and_account_window(lab):
    end = monday("00:00")
    start, week = end - DAY, end - 7 * DAY
    base = ReportDelivery(start, Status.SUCCESS, DispatchMode.PARALLEL, start, start)
    tasks = {i: replace(base, delivered_at_ms=start + i) for i in range(1, 21)}
    tasks[19] = replace(tasks[19], status=Status.DEGRADED)
    for row in (
        replace(base, delivered_at_ms=start - 1),
        replace(base, dispatch_mode=DispatchMode.SERIAL_SAFE),
        replace(base, status=Status.DEAD_LETTER),
        replace(base, status=Status.PENDING),
        replace(base, status=Status.SENDING),
        replace(base, created_at_ms=end - 1, status=Status.RETRY_WAIT),
        replace(base, status=Status.CANCELLED),
        replace(base, created_at_ms=end),
        replace(base, created_at_ms=start - 1),
    ):
        tasks[len(tasks) + 1] = row
    outage = SessionChange(
        week, None, "account", SessionStatus.ONLINE, SessionStatus.OFFLINE_ALERTED
    )
    sessions = [
        outage,
        replace(outage, created_at_ms=end - 1),
        replace(outage, created_at_ms=week - 1),
        replace(outage, created_at_ms=end),
        replace(outage, source_id="source"),
        replace(outage, from_status=SessionStatus.OFFLINE_ALERTED),
        replace(outage, to_status=SessionStatus.RECONNECTING),
    ]
    lab.store.data.facts = ReportFacts(tasks, sessions)
    assert await lab.service.run_daily_report_if_due()
    [message] = lab.primary.calls
    assert "应发 26，成功 21，降级 1，死信 1，在途 3，漏发率 3.85%" in message
    assert "并行 P95 19 ms，有效样本 20，负时差无效样本 1" in message
    assert "近 7 日账号掉线 2 次" in message
    assert lab.store.data.report_bounds == [(start, end, week)]


async def test_daily_due_zero_denominator_and_concurrent_restart(lab):
    lab.now = monday("08:59")
    assert not (await lab.service.tick()).report_generated
    lab.now = monday("09:00")
    old = lab.service
    second = lab.restart()
    results = await asyncio.gather(old.tick(), second.tick())
    assert sum(result.report_generated for result in results) == 1
    [message] = lab.primary.calls
    assert (
        "2026-11-22" in message and "—（无应发）" in message and "并行 P95 —" in message
    )
    lab.now = monday("10:00")
    assert not (await lab.restart().tick()).report_generated
    assert len(lab.primary.calls) == 1


async def test_late_start_and_multiday_gap_only_generate_yesterday(lab):
    lab.now = monday("10:00")
    assert await lab.restart().run_daily_report_if_due()
    lab.now += 5 * DAY
    assert await lab.restart().run_daily_report_if_due()
    assert len(lab.primary.calls) == 2
    assert "2026-11-22" in lab.primary.calls[0] and "2026-11-27" in lab.primary.calls[1]


async def test_committing_checkpoint_and_real_alert_is_atomic(lab):
    lab.store.abort_record = True
    with pytest.raises(RuntimeError, match="commit failed"):
        await lab.service.run_daily_report_if_due()
    assert not lab.store.data.checkpoints and not lab.store.data.rows
    assert not lab.primary.calls and not lab.fallback.calls
    lab.store.abort_record = False
    assert await lab.service.run_daily_report_if_due()
    assert len(lab.primary.calls) == 1


async def test_delivery_outage_commits_once_and_alert_service_recovers(lab):
    lab.primary.failure = lab.fallback.failure = OSError("offline")
    assert await lab.service.run_daily_report_if_due()
    assert lab.store.data.rows and ("daily", "2026-11-22") in lab.store.data.checkpoints
    assert not await lab.restart().run_daily_report_if_due()
    assert len(lab.primary.calls) == len(lab.fallback.calls) == 1
    lab.primary.failure = None
    await lab.alerts.recover_pending()
    await lab.alerts.recover_pending()
    assert "共 1 条" in lab.primary.calls[-1] and "2026-11-22" in lab.primary.calls[-1]
    assert len(lab.primary.calls) == 2 and not lab.store.data.rows


async def test_silence_weekday_window_quota_and_new_business_day(lab):
    friday = ms("2026-11-20 17:00")
    lab.source(last_msg_at_ms=friday)
    lab.source(
        "off", session_status=SessionStatus.OFFLINE_ALERTED, last_msg_at_ms=friday
    )
    lab.source("disabled", status=EnableStatus.DISABLED, last_msg_at_ms=friday)
    for when, count in (
        ("2026-11-21 15:00", 0),
        ("2026-11-22 16:00", 0),
        ("2026-11-23 07:59", 0),
        ("2026-11-23 08:00", 0),
        ("2026-11-23 11:59:59.999", 0),
        ("2026-11-23 12:00", 1),
        ("2026-11-23 16:00", 1),
        ("2026-11-23 20:00", 0),
        ("2026-11-23 23:00", 0),
        ("2026-11-24 12:00", 1),
    ):
        lab.now = ms(when)
        assert await lab.service.check_silent_sources() == count
    assert len(lab.primary.calls) == 3


async def test_recovery_baseline_and_new_message_preserve_daily_quota(lab):
    friday = monday("08:00") - 3 * DAY
    lab.now = monday("11:00")
    lab.source(
        "restored", session_status=SessionStatus.RECONNECTING, last_msg_at_ms=friday
    )
    assert await lab.service.check_silent_sources() == 0
    lab.source("restored", recovered=monday("11:30"), last_msg_at_ms=friday)
    lab.source("fresh", last_msg_at_ms=friday)
    lab.now = monday("12:00")
    assert (
        await lab.service.check_silent_sources() == 1
        and "fresh" in lab.primary.calls[-1]
    )
    lab.source("fresh", last_msg_at_ms=monday("14:00"))
    for t, who in (
        ("15:29", None),
        ("15:30", "restored"),
        ("16:00", None),
        ("18:00", "fresh"),
        ("19:30", "restored"),
        ("22:00", None),
    ):
        lab.now = monday(t)
        assert await lab.service.check_silent_sources() == int(who is not None)
        if who:
            assert who in lab.primary.calls[-1]


async def test_cold_observation_survives_restart_and_source_override(lab):
    lab.now = monday("10:00")
    lab.source()
    lab.source(
        "custom",
        last_msg_at_ms=monday("08:00"),
        active_window="MON 11:00-13:00",
        silent_alert_hours=1,
    )
    assert await lab.service.check_silent_sources() == 0
    lab.restart()
    for t, count in (
        ("11:59", 0),
        ("12:00", 1),
        ("13:00", 0),
        ("13:59", 0),
        ("14:00", 1),
    ):
        lab.now = monday(t)
        assert await lab.service.check_silent_sources() == count
    assert "custom" in lab.primary.calls[0] and "源 s " in lab.primary.calls[1]


async def test_invalid_window_diagnostic_and_valid_source_body_are_masked(lab, caplog):
    lab.now = monday("12:00")
    lab.source(f"invalid token={SECRET}", active_window="invalid")
    lab.source(f"working password={SECRET}", last_msg_at_ms=monday("08:00"))
    assert await lab.service.check_silent_sources() == 1
    assert "unsupported active_window" in caplog.text and "****" in caplog.text
    assert SECRET not in caplog.text and SECRET not in lab.primary.calls[0]
    assert "****" in lab.primary.calls[0]


async def test_resource_hysteresis_independent_and_persistent(lab):
    for i, (memory, disk, expected) in enumerate(
        (
            (79.9, 84.9, 0),
            (80.0, 85.0, 2),
            (82.0, 84.0, 0),
            (75.1, 80.0, 0),
            (80, 85, 1),
            (75.0, 80.1, 0),
            (80.0, 85, 1),
        )
    ):
        if i == 2:
            lab.restart()
        lab.io.sample = (memory, disk)
        assert await lab.service.check_resources() == expected
        lab.now += 59_999
        assert await lab.service.check_resources() == 0
        assert lab.io.sample_count == i + 1
        lab.now += 1
    assert ["MEMORY_PRESSURE" in m for m in lab.primary.calls] == [
        True,
        False,
        False,
        True,
    ]


async def test_failed_and_invalid_samples_leave_latches_unchanged(lab, caplog):
    lab.io.sample = (90, 90)
    assert await lab.service.check_resources() == 2
    for sample in (
        OSError(f"token={SECRET}"),
        (float("nan"), 0),
        (-1, 0),
        (0, 101),
        (True, 0),
        (90, 90),
    ):
        lab.io.sample = sample
        lab.now += 60_000
        assert await lab.service.check_resources() == 0
    assert "Resource sampling failed" in caplog.text and "abcd****1234" in caplog.text
    assert SECRET not in caplog.text
    assert len(lab.primary.calls) == 2


async def test_cleanup_cutoffs_batch_cap_item_failure_and_cadence(lab, caplog):
    lab.restart(batch_size=3)
    lab.io.candidates = ["error", "shared", "removed", "outside-batch"]
    now = lab.now
    assert await lab.service.run_cleanup() == CleanupStats(
        CleanupCounts(1, 1, 1), CleanupCounts(2, 1)
    )
    assert lab.io.list_calls == [(now - DAY, 3)]
    assert lab.io.delete_calls == [(c, now - DAY, 3) for c in lab.io.candidates[:3]]
    assert lab.io.history_calls == [(now - 30 * DAY, 3)]
    assert SECRET not in caplog.text and "abcd****1234" in caplog.text
    lab.now += HOUR - 1
    assert await lab.service.run_cleanup() == CleanupStats()
    lab.now += 1
    await lab.service.run_cleanup()
    assert lab.io.history_calls == [(now - 30 * DAY, 3), (now + HOUR - 30 * DAY, 3)]


async def test_tick_one_clock_snapshot_isolates_failed_report(lab, caplog):
    lab.now = monday("12:00")
    sampled = []

    def clock():
        sampled.append(lab.now)
        return lab.now

    lab.restart(clock_ms=clock)
    lab.source(last_msg_at_ms=monday("08:00"))
    lab.store.data.report_error = RuntimeError(f"token={SECRET}")
    lab.io.sample = (80, 0)
    result = await lab.service.tick()
    assert sampled == [lab.now]
    assert result.failed_steps == ["daily_report"] and not result.report_generated
    assert result.silent_alerts == result.resource_alerts == 1
    assert lab.io.history_calls == [(lab.now - 30 * DAY, 100)]
    assert SECRET not in caplog.text and "abcd****1234" in caplog.text


async def test_windows_offline_fallback_and_injected_timezone(lab, monkeypatch):
    names = []

    def unavailable(name):
        names.append(name)
        raise ZoneInfoNotFoundError(name)

    monkeypatch.setattr(maintenance, "ZoneInfo", unavailable)
    lab.now = monday("08:59")
    assert not await lab.restart().run_daily_report_if_due()
    lab.now = monday("09:00")
    assert await lab.service.run_daily_report_if_due()
    assert names == ["Asia/Shanghai"]
    lab.now += DAY
    lab.restart(business_tz=timezone.utc, report_time=time(2))
    assert not await lab.service.run_daily_report_if_due()
    lab.now += HOUR
    assert await lab.service.run_daily_report_if_due()
    assert names == ["Asia/Shanghai"]


async def test_stop_drains_inflight_wakes_long_wait_and_can_restart(lab):
    baseline = asyncio.all_tasks()
    lab.restart(poll_interval=86400)
    lab.primary.release = asyncio.Event()
    await asyncio.gather(lab.service.start(), lab.service.start())
    async with asyncio.timeout(2):
        await lab.primary.entered.wait()
        stopping = asyncio.create_task(lab.service.stop())
        await asyncio.sleep(0)
        assert not stopping.done()
        lab.primary.release.set()
        await stopping
        await lab.service.stop()
        assert lab.io.history_calls
        await lab.service.start()
        await asyncio.sleep(0)
        await lab.service.stop()
    assert asyncio.all_tasks() == baseline and len(lab.primary.calls) == 1


async def test_cancellation_propagates_and_does_not_run_later_steps(lab):
    lab.io.sample = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await lab.service.tick()
    assert not lab.io.history_calls
    lab.io.sample = (0, 0)
    assert not (await lab.service.tick()).failed_steps
    assert len(lab.io.history_calls) == 1


async def test_offline_and_online_observed_in_same_millisecond(lab):
    lab.now = monday("11:30")
    lab.source(session_status=SessionStatus.RECONNECTING, last_msg_at_ms=monday("07:00"))
    assert await lab.service.check_silent_sources() == 0
    lab.source(last_msg_at_ms=monday("07:00"))
    assert await lab.service.check_silent_sources() == 0
    lab.now = monday("15:29")
    assert await lab.restart().check_silent_sources() == 0
    lab.now = monday("15:30")
    assert await lab.service.check_silent_sources() == 1


async def test_cancelled_worker_propagates_once_and_stop_remains_idempotent(lab):
    baseline = asyncio.all_tasks()
    lab.primary.release = asyncio.Event()
    lab.primary.failure = asyncio.CancelledError()
    async with asyncio.timeout(2):
        await lab.service.start()
        await lab.primary.entered.wait()
        lab.primary.release.set()
        with pytest.raises(asyncio.CancelledError):
            await lab.service.stop()
        await lab.service.stop()
    assert asyncio.all_tasks() == baseline
    assert not lab.fallback.calls

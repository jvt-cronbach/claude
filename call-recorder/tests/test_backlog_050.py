"""0.5: the backlog limit (processing.backlog_max_wait_hours), the retention rule, the notice, duty cycling."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from callrec import backlog as bl
from callrec import throttle as th
from callrec.power import PowerState
from callrec.speakers import threads

NOTEBOOK = PowerState(on_battery=False, saver=False, percent=90)
DESKTOP = PowerState()


@pytest.fixture(autouse=True)
def clean_state():
    th.set_override(False)
    yield
    th.set_backlog_source(None)
    th.set_backlog_limit(12.0)
    threads.set_call_active(False)
    threads.set_recording_active(False)
    th.set_override(False)


def _source(waiting: int, hours: float, urgent: int = 0) -> None:
    th.set_backlog_source(lambda: th.Backlog(waiting, hours * 3600.0, urgent))


# -- the throttle decision -------------------------------------------------------------------------------------
def test_backlog_over_the_limit_turns_the_pause_into_the_gentle_mode():
    threads.set_call_active(True)
    th.set_backlog_limit(12)
    _source(3, 11.5)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    _source(3, 14.2)
    t = th.current("auto", NOTEBOOK)
    assert t.action == th.GENTLE and "3 Aufnahmen warten, die älteste seit 14 h" in t.backlog
    assert t.text().startswith("Verarbeitung läuft gedrosselt weiter, obwohl ein Call läuft")
    assert t.to_dict()["backlog"] == t.backlog


def test_explicit_pause_keeps_pausing_only_the_notice_applies():
    threads.set_call_active(True)
    _source(5, 40.0)
    assert th.current("pause", NOTEBOOK).action == th.PAUSE


def test_limit_zero_is_off_and_nothing_changes_without_a_call():
    threads.set_call_active(True)
    th.set_backlog_limit(0)
    _source(5, 100.0)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    threads.set_call_active(False)
    assert th.current("auto", NOTEBOOK).action == th.FULL  # no call: full speed as before (drain on AC)


@pytest.mark.parametrize("mode, power", [("auto", NOTEBOOK), ("pause", NOTEBOOK), ("gentle", NOTEBOOK),
                                         ("auto", DESKTOP)])
def test_a_recording_close_to_the_retention_age_is_never_paused(mode: str, power: PowerState):
    threads.set_call_active(True)
    th.set_backlog_limit(0)
    _source(1, 2.0, urgent=1)
    t = th.current(mode, power)
    assert t.action == th.REDUCE and t.backlog == th.RETENTION_REASON
    assert "mit halber Kraft weiter" in t.text()


def test_reduce_mode_and_override_are_untouched():
    threads.set_call_active(True)
    _source(1, 50.0, urgent=1)
    assert th.current("reduce", NOTEBOOK).action == th.REDUCE and th.current("reduce", NOTEBOOK).backlog == ""
    th.set_override(True)
    assert th.current("auto", NOTEBOOK).action == th.FULL


def test_a_broken_backlog_source_never_breaks_the_throttle():
    threads.set_call_active(True)

    def boom() -> th.Backlog:
        raise OSError("meta.json locked")

    th.set_backlog_source(boom)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE


# -- gentle mode: duty cycle of a worker that holds more threads -------------------------------------------------
def test_duty_cycle_limits_a_big_worker_to_gentle_threads_on_average():
    now = [0.0]
    gentle = th.Throttle(th.GENTLE, "Teams-Anruf läuft")
    ctl = th.WorkerThrottle(lambda: "auto", lanes=2, busy_lanes=1, lane_threads=8, clock=lambda: now[0],
                            current_fn=lambda m: gentle)
    assert ctl.duty() == pytest.approx(th.GENTLE_THREADS / 8)
    on = 0
    for _ in range(int(th.DUTY_PERIOD_S * 4)):
        on += ctl.wanted(gentle) == "LANES 1"
        now[0] += 1.0
    assert on / (th.DUTY_PERIOD_S * 4) == pytest.approx(0.25, abs=0.02)
    assert ctl.wanted(th.Throttle(th.FULL)) == "LANES 2"  # after the call: no duty cycle


def test_duty_cycle_pauses_the_speaker_worker_too_and_small_workers_always_run():
    now = [0.0]
    gentle = th.Throttle(th.GENTLE, "Teams-Anruf läuft")
    sp = th.WorkerThrottle(lambda: "auto", kind="pause", lane_threads=4, clock=lambda: now[0])
    seen = set()
    for _ in range(int(th.DUTY_PERIOD_S)):
        seen.add(sp.wanted(gentle))
        now[0] += 1.0
    assert seen == {"PAUSE", "RESUME"}
    small = th.WorkerThrottle(lambda: "auto", lanes=1, lane_threads=2, clock=lambda: now[0])
    assert all(small.wanted(gentle) == "LANES 1" for _ in range(5)) and small.duty() == 1.0
    # a duty pause is not a call pause: the worker is not unloaded for it
    ended: list[bool] = []
    big = th.WorkerThrottle(lambda: "auto", lanes=1, lane_threads=8, unload_after_s=1.0, clock=lambda: now[0],
                            current_fn=lambda m: gentle, set_eff=lambda pid, on: True)
    for _ in range(200):
        big.step(1, lambda line: True, lambda: ended.append(True))
        now[0] += 1.0
    assert not ended and not big.unloaded


# -- what waits --------------------------------------------------------------------------------------------------
class FakeRec:
    def __init__(self, folder: Path, started: datetime, duration: float, pinned: bool = False) -> None:
        self.folder = folder
        self._started, self._duration, self.pinned = started, duration, pinned

    def started_at(self) -> datetime:
        return self._started

    def duration(self) -> float:
        return self._duration

    def load_meta(self) -> dict:
        return {"keep": True} if self.pinned else {}


def _job(tmp_path: Path, hours_ago: float, steps=("finalize", "transcribe", "render"), pinned: bool = False,
         submitted_ago: float = 0.0) -> Any:
    started = datetime.now().astimezone() - timedelta(hours=hours_ago)
    return SimpleNamespace(recording=FakeRec(tmp_path, started, 3600.0, pinned), steps=frozenset(steps),
                           submitted_at=time.time() - submitted_ago * 3600)


def test_waiting_time_counts_from_the_end_of_the_recording_for_its_first_processing(tmp_path: Path):
    now = time.time()
    first = _job(tmp_path, 15.0)
    assert bl.job_wait(first, now) == pytest.approx(14 * 3600, abs=5)
    retrans = _job(tmp_path, 24 * 20, steps=("transcribe", "render"), submitted_ago=0.5)  # an old recording again
    assert bl.job_wait(retrans, now) == pytest.approx(0.5 * 3600, abs=5)
    summary = _job(tmp_path, 30.0, steps=("summarize",))
    b = bl.compute([first, retrans, summary], now, 7 * 86400.0)
    assert b.waiting == 2 and b.oldest_wait_s == pytest.approx(14 * 3600, abs=5) and b.urgent == 0
    assert b.text() == "2 Aufnahmen warten, die älteste seit 14 h"
    assert th.Backlog(1, 1800).text() == "1 Aufnahme wartet seit 30 min" and th.Backlog().text() == ""


def test_urgent_close_to_the_retention_age_unless_kept_or_retention_off(tmp_path: Path):
    now = time.time()
    old = _job(tmp_path, 24 * 5.5)
    assert bl.is_urgent(old, now, 7 * 86400.0)
    assert not bl.is_urgent(_job(tmp_path, 24 * 4.5), now, 7 * 86400.0)
    assert not bl.is_urgent(old, now, None)  # retention off
    assert not bl.is_urgent(_job(tmp_path, 24 * 6, pinned=True), now, 7 * 86400.0)  # „Behalten“
    cfg = SimpleNamespace(retention=SimpleNamespace(enabled=True, max_age_days=7))
    assert bl.retention_age_s(cfg) == 7 * 86400.0
    assert bl.retention_age_s(SimpleNamespace(retention=SimpleNamespace(enabled=False, max_age_days=7))) is None


def test_monitor_reads_the_queue_and_installs_itself(tmp_path: Path):
    jobs = [_job(tmp_path, 20.0), _job(tmp_path, 24 * 6)]
    queue = SimpleNamespace(snapshot=lambda: SimpleNamespace(current=jobs[0], pending=jobs[1:]),
                            set_priority=lambda fn: setattr(queue, "prio", fn))
    cfg = SimpleNamespace(retention=SimpleNamespace(enabled=True, max_age_days=7),
                          processing=SimpleNamespace(backlog_max_wait_hours=6.0, during_call="auto"))
    m = bl.BacklogMonitor(queue, lambda: cfg)
    b = m.state()
    assert b.waiting == 2 and b.urgent == 1 and b.oldest_wait_s > 140 * 3600
    m.install()
    assert th.backlog() == b and th.backlog_limit_s() == 6 * 3600
    assert queue.prio(jobs[1]) == 0 and queue.prio(jobs[0]) == 1
    n = bl.notice()
    assert n["show"] and n["over_limit"] and n["limit_h"] == 6.0 and n["call"] is False


def test_notice_shows_after_an_hour_and_process_now():
    assert not bl.notice(th.Backlog(2, 1800), 12 * 3600)["show"]
    assert bl.notice(th.Backlog(2, 1800, urgent=1), 12 * 3600)["show"]
    n = bl.notice(th.Backlog(3, 14 * 3600), 12 * 3600)
    assert n["show"] and n["over_limit"] and n["text"] == "3 Aufnahmen warten, die älteste seit 14 h"
    assert "kein Call" in bl.process_now() and not th.override_active()
    threads.set_call_active(True)
    assert "voller Kraft" in bl.process_now() and th.override_active()


def test_one_notification_per_day_while_over_the_limit(tmp_path: Path):
    day = [date(2026, 12, 14)]
    n = bl.DailyNotice(today=lambda: day[0], path=tmp_path / "n.json")
    sent: list[tuple[str, str]] = []
    over = th.Backlog(3, 14 * 3600)
    assert not n.check(th.Backlog(3, 3 * 3600), 12 * 3600, lambda t, m: sent.append((t, m)))
    assert n.check(over, 12 * 3600, lambda t, m: sent.append((t, m)))
    assert not n.check(over, 12 * 3600, lambda t, m: sent.append((t, m)))  # the same day: once
    assert not bl.DailyNotice(today=lambda: day[0], path=tmp_path / "n.json").check(over, 12 * 3600, print)
    day[0] = date(2026, 12, 15)
    assert n.check(over, 12 * 3600, lambda t, m: sent.append((t, m)), mode="pause")
    assert len(sent) == 2 and "Sparmodus" in sent[0][1] and "sobald kein Call läuft" in sent[1][1]
    assert not n.check(over, 0, lambda t, m: sent.append((t, m)))  # limit off


def test_housekeeping_feeds_the_tray_and_the_daily_notice(tmp_path: Path, monkeypatch):
    from callrec.housekeeping import Housekeeping

    jobs = [_job(tmp_path, 15.0)]
    queue = SimpleNamespace(snapshot=lambda: SimpleNamespace(current=None, pending=jobs, recent=[]))
    cfg = SimpleNamespace(retention=SimpleNamespace(enabled=True, max_age_days=7),
                          processing=SimpleNamespace(backlog_max_wait_hours=12.0, during_call="auto"))
    notes: list[tuple[str, str]] = []
    hk = Housekeeping(SimpleNamespace(cfg=cfg, is_recording=False), queue, lambda t, m: notes.append((t, m)),
                      reap=lambda idle: [], write_status=False)
    hk.install_backlog()
    shown: list[dict] = []
    hk.on_backlog = shown.append
    hk.tick()
    assert shown[-1]["show"] and shown[-1]["text"] == "1 Aufnahme wartet seit 14 h"
    assert notes and notes[0][0] == "Verarbeitung im Rückstand"
    hk.tick()
    assert len(notes) == 1  # once per day


# -- the queue: urgent first, otherwise first in first out ------------------------------------------------------
def test_queue_runs_a_recording_close_to_the_retention_age_first(tmp_path: Path):
    from callrec.jobs import ProcessingQueue

    order: list[str] = []
    gate = threading.Event()

    class P:
        def run(self, rec, steps, progress, should_cancel=None):
            if not gate.is_set():
                gate.wait(10)
            order.append(rec.name)

    q = ProcessingQueue(lambda **kw: P())
    q.set_priority(lambda job: 0 if job.recording.name == "old" else 1)
    done = threading.Semaphore(0)
    recs = {n: SimpleNamespace(name=n, folder=tmp_path / n, duration=lambda: 0.0) for n in ("a", "b", "c", "old")}
    q.submit(recs["a"], {"transcribe"}, on_done=lambda *x: done.release())
    time.sleep(0.2)  # "a" runs (blocked)
    for n in ("b", "c", "old"):
        q.submit(recs[n], {"transcribe"}, on_done=lambda *x: done.release())
    gate.set()
    for _ in range(4):
        assert done.acquire(timeout=10)
    assert order == ["a", "old", "b", "c"]
    assert q.pending() == 0


def test_queue_without_priority_stays_first_in_first_out(tmp_path: Path):
    from callrec.jobs import ProcessingQueue

    order: list[str] = []

    class P:
        def run(self, rec, steps, progress, should_cancel=None):
            order.append(rec.name)

    q = ProcessingQueue(lambda **kw: P())
    done = threading.Semaphore(0)
    for n in ("a", "b", "c"):
        q.submit(SimpleNamespace(name=n, folder=tmp_path / n, duration=lambda: 0.0), {"x"},
                 on_done=lambda *x: done.release())
    for _ in range(3):
        assert done.acquire(timeout=10)
    assert order == ["a", "b", "c"]


# -- the week simulation pins the improvement ---------------------------------------------------------------------
def test_week_simulation_the_limit_shortens_the_backlog_when_the_lid_closes_after_the_last_call():
    from tests import weeksim as ws

    off = ws.summary([ws.week(s, lid_after_last_call=True, backlog_limit_h=0) for s in range(4)])
    on = ws.summary([ws.week(s, lid_after_last_call=True, backlog_limit_h=12) for s in range(4)])
    assert on["never"] == off["never"] == 0 and on["retention_risk"] == 0
    assert on["worst_awake_h"] < off["worst_awake_h"] and on["worst_awake_h"] <= 12.5
    assert on["median_h"] < off["median_h"] and on["max_backlog"] < off["max_backlog"]
    assert on["gentle_h"] > 0  # the price: gentle computing during calls


def test_week_simulation_stuck_microphone_with_the_limit():
    from tests import weeksim as ws

    kw = {"stuck_from": 2 * ws.DAY + 14 * 3600}
    off = ws.summary([ws.week(s, backlog_limit_h=0, **kw) for s in range(3)])
    on = ws.summary([ws.week(s, backlog_limit_h=12, **kw) for s in range(3)])
    assert on["median_h"] < off["median_h"] / 2 and on["never"] == 0


def test_week_simulation_nothing_reaches_the_retention_age_even_in_adversarial_weeks():
    from tests import weeksim as ws

    for kw in ({"days": 14, "lid_after_last_call": True, "stuck_from": 2 * ws.DAY, "mode": "pause"},
               {"days": 14, "lid_after_last_call": True, "rtf": 0.6, "mode": "pause"}):
        rs = [ws.week(s, backlog_limit_h=12, **kw) for s in range(4)]
        assert sum(len(r["retention_risk"]) for r in rs) == 0, kw
        assert sum(len(r["never"]) for r in rs) == 0

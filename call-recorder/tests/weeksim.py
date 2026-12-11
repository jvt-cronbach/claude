"""A week of calls against the 0.4.4 processing pause (review of 0.4.4).

Drives the REAL decision logic with a fake clock: :func:`callrec.throttle.current` (fed by the real
recording/call signals of :mod:`callrec.speakers.threads`), :class:`callrec.throttle.WorkerThrottle` (pause,
efficiency mode, ending a worker paused for ``unload_after_minutes``) and the checkpoint rule of the session
worker (finished pieces survive an ended worker, the piece being decoded does not; the speaker separation
starts again from the beginning). The processing queue is one job at a time, first in first out, as
:class:`callrec.jobs.ProcessingQueue`.

The day (Mo-Fr): the laptop wakes at 8:00, calls of 30-60 min from about 8:30 to 17:30, mostly back to back
or with a few minutes between them, lunch 12:00-13:00; Teams holds the microphone from a minute before a
recording starts until a minute after it ends (pre-join screen, hang-up); evenings idle until the lid is
closed (sleep: nothing runs) - in the worst variant right after the last call. Weekend: lid closed.

Costs on the user's Ryzen 7 7735U (``rtf``): transcription ~0.3 x call duration at full speed (two lanes),
~0.6 x in the gentle mode, speaker separation ~0.06 x, the rest ~1 min, loading the model 0.5 min per worker
start. ``python -m tests.weeksim`` prints the numbers.

0.5: the backlog limit (``processing.backlog_max_wait_hours``, :mod:`callrec.backlog`) runs through the real
:func:`callrec.throttle.current` with the simulation's queue as the backlog source (waiting time since the end
of a recording, retention urgency from its start), and the queue puts urgent recordings first as
:class:`callrec.jobs.ProcessingQueue` does with :class:`callrec.backlog.BacklogMonitor`. Every variant is
reported with the limit off (0.4.4) and on (12 h).
"""

from __future__ import annotations

import random
import sys
from dataclasses import dataclass, field
from typing import Any

from callrec import throttle as th
from callrec.asr.transcriber import GENTLE_RESTART_S, GENTLE_RESTARTS_MAX
from callrec.power import PowerState
from callrec.speakers import threads

TICK = 30.0  # seconds
DAY = 24 * 3600.0
NOTEBOOK = PowerState(on_battery=False, saver=False, percent=90)  # battery present, on AC


@dataclass
class Rec:
    idx: int
    start: float
    end: float
    done_at: float | None = None
    unloads: int = 0
    restarts: int = 0
    restarts_lost_s: float = 0.0  # computing lost with ended workers

    @property
    def dur(self) -> float:
        return self.end - self.start


@dataclass
class Job:
    rec: Rec
    pieces: list[float]  # remaining work per piece (seconds of full-speed computing)
    diar: float
    tail: float = 60.0
    stage: str = "transcribe"
    worker: bool = False  # a worker process is loaded
    load_left: float = 0.0
    lanes: list[list[float]] = field(default_factory=lambda: [[], []])  # per lane: [piece size, work left] or []
    ctl: Any = None
    slow: bool = False  # the worker started in the gentle mode: one lane with GENTLE_THREADS for its whole life
    restarts: int = 0  # restarted with all threads after the gentle start (0.5 review)


def week(seed: int = 0, *, lid_after_last_call: bool = False, stuck_from: float | None = None,
         mode: str = "auto", unload_after_s: float = 900.0, rtf: float = 0.3, days: int = 7,
         detection: bool = True, backlog_limit_h: float = 0.0, retention_days: float = 7.0,
         gentle_speed: float = 0.5, retention_rule: bool = True, sticky_gentle: bool = True,
         gentle_restart: bool = True) -> dict[str, Any]:
    """Simulate ``days`` days. ``stuck_from``: from this time on Teams keeps an active microphone session
    without a call (a meeting window left open) - for the rest of the week. ``backlog_limit_h`` (0 = off, as up
    to 0.4.4): the backlog limit of 0.5. ``gentle_speed``: speed of the one lane in the gentle mode relative to a
    full-speed lane (0.5 = ~1/4 of the PC, 2 of 8 cores). ``retention_rule`` False: no recording is urgent (0.4.4)."""
    from callrec.backlog import URGENT_MARGIN_S
    rng = random.Random(seed)
    calls: list[tuple[float, float]] = []
    awake: list[tuple[float, float]] = []
    for d in range(days):
        base = d * DAY
        if d % 7 >= 5:  # weekend: lid closed
            continue
        t = base + 8.5 * 3600 + rng.randint(-10, 20) * 60
        last_end = t
        while True:
            if 12 * 3600 + base <= t < 13 * 3600 + base:
                t = base + 13 * 3600
            dur = rng.randint(30, 60) * 60
            if t + dur > base + 17.75 * 3600:
                break
            if t < base + 12 * 3600 < t + dur:  # a call runs into lunch: lunch is shorter
                pass
            calls.append((t, t + dur))
            last_end = t + dur
            gap = rng.choices([0, rng.randint(2, 10), rng.randint(15, 45)], [5, 4, 2])[0] * 60
            t = t + dur + gap
        lid = last_end + (60 if lid_after_last_call else rng.randint(5, 120) * 60)
        awake.append((base + 8 * 3600, lid))
    recs = [Rec(i, s, e) for i, (s, e) in enumerate(calls)]
    clock = [0.0]
    threads._clock = lambda: clock[0]  # noqa: SLF001 - the simulation's clock
    th.set_override(False)
    queue: list[Job] = []
    cur: Job | None = None
    max_backlog = 0
    paused_min = 0.0
    gentle_min = 0.0  # computing during a call in the gentle mode
    max_wait = 0.0
    retention_s = retention_days * DAY

    def urgent(j: Job, now: float) -> bool:
        return retention_rule and now - j.rec.start >= retention_s - URGENT_MARGIN_S

    def backlog() -> th.Backlog:
        jobs = ([cur] if cur is not None else []) + queue
        if not jobs:
            return th.Backlog()
        now = clock[0]
        return th.Backlog(len(jobs), max(now - j.rec.end for j in jobs), sum(1 for j in jobs if urgent(j, now)))

    th.set_backlog_source(backlog)
    th.set_backlog_limit(backlog_limit_h)

    def is_awake(now: float) -> bool:
        return any(a <= now < b for a, b in awake)

    def current(m: str) -> th.Throttle:
        return th.current(m, NOTEBOOK)

    end = days * DAY + 2 * DAY  # two more days (awake all day, no calls) to see whether everything drains
    awake.append((days * DAY + 8 * 3600, end))
    now = 0.0
    try:
        while now < end:
            clock[0] = now
            rec_on = any(r.start <= now < r.end for r in recs)
            call_on = detection and any(s - 60 <= now < e + 60 for s, e in calls)
            if stuck_from is not None and now >= stuck_from:
                call_on = detection
            threads.set_recording_active(rec_on)
            threads.set_call_active(call_on)
            for r in recs:  # a stopped recording is queued (the post-call chain: "Vollständig verarbeiten")
                if r.end <= now < r.end + TICK:
                    speech = r.dur * 0.7
                    queue.append(Job(r, [speech * rtf / 6.0] * 6, r.dur * 0.06))
            max_backlog = max(max_backlog, len(queue) + (1 if cur is not None else 0))
            waiting = ([cur] if cur is not None else []) + queue
            if waiting:
                max_wait = max(max_wait, max(now - j.rec.end for j in waiting))
            if not is_awake(now):
                now += TICK
                continue
            if cur is None and queue:
                first = next((j for j in queue if urgent(j, now)), queue[0])  # urgent first, else FIFO
                queue.remove(first)
                cur = first
            if cur is not None:
                t = current(mode)
                work = TICK
                if t.paused and not cur.worker:  # waits before the stage / after its worker was ended
                    paused_min += TICK / 60
                    now += TICK
                    continue
                if cur.stage in ("transcribe", "diarize"):
                    if not cur.worker:
                        cur.worker, cur.load_left = True, 30.0
                        # WhisperSubprocessTranscriber.thread_plan(gentle=True): 1 lane x GENTLE_THREADS, kept by
                        # the worker even after the call (CTranslate2 cannot change its threads)
                        cur.slow = sticky_gentle and cur.stage == "transcribe" and t.action == th.GENTLE
                        cur.ctl = th.WorkerThrottle(lambda: mode, lanes=2, busy_lanes=1, unload_after_s=unload_after_s,
                                                    set_eff=lambda pid, on: True, clock=lambda: clock[0],
                                                    current_fn=current,
                                                    kind="lanes" if cur.stage == "transcribe" else "pause")
                        if cur.slow and gentle_restart and cur.restarts < GENTLE_RESTARTS_MAX:
                            cur.ctl.restart_when_full_s = GENTLE_RESTART_S
                    ended: list[bool] = []
                    cur.ctl.step(1, lambda line: True, lambda ended=ended: ended.append(True))
                    if ended:  # ended during a long pause / restarted with all threads: finished pieces are kept
                        if cur.ctl.restarted:
                            cur.restarts += 1
                            cur.rec.restarts += 1
                        else:
                            cur.rec.unloads += 1
                        if cur.stage == "transcribe":  # the pieces being decoded start again
                            for ln in cur.lanes:
                                if ln:
                                    cur.rec.restarts_lost_s += ln[0] - ln[1]
                                    cur.pieces.insert(0, ln[0])
                            cur.lanes = [[], []]
                        else:
                            cur.rec.restarts_lost_s += cur.rec.dur * 0.06 - cur.diar
                            cur.diar = cur.rec.dur * 0.06
                        cur.worker = False
                        now += TICK
                        continue
                    if t.paused:
                        paused_min += TICK / 60
                        now += TICK
                        continue
                    speed = gentle_speed if t.action == th.GENTLE else 1.0
                    if t.action == th.GENTLE:
                        gentle_min += TICK / 60
                    if cur.load_left > 0:
                        cur.load_left -= work
                        now += TICK
                        continue
                    if cur.stage == "transcribe":
                        lanes = 1 if t.action in (th.GENTLE, th.REDUCE) or cur.slow else 2
                        if cur.slow:
                            speed = gentle_speed
                        for lane in range(2):
                            ln = cur.lanes[lane]
                            if lane >= lanes:  # switched off: holds its piece (LaneGate.hold)
                                continue
                            if not ln and cur.pieces:
                                size = cur.pieces.pop(0)
                                ln[:] = [size, size]
                            if ln:
                                ln[1] -= work * speed * 0.5  # a lane = about half the PC
                                if ln[1] <= 0:
                                    ln.clear()
                        if not cur.pieces and not any(cur.lanes):
                            cur.stage, cur.worker = "diarize", False
                    else:
                        cur.diar -= work * speed
                        if cur.diar <= 0:
                            cur.stage, cur.worker = "tail", False
                elif cur.stage == "tail":
                    cur.tail -= work
                    if cur.tail <= 0:
                        cur.rec.done_at = now
                        cur = None
            now += TICK
    finally:
        threads._clock = __import__("time").monotonic  # noqa: SLF001
        threads.set_recording_active(False)
        threads.set_call_active(False)
        th.set_backlog_source(None)
        th.set_backlog_limit(12.0)
    delays = [(r.done_at - r.end) if r.done_at is not None else None for r in recs]
    never = [r.idx for r in recs if r.done_at is None]
    done = [d for d in delays if d is not None]
    retention_risk = [r.idx for r in recs if r.done_at is None or r.done_at - r.start > 7 * DAY]
    awake_delays = [d - _asleep_between(awake, r.end, r.done_at) for r, d in zip(recs, delays, strict=True)
                    if d is not None and r.done_at is not None]
    return {"calls": len(recs), "never": never, "worst_delay_h": max(done) / 3600 if done else None,
            "median_delay_h": sorted(done)[len(done) // 2] / 3600 if done else None, "max_backlog": max_backlog,
            "unloads": sum(r.unloads for r in recs), "restarts": sum(r.restarts for r in recs), "lost_min": sum(r.restarts_lost_s for r in recs) / 60,
            "retention_risk": retention_risk, "paused_h": paused_min / 60, "gentle_h": gentle_min / 60,
            "worst_awake_delay_h": max(awake_delays) / 3600 if awake_delays else None,
            "max_wait_h": max_wait / 3600, "timeline": [(r.start, r.end, r.done_at) for r in recs]}


def _asleep_between(awake: list[tuple[float, float]], a: float, b: float) -> float:
    """Seconds between ``a`` and ``b`` in which the laptop slept (lid closed): no limit can help there."""
    total = b - a
    up = sum(max(0.0, min(b, e) - max(a, s)) for s, e in awake)
    return max(0.0, total - up)


VARIANTS: list[tuple[str, dict[str, Any]]] = [
    ("normal evenings", {}),
    ("lid closed right after the last call", {"lid_after_last_call": True}),
    ("lid closed at once, slow PC (rtf 0.6)", {"lid_after_last_call": True, "rtf": 0.6}),
    ("lid closed at once, gentle mode only half as fast", {"lid_after_last_call": True, "gentle_speed": 0.25}),
    ("Teams keeps the mic open from Wednesday 14:00", {"stuck_from": 2 * DAY + 14 * 3600}),
    ("lid closed at once + Teams keeps the mic open from Wednesday", {"lid_after_last_call": True,
                                                                     "stuck_from": 2 * DAY + 14 * 3600}),
    ("two weeks, lid closed at once, Teams keeps the mic open from day 3, mode 'pause'",
     {"days": 14, "lid_after_last_call": True, "stuck_from": 2 * DAY, "mode": "pause"}),
    ("two weeks, lid closed at once, PC twice as slow (rtf 0.6), mode 'pause'",
     {"days": 14, "lid_after_last_call": True, "rtf": 0.6, "mode": "pause"}),
    ("detection off (only recordings count)", {"detection": False}),
    ("unload never (0)", {"unload_after_s": 0.0}),
]


def summary(rs: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rs)
    return {"worst_h": max((r["worst_delay_h"] or 0) for r in rs),
            "median_h": sorted(r["median_delay_h"] or 0 for r in rs)[n // 2],
            "worst_awake_h": max((r["worst_awake_delay_h"] or 0) for r in rs),
            "max_backlog": max(r["max_backlog"] for r in rs), "never": sum(len(r["never"]) for r in rs),
            "retention_risk": sum(len(r["retention_risk"]) for r in rs),
            "gentle_h": sum(r["gentle_h"] for r in rs) / n, "unloads": sum(r["unloads"] for r in rs) / n,
            "restarts": sum(r["restarts"] for r in rs) / n,
            "calls": (min(r["calls"] for r in rs), max(r["calls"] for r in rs))}


SETTINGS: list[tuple[str, dict[str, Any]]] = [
    ("0.4.4", {"backlog_limit_h": 0.0, "retention_rule": False, "gentle_restart": False}),
    ("retention rule", {"backlog_limit_h": 0.0, "gentle_restart": False}),
    ("0.5.0: limit 12 h", {"backlog_limit_h": 12.0, "gentle_restart": False}),
    ("0.5 review fix", {"backlog_limit_h": 12.0}),
]


def report(n: int = 20) -> list[str]:
    out = []
    for label, kw in VARIANTS:
        out.append(f"{label}:")
        for name, setting in SETTINGS:
            s = summary([week(seed, **setting, **kw) for seed in range(n)])
            out.append(f"  {name:18} worst delay {s['worst_h']:5.1f} h (awake time {s['worst_awake_h']:4.1f} h), "
                       f"median {s['median_h']:4.1f} h, max backlog {s['max_backlog']:2d}, never {s['never']}, "
                       f"past retention {s['retention_risk']}, gentle during calls {s['gentle_h']:4.1f} h/week, "
                       f"workers ended {s['unloads']:.1f}/week, restarted {s['restarts']:.1f}/week")
    return out


def main(argv: list[str]) -> int:
    for line in report(int(argv[1]) if len(argv) > 1 else 20):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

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
"""

from __future__ import annotations

import random
import sys
from dataclasses import dataclass, field
from typing import Any

from callrec import throttle as th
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


def week(seed: int = 0, *, lid_after_last_call: bool = False, stuck_from: float | None = None,
         mode: str = "auto", unload_after_s: float = 900.0, rtf: float = 0.3, days: int = 7,
         detection: bool = True) -> dict[str, Any]:
    """Simulate ``days`` days. ``stuck_from``: from this time on Teams keeps an active microphone session
    without a call (a meeting window left open) - for the rest of the week."""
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
            if not is_awake(now):
                now += TICK
                continue
            if cur is None and queue:
                cur = queue.pop(0)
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
                        cur.ctl = th.WorkerThrottle(lambda: mode, lanes=2, busy_lanes=1, unload_after_s=unload_after_s,
                                                    set_eff=lambda pid, on: True, clock=lambda: clock[0],
                                                    current_fn=current,
                                                    kind="lanes" if cur.stage == "transcribe" else "pause")
                    ended: list[bool] = []
                    cur.ctl.step(1, lambda line: True, lambda ended=ended: ended.append(True))
                    if ended:  # ended during a long pause: finished pieces are kept (checkpoint)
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
                    speed = 0.5 if t.action == th.GENTLE else 1.0
                    if cur.load_left > 0:
                        cur.load_left -= work
                        now += TICK
                        continue
                    if cur.stage == "transcribe":
                        lanes = 1 if t.action in (th.GENTLE, th.REDUCE) else 2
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
    delays = [(r.done_at - r.end) if r.done_at is not None else None for r in recs]
    never = [r.idx for r in recs if r.done_at is None]
    done = [d for d in delays if d is not None]
    retention_risk = [r.idx for r in recs if r.done_at is None or r.done_at - r.start > 7 * DAY]
    return {"calls": len(recs), "never": never, "worst_delay_h": max(done) / 3600 if done else None,
            "median_delay_h": sorted(done)[len(done) // 2] / 3600 if done else None, "max_backlog": max_backlog,
            "unloads": sum(r.unloads for r in recs), "lost_min": sum(r.restarts_lost_s for r in recs) / 60,
            "retention_risk": retention_risk, "paused_h": paused_min / 60}


def report(n: int = 20) -> list[str]:
    out = []
    variants: list[tuple[str, dict[str, Any]]] = [
        ("normal evenings", {}),
        ("lid closed right after the last call", {"lid_after_last_call": True}),
        ("lid closed at once, slow PC (rtf 0.6)", {"lid_after_last_call": True, "rtf": 0.6}),
        ("Teams keeps the mic open from Wednesday 14:00", {"stuck_from": 2 * DAY + 14 * 3600}),
        ("detection off (only recordings count)", {"detection": False}),
        ("unload never (0)", {"unload_after_s": 0.0}),
    ]
    for label, kw in variants:
        rs = [week(seed, **kw) for seed in range(n)]
        worst = max((r["worst_delay_h"] or 0) for r in rs)
        med = sorted(r["median_delay_h"] or 0 for r in rs)[n // 2]
        never = sum(len(r["never"]) for r in rs)
        out.append(f"{label}: calls/week {min(r['calls'] for r in rs)}-{max(r['calls'] for r in rs)}, "
                   f"worst delay {worst:.1f} h, median {med:.1f} h, max backlog {max(r['max_backlog'] for r in rs)}, "
                   f"never processed {never}, workers ended {sum(r['unloads'] for r in rs) / n:.1f}/week "
                   f"(lost {sum(r['lost_min'] for r in rs) / n:.0f} min/week)")
    return out


def main(argv: list[str]) -> int:
    for line in report(int(argv[1]) if len(argv) > 1 else 20):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

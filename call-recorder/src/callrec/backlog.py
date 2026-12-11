"""How many recordings wait for their processing, and for how long (0.5).

Since 0.4.4 the processing pauses during calls on notebooks. On a day full of calls with the lid closed
right after the last one, recordings waited for days (``python -m tests.weeksim``). This module gives the
processing queue's backlog to :mod:`callrec.throttle` (which then lets the gentle mode work through it
during calls, see ``processing.backlog_max_wait_hours``), to the home view and the tray ("3 Aufnahmen
warten, die älteste seit 14 h" with „Jetzt verarbeiten“) and to one notification per day while the limit
is exceeded.

Waiting time: since the end of the recording for its first processing (a recording found unprocessed at
the start of the app keeps its age), since it was queued for anything else (re-transcription). Only jobs
that still need a transcription count - a re-summary does not.

Retention (``[retention]``, default 7 days from the START of a recording, audio and transcript): an
unprocessed recording in the queue is never deleted, but a recording processed only after its retention
age would lose its transcript right after it was made. A waiting recording closer than
:data:`URGENT_MARGIN_S` to that age is "urgent": it goes to the front of the queue and is processed during
calls in every mode (:func:`callrec.throttle.current`).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import date
from typing import Any

from callrec.throttle import Backlog

log = logging.getLogger(__name__)

URGENT_MARGIN_S = 48 * 3600.0  # a recording this close to its retention age is never paused
SHOW_AFTER_S = 3600.0  # the notice appears once the oldest recording has waited this long
CACHE_S = 10.0  # the throttle asks every 2 s per worker: meta.json is read at most this often


def _times(job: Any) -> tuple[float | None, float | None]:
    """(start, end) of the job's recording as epoch seconds (None = unknown)."""
    try:
        rec = job.recording
        started = rec.started_at()
        if started is None:
            return None, None
        start = started.timestamp()
        return start, start + float(rec.duration() or 0.0)
    except Exception:  # noqa: BLE001 - a missing/locked meta.json: the job's own time is used
        return None, None


def needs_transcript(job: Any) -> bool:
    return "transcribe" in (getattr(job, "steps", None) or ())


def job_wait(job: Any, now: float) -> float:
    """Seconds this job's recording has been waiting for its transcript."""
    _start, end = _times(job)
    first = "finalize" in (getattr(job, "steps", None) or ())
    if first and end is not None:
        return max(0.0, now - end)
    return max(0.0, now - float(getattr(job, "submitted_at", now) or now))


def is_urgent(job: Any, now: float, retention_age_s: float | None, margin_s: float = URGENT_MARGIN_S) -> bool:
    """A recording's FIRST processing close to (or past) its retention age - a re-transcription of an old
    recording is never urgent."""
    if retention_age_s is None or "finalize" not in (getattr(job, "steps", None) or ()):
        return False
    start, _end = _times(job)
    if start is None:
        return False
    try:
        from callrec.retention import is_pinned

        if is_pinned(job.recording.load_meta()):  # „Behalten“: never deleted
            return False
    except Exception:  # noqa: BLE001
        pass
    return now - start >= retention_age_s - margin_s


def compute(jobs: list[Any], now: float, retention_age_s: float | None) -> Backlog:
    waiting = [j for j in jobs if needs_transcript(j)]
    if not waiting:
        return Backlog()
    oldest = max(job_wait(j, now) for j in waiting)
    urgent = sum(1 for j in waiting if is_urgent(j, now, retention_age_s))
    return Backlog(len(waiting), oldest, urgent)


def retention_age_s(cfg: Any) -> float | None:
    rt = getattr(cfg, "retention", None)
    if rt is None or not getattr(rt, "enabled", False):
        return None
    try:
        return float(rt.max_age_days) * 86400.0
    except (TypeError, ValueError):
        return None


class BacklogMonitor:
    """Reads the processing queue (current and waiting jobs); cached for :data:`CACHE_S`."""

    def __init__(self, queue: Any, cfg: Callable[[], Any], clock: Callable[[], float] = time.time,
                 cache_s: float = CACHE_S) -> None:
        self.queue = queue
        self.cfg = cfg
        self.clock = clock
        self.cache_s = cache_s
        self._lock = threading.Lock()
        self._cached: tuple[float, Backlog] | None = None

    def jobs(self) -> list[Any]:
        snap = self.queue.snapshot()
        return ([snap.current] if snap.current is not None else []) + list(snap.pending)

    def state(self) -> Backlog:
        now = self.clock()
        with self._lock:
            if self._cached is not None and now - self._cached[0] < self.cache_s:
                return self._cached[1]
        b = compute(self.jobs(), now, retention_age_s(self.cfg()))
        with self._lock:
            self._cached = (now, b)
        return b

    def priority(self, job: Any) -> int:
        """Queue order (lower first): recordings close to the retention age before everything else."""
        return 0 if is_urgent(job, self.clock(), retention_age_s(self.cfg())) else 1

    def install(self) -> None:
        """Register with the throttle and the queue (the running app; tests call the parts directly)."""
        from callrec import throttle

        throttle.set_backlog_source(self.state)
        throttle.set_backlog_limit(float(getattr(getattr(self.cfg(), "processing", None), "backlog_max_wait_hours",
                                                 12.0)))
        if hasattr(self.queue, "set_priority"):
            self.queue.set_priority(self.priority)


def notice(b: Backlog | None = None, limit_s: float | None = None) -> dict[str, Any]:
    """What the home view and the tray show: ``show`` once the oldest recording waited an hour."""
    from callrec import throttle

    b = throttle.backlog() if b is None else b
    limit_s = throttle.backlog_limit_s() if limit_s is None else limit_s
    over = limit_s > 0 and b.waiting > 0 and b.oldest_wait_s >= limit_s
    return {**b.to_dict(), "over_limit": over, "limit_h": round(limit_s / 3600.0, 1),
            "show": b.waiting > 0 and (b.oldest_wait_s >= SHOW_AFTER_S or b.urgent > 0),
            "call": bool(throttle.busy_reason())}


def process_now() -> str:
    """„Jetzt verarbeiten“ in the backlog notice: full speed for the running call (ends with it)."""
    from callrec import throttle

    if throttle.busy_reason():
        throttle.set_override(True)
        return "Die wartenden Aufnahmen werden jetzt mit voller Kraft verarbeitet – nur für diesen Call."
    return "Es läuft kein Call – die wartenden Aufnahmen werden bereits mit voller Kraft verarbeitet."


def _state_path() -> Any:
    from callrec import paths

    return paths.data_dir() / "backlog_notice.json"


class DailyNotice:
    """At most one notification per calendar day while the backlog is over the limit."""

    def __init__(self, today: Callable[[], date] = date.today, path: Any = None) -> None:
        self.today = today
        self.path = path

    def _last(self) -> str:
        try:
            return str(json.loads((self.path or _state_path()).read_text(encoding="utf-8")).get("date", ""))
        except (OSError, ValueError):
            return ""

    def _store(self, day: str) -> None:
        try:
            p = self.path or _state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"date": day}), encoding="utf-8")
        except OSError:
            log.debug("Rückstands-Hinweis nicht gespeichert", exc_info=True)

    def check(self, b: Backlog, limit_s: float, notify: Callable[[str, str], None], mode: str = "auto") -> bool:
        if not (limit_s > 0 and b.waiting > 0 and b.oldest_wait_s >= limit_s):
            return False
        day = self.today().isoformat()
        if self._last() == day:
            return False
        self._store(day)
        notify("Verarbeitung im Rückstand", f"{b.text()}. " + notice_hint(mode))
        return True


def notice_hint(mode: str) -> str:
    m = (mode or "auto").strip().lower()
    if m == "pause":
        return ("Sie werden verarbeitet, sobald kein Call läuft (Einstellung „Anhalten“); „Jetzt verarbeiten“ "
                "rechnet sofort.")
    if m == "auto":
        return "Sie werden jetzt auch während Calls im Sparmodus verarbeitet; „Jetzt verarbeiten“ rechnet sofort " \
               "mit voller Kraft."
    return "„Jetzt verarbeiten“ rechnet sofort mit voller Kraft."

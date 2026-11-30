"""What this process currently holds of the audio stack, and a counter of every audio API call.

Pure Python (no Windows imports), shared by the WASAPI backend, the endpoint probes, the
watchdog and the diagnostics:

* :data:`PA_LOCK` serialises every PortAudio initialise/terminate/open/close in this process.
  PortAudio's ``Pa_Initialize`` is reference counted (``initializationCount_`` in pa_front.c):
  while one instance is alive a second ``PyAudio()`` does not enumerate the devices again, and
  two threads initialising at the same time is not supported by PortAudio at all.
* :data:`REGISTRY` tracks every live backend (= one ``Pa_Initialize``) and every open stream with
  the place in the code that created it, so a leftover can be found, named and closed.
* :data:`API_COUNTER` counts calls into the Windows audio APIs (endpoint enumeration, session
  probes, PortAudio). The tests use it to prove that the idle app makes none.
"""

from __future__ import annotations

import collections
import logging
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

PA_LOCK = threading.RLock()


def creation_site(skip: int = 2, depth: int = 6) -> str:
    """Short call chain of the caller inside callrec ("controller.py:178 _start < app.py:88 toggle")."""
    frames = traceback.extract_stack()[:-skip]
    own = [f for f in frames if ("/callrec/" in f.filename.replace("\\", "/") or "/tests/" in f.filename.replace("\\", "/"))
           and "/audio/registry.py" not in f.filename.replace("\\", "/")]
    chosen = list(reversed(own or frames))[:depth]
    return " < ".join(f"{f.filename.replace(chr(92), '/').rsplit('/', 1)[-1]}:{f.lineno} {f.name}" for f in chosen)


@dataclass
class Resource:
    id: int
    kind: str  # "backend" (one Pa_Initialize) | "stream"
    desc: str
    site: str
    created: float  # time.monotonic()
    created_wall: float  # time.time()
    closer: Callable[[], None] | None = None

    def age_s(self, now: float | None = None) -> float:
        return max(0.0, (time.monotonic() if now is None else now) - self.created)

    def to_dict(self, now: float | None = None) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "desc": self.desc, "site": self.site,
                "age_s": round(self.age_s(now), 1),
                "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.created_wall))}


class AudioRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next = 1
        self._live: dict[int, Resource] = {}
        self.pa_initialized = 0  # PyAudio() instances created by this process (= Pa_Initialize calls)
        self.pa_terminated = 0
        self.forced: list[str] = []  # descriptions of leftovers the watchdog closed

    @property
    def pa_active(self) -> int:
        """PortAudio initialisations of this process that were not terminated yet."""
        return self.pa_initialized - self.pa_terminated

    def add(self, kind: str, desc: str, closer: Callable[[], None] | None = None, site: str = "") -> int:
        with self._lock:
            rid = self._next
            self._next += 1
            self._live[rid] = Resource(rid, kind, desc, site or creation_site(2), time.monotonic(), time.time(),
                                       closer)
            return rid

    def remove(self, rid: int) -> None:
        with self._lock:
            self._live.pop(rid, None)

    def note_init(self) -> None:
        with self._lock:
            self.pa_initialized += 1

    def note_terminate(self) -> None:
        with self._lock:
            self.pa_terminated += 1

    def live(self) -> list[Resource]:
        with self._lock:
            return sorted(self._live.values(), key=lambda r: r.id)

    def force_close_all(self, reason: str) -> list[str]:
        """Close everything that is still open (streams first, then the backends). Never raises."""
        closed = []
        for r in sorted(self.live(), key=lambda r: (r.kind != "stream", r.id)):
            text = f"{r.kind} „{r.desc}“ (erstellt {r.site}, seit {int(r.age_s())} s)"
            log.warning("%s: schließe übrig gebliebene Audio-Ressource %s", reason, text)
            try:
                if r.closer is not None:
                    r.closer()
            except Exception:
                log.exception("Übrig gebliebene Audio-Ressource ließ sich nicht schließen")
            self.remove(r.id)
            closed.append(text)
        with self._lock:
            self.forced.extend(closed)
        return closed

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        return {"live": [r.to_dict(now) for r in self.live()], "pa_initialized": self.pa_initialized,
                "pa_terminated": self.pa_terminated, "pa_active": self.pa_active, "forced": list(self.forced[-10:])}


REGISTRY = AudioRegistry()


@dataclass
class ApiCounter:
    """Calls into the Windows audio APIs made by this process (thread safe)."""

    total: int = 0
    by_op: collections.Counter[str] = field(default_factory=collections.Counter)
    by_endpoint: collections.Counter[str] = field(default_factory=collections.Counter)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, op: str, endpoint: str = "") -> None:
        with self._lock:
            self.total += 1
            self.by_op[op] += 1
            if endpoint:
                self.by_endpoint[endpoint] += 1

    def reset(self) -> None:
        with self._lock:
            self.total = 0
            self.by_op.clear()
            self.by_endpoint.clear()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {"total": self.total, "by_op": dict(self.by_op), "by_endpoint": dict(self.by_endpoint)}


API_COUNTER = ApiCounter()


class LeakWatchdog:
    """Periodic check while NOT recording (cheap: no audio API): nothing of PortAudio may be alive.

    A resource older than ``grace_s`` (an explicit device check takes a few seconds) is logged with
    the place that created it and closed; the UI is told once (``notice`` returns the text once)."""

    def __init__(self, registry: AudioRegistry = REGISTRY, grace_s: float = 120.0) -> None:
        self.registry = registry
        self.grace_s = grace_s
        self._notified = False
        self.checks = 0

    def check(self, busy: bool, now: float | None = None) -> str:
        """``busy``: a recording runs or starts. Returns a notice text ("" = nothing to say)."""
        self.checks += 1
        if busy:
            return ""
        now = time.monotonic() if now is None else now
        stale = [r for r in self.registry.live() if r.age_s(now) >= self.grace_s]
        if not stale:
            return ""
        closed = []
        for r in sorted(stale, key=lambda r: (r.kind != "stream", r.id)):
            text = f"{r.kind} „{r.desc}“ (erstellt {r.site}, seit {int(r.age_s(now))} s)"
            log.warning("Audio-Wächter: übrig gebliebene Ressource ohne Aufnahme, wird geschlossen: %s", text)
            try:
                if r.closer is not None:
                    r.closer()
            except Exception:
                log.exception("Audio-Wächter: Schließen fehlgeschlagen")
            self.registry.remove(r.id)
            closed.append(text)
        self.registry.forced.extend(closed)
        if self._notified:
            return ""
        self._notified = True
        return ("CallRecorder hatte ohne laufende Aufnahme noch ein Audiogerät geöffnet und hat es geschlossen "
                f"({len(closed)} Eintrag/Einträge, Details im Protokoll). Bitte bei Gelegenheit melden.")

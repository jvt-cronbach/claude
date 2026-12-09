"""What the background processing may do while a call or a recording runs (0.4.4).

Up to 0.4.3 the default was "reduce": one of two Whisper lanes kept working (about half the physical
cores, below-normal priority) and the parallel speaker separation (2 threads) was never slowed down.
On a laptop in a Teams video call that is 5 cores of sustained AVX work next to Teams' video encode
and decode: the package power and temperature limit is shared by every core and the integrated GPU,
so the whole SoC clocks down - priorities do not help against that. Measured/derived for a Ryzen 7
7735U (8 cores): 5 busy cores ~ 60-70 % of the package power budget for the whole call.

Modes (``processing.during_call``):

* ``auto`` (default since 0.4.4): ``pause`` on a PC with a battery (notebook - the thermal and power
  budget is shared), ``gentle`` on a PC without one (desktop);
* ``pause``: nothing is computed while a call or a recording runs - between stages, between two
  speech windows of the language detection, between two decoded windows of the transcription and
  inside the speaker separation (its progress callback blocks). A worker paused longer than
  ``processing.unload_after_minutes`` is ended (it holds the model, ~1.6 GB) and the transcription
  continues later from its checkpoint (finished pieces are kept);
* ``gentle``: one lane, idle priority and Windows "efficiency mode" (EcoQoS: lower clock, efficient
  cores) for every worker; a worker started meanwhile uses at most ``GENTLE_THREADS`` threads;
* ``reduce``: the behaviour up to 0.4.3 (one lane at below-normal priority).

"Trotzdem jetzt verarbeiten" (:func:`set_override`) lifts the pause for the current call only: the
override ends as soon as no call or recording runs any more.

A pause that only the call detection holds (Teams has an active microphone session, no recording) lasts at
most :data:`CALL_PAUSE_MAX_S`; after that the processing continues in the gentle mode. A Teams that keeps the
microphone open without a call (a meeting window left open, a Teams bug) would otherwise hold back every
recording for good - nothing in the queue would ever be processed.
"""

from __future__ import annotations

import contextlib
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

MODES = ("auto", "pause", "gentle", "reduce")
GENTLE_THREADS = 2
POWER_CACHE_S = 60.0
CALL_PAUSE_MAX_S = 2 * 3600.0  # see the module doc: a pause held by the call signal alone ends after this

FULL, PAUSE, GENTLE, REDUCE = "full", "pause", "gentle", "reduce"
PAUSED_TEXT = "Verarbeitung pausiert, solange ein Call läuft"

_override = threading.Event()
_lock = threading.Lock()
_power_cache: tuple[float, Any] | None = None
_listeners: list[Callable[[], None]] = []


class WorkerUnloaded(Exception):  # noqa: N818 - not an error: the work continues after the call
    """A worker was ended during a long pause (frees its memory); run it again after the call."""


@dataclass(frozen=True)
class Throttle:
    action: str  # full | pause | gentle | reduce
    reason: str = ""  # "Aufnahme läuft" / "Teams-Anruf läuft" ("" = nothing runs)
    mode: str = "auto"  # configured mode
    resolved: str = PAUSE  # what "auto" means on this PC
    rule: str = ""  # why auto resolved like this (German)
    override: bool = False

    @property
    def paused(self) -> bool:
        return self.action == PAUSE

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "reason": self.reason, "mode": self.mode, "resolved": self.resolved,
                "rule": self.rule, "override": self.override, "text": self.text()}

    def text(self) -> str:
        if self.action == PAUSE:
            return PAUSED_TEXT
        if self.action == GENTLE:
            return "Verarbeitung läuft gedrosselt (Sparmodus), solange ein Call läuft"
        if self.action == REDUCE:
            return "Verarbeitung läuft mit halber Kraft, solange ein Call läuft"
        if self.override and self.reason:
            return "Verarbeitung läuft trotz Call (von Hand)"
        return ""


def _power() -> Any:
    global _power_cache
    now = time.monotonic()
    with _lock:
        if _power_cache is not None and now - _power_cache[0] < POWER_CACHE_S:
            return _power_cache[1]
    from callrec.power import power_state

    st = power_state()
    with _lock:
        _power_cache = (now, st)
    return st


def resolve(mode: str, power: Any = None) -> tuple[str, str]:
    """(pause | gentle | reduce, rule text) for the configured ``mode``."""
    mode = (mode or "auto").strip().lower()
    if mode in (PAUSE, GENTLE, REDUCE):
        return mode, "fest eingestellt"
    p = _power() if power is None else power
    battery = getattr(p, "on_battery", None) is not None  # a system battery exists (notebook/tablet)
    if battery:
        return PAUSE, "Notebook (Akku vorhanden): pausieren"
    return GENTLE, "PC ohne Akku: gedrosselt weiterrechnen"


def busy_reason() -> str:
    from callrec.speakers.threads import busy_reason as reason

    return reason()


LONG_CALL_REASON = "Teams belegt das Mikrofon seit über 2 Stunden"


def current(mode: str, power: Any = None) -> Throttle:
    """What the processing may do right now under ``mode``."""
    from callrec.speakers.threads import call_only_for

    resolved, rule = resolve(mode, power)
    reason = busy_reason()
    if not reason:
        return Throttle(FULL, "", mode, resolved, rule)
    if _override.is_set():
        return Throttle(FULL, reason, mode, resolved, rule, override=True)
    if resolved == PAUSE and call_only_for() >= CALL_PAUSE_MAX_S:
        return Throttle(GENTLE, LONG_CALL_REASON, mode, resolved, rule)
    return Throttle(resolved, reason, mode, resolved, rule)


def set_override(on: bool = True) -> None:
    """ "Trotzdem jetzt verarbeiten": full speed for the current call (ends with it). Only while a call or a
    recording runs - set in between (a stale button, the tray menu), it would otherwise hold for the whole
    NEXT call, at full load."""
    if on and not busy_reason():
        log.info("Trotzdem jetzt verarbeiten: es läuft kein Call - nichts zu tun")
        _notify()
        return
    if on:
        _override.set()
        log.info("Verarbeitung: trotz laufendem Call von Hand fortgesetzt")
    else:
        _override.clear()
    _notify()


def override_active() -> bool:
    return _override.is_set()


def busy_changed(busy: bool) -> None:
    """Called by the call/recording signals: the override ends with the call."""
    if not busy and _override.is_set():
        _override.clear()
        log.info("Call vorbei: Verarbeitung wieder nach Einstellung")
    _notify()


def add_listener(fn: Callable[[], None]) -> None:
    _listeners.append(fn)


def _notify() -> None:
    for fn in list(_listeners):
        with contextlib.suppress(Exception):
            fn()


# -- worker processes: priority and Windows efficiency mode -----------------------------------------
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
ProcessPowerThrottling = 4  # PROCESS_INFORMATION_CLASS
PROCESS_SET_INFORMATION = 0x0200
IDLE_PRIORITY_CLASS = 0x40
BELOW_NORMAL_PRIORITY_CLASS = 0x4000


def power_throttling_struct(on: bool) -> tuple[int, int, int]:
    """PROCESS_POWER_THROTTLING_STATE (Version, ControlMask, StateMask): ``on`` = EcoQoS (Windows 11
    "Effizienzmodus": lower clock, efficient cores); off = explicitly NOT throttled (HighQoS: control bit
    set, state bit cleared) - a worker must compute at full speed again after the call."""
    return (PROCESS_POWER_THROTTLING_CURRENT_VERSION, PROCESS_POWER_THROTTLING_EXECUTION_SPEED,
            PROCESS_POWER_THROTTLING_EXECUTION_SPEED if on else 0)


def _descendants(pid: int) -> list[int]:
    """Child processes of ``pid`` (all levels). On Windows the worker command's ``python.exe`` of a venv is
    the venv launcher, which starts the real interpreter as its CHILD: priority and efficiency mode set on
    the launcher alone never reach the process that computes (a priority class is not inherited later)."""
    try:
        import psutil

        return [int(c.pid) for c in psutil.Process(pid).children(recursive=True)]
    except Exception:  # noqa: BLE001 - gone meanwhile / no rights
        return []


def set_efficiency(pid: int, on: bool) -> bool:
    """Idle priority + EcoQoS for a worker and its child processes (``on``), else below-normal priority
    and EcoQoS explicitly off. Windows only (``SetPriorityClass`` / ``SetProcessInformation(
    ProcessPowerThrottling)``, Windows 10 1709+; EcoQoS takes effect from Windows 11). Elsewhere: nice 19 / 5."""
    ok = _set_one(pid, on)
    for child in _descendants(pid):
        ok = _set_one(child, on) and ok
    return ok


def _set_one(pid: int, on: bool) -> bool:
    if sys.platform != "win32":
        try:
            import psutil

            psutil.Process(pid).nice(19 if on else 5)
            return True
        except Exception:  # noqa: BLE001 - lowering a priority back is not allowed without rights
            return False
    try:
        import ctypes
        from ctypes import wintypes

        class _State(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG), ("StateMask", wintypes.ULONG)]

        k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.SetPriorityClass.restype = wintypes.BOOL
        k.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k.SetProcessInformation.restype = wintypes.BOOL
        k.SetProcessInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        h = k.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
        if not h:
            return False
        try:
            ok = bool(k.SetPriorityClass(h, IDLE_PRIORITY_CLASS if on else BELOW_NORMAL_PRIORITY_CLASS))
            st = _State(*power_throttling_struct(on))
            ok = bool(k.SetProcessInformation(h, ProcessPowerThrottling, ctypes.byref(st), ctypes.sizeof(st))) and ok
            return ok
        finally:
            k.CloseHandle(h)
    except Exception:  # noqa: BLE001 - an optimisation only
        log.debug("Effizienzmodus für %s nicht setzbar", pid, exc_info=True)
        return False


class WorkerThrottle:
    """Parent side, one per worker process: applies the throttle while it runs (control thread).

    ``send(line)`` writes a control line (``LANES n`` / ``PAUSE`` / ``RESUME``); ``lanes`` = the lanes
    the worker runs with (1 for the speaker separation). Polls every ``poll_s``. A worker paused longer
    than ``unload_after_s`` is ended (``unloaded`` = True; the caller continues later)."""

    def __init__(self, mode: Callable[[], str], *, lanes: int = 1, busy_lanes: int = 1, kind: str = "lanes",
                 unload_after_s: float = 0.0, set_eff: Callable[[int, bool], bool] = set_efficiency,
                 clock: Callable[[], float] = time.monotonic, report: Callable[[Throttle], None] = lambda t: None,
                 current_fn: Callable[[str], Throttle] | None = None) -> None:
        self.mode = mode
        self.lanes = lanes
        self.busy_lanes = busy_lanes
        self.kind = kind  # "lanes" (Whisper: LANES n) | "pause" (speaker separation: PAUSE/RESUME)
        self.unload_after_s = unload_after_s
        self.set_eff = set_eff
        self.clock = clock
        self.report = report
        self.current_fn = current_fn or (lambda m: current(m))
        self.sent: str | None = None
        self.efficient: bool | None = None
        self._reapply = 0
        self.paused_since: float | None = None
        self.unloaded = False
        self.last: Throttle | None = None

    def wanted(self, t: Throttle) -> str:
        if self.kind == "pause":
            return "PAUSE" if t.paused else "RESUME"
        if t.action == PAUSE:
            n = 0
        elif t.action in (GENTLE, REDUCE):
            n = min(self.lanes, max(1, self.busy_lanes))
        else:
            n = self.lanes
        return f"LANES {n}"

    def initial(self) -> str:
        return self.wanted(self.current_fn(self.mode()))

    def step(self, pid: int, send: Callable[[str], bool], terminate: Callable[[], None]) -> bool:
        """One poll; False = stop polling (worker gone or ended for unloading)."""
        t = self.current_fn(self.mode())
        self.last = t
        line = self.wanted(t)
        if line != self.sent:
            if not send(line):
                return False
            if self.sent is not None or line not in ("RESUME", f"LANES {self.lanes}"):
                log.info("Arbeitsprozess %s: %s (%s)", pid, line, t.reason or "kein Call")
            self.sent = line
            self.report(t)
        eff = t.action in (GENTLE, PAUSE)
        if eff != self.efficient or self._reapply > 0:
            # applied once more on the next poll: the venv launcher starts the real interpreter a moment after
            # the worker process itself (set_efficiency also reaches the launcher's children)
            self._reapply = 1 if eff != self.efficient else self._reapply - 1
            self.set_eff(pid, eff)
            self.efficient = eff
        now = self.clock()
        if t.paused:
            if self.paused_since is None:
                self.paused_since = now
            elif self.unload_after_s > 0 and now - self.paused_since >= self.unload_after_s:
                log.info("Arbeitsprozess %s seit %.0f min pausiert - wird beendet, um Arbeitsspeicher freizugeben; "
                         "es geht nach dem Call an derselben Stelle weiter", pid, (now - self.paused_since) / 60)
                self.unloaded = True
                terminate()
                return False
        else:
            self.paused_since = None
        return True

    def run(self, proc: Any, poll_s: float = 2.0) -> None:
        """Control thread body for :func:`callrec.asr.transcriber.run_child`."""
        from callrec.children import write_line

        def terminate() -> None:
            with contextlib.suppress(Exception):
                proc.terminate()

        while proc.poll() is None:
            if not self.step(int(proc.pid), lambda line: write_line(proc, line), terminate):
                return
            end = time.monotonic() + poll_s
            while time.monotonic() < end and proc.poll() is None:
                time.sleep(min(0.25, poll_s))


def wait_until_allowed(mode: str, should_cancel: Callable[[], bool], on_wait: Callable[[Throttle], None],
                       poll_s: float = 5.0, sleep: Callable[[float], None] = time.sleep,
                       current_fn: Callable[[str], Throttle] | None = None) -> None:
    """Block while the processing is paused (``mode`` resolves to pause and a call runs)."""
    cur = current_fn or current
    while True:
        t = cur(mode)
        if not t.paused:
            return
        on_wait(t)
        if should_cancel():
            return
        sleep(poll_s)

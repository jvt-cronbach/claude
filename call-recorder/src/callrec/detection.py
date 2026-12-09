"""Call detection in the running app: when may it ask "Call erkannt – aufnehmen?" - and what it touches.

Modes (``[detection] mode``, ``enabled = false`` = "off"):

* ``audio`` (default) - per round, cheapest first:
    1. a process listing (psutil, no audio API): is a Teams process running? If not, nothing else
       happens; the next look is ``idle_interval_s`` later (default 60 s).
    2. only while Teams runs: the session list of the ONE endpoint a call uses - the Windows
       default capture device for communications (role eCommunications) - plus the endpoints on
       which Teams was seen during a recording (remembered across runs, at most three). The
       console/multimedia default (often the internal microphone array) is NOT probed unless it
       is itself the communications default. Every ``poll_interval_s`` (default 15 s); the
       first "active" is confirmed 3 s later (the reminder needs two in a row).
  The endpoint is resolved once and re-resolved when the communications default changes (its id
  is compared each round - one ``GetDefaultAudioEndpoint``, no property store); its friendly name
  is read once (one property). Nothing is probed while recording (the auto-stop watches the
  recording's endpoint), for 30 s after the PC resumed from sleep, and never two probes at once.
* ``calendar_only`` - no audio API at all; reminders only for online meetings from the calendar.
* ``off`` - no reminder; the thread is not running.

Coverage trade-off of ``audio``: if Teams is set to a specific microphone that is NOT the Windows
communications default (Teams › Einstellungen › Geräte), its session is only seen after Teams was
once seen on that device during a recording (remembered then). The calendar reminder needs no
audio at all and covers scheduled online meetings either way.

Why polling and not ``IAudioSessionNotification``: pycaw's callback classes need a COM
multi-threaded apartment for the whole process (``sys.coinit_flags = 0`` before comtypes is
imported - pycaw/callbacks.py), while the GUI threads (Tk, WinForms/WebView2) need single-threaded
apartments; the notification only reports NEW sessions (Teams keeps an inactive session between
calls, so a call start is a state change that needs an ``IAudioSessionEvents`` registration on
every existing session); and registrations silently die on device changes, sleep and audio
service restarts. A poll of one endpoint every 15 s, only while Teams runs, heals itself on the
next round and is easy to count and test.
"""

from __future__ import annotations

import contextlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from callrec.audio.endpoints import E_CAPTURE, E_COMMUNICATIONS, PROBE_LOCK, SESSION_ACTIVE, call_app_family
from callrec.detect import CallDetector

log = logging.getLogger(__name__)

MODES = ("audio", "calendar_only", "off")
RESUME_PAUSE_S = 30.0
CONFIRM_DELAY_S = 3.0
# review of 0.4.4: a failed probe (Bluetooth profile switch, audio service restart) is "unknown" - it keeps the
# "call active" signal for this many rounds instead of dropping it: dropping it resumed the paused processing
# for a few seconds mid-call and ended a "Trotzdem jetzt verarbeiten" of the user
UNKNOWN_KEEP_ROUNDS = 3
CALENDAR_INTERVAL_S = 300.0
REMEMBER_MAX = 3


def effective_mode(cfg: Any) -> str:
    d = cfg.detection
    if not d.enabled:
        return "off"
    return d.mode if d.mode in MODES else "audio"


# ---------------------------------------------------------------------------
# sleep / resume (no audio API)
# ---------------------------------------------------------------------------
class SleepClock:
    """Detects a suspend/resume of the PC between two calls of :meth:`slept`.

    Windows: ``GetTickCount64`` counts the time asleep, ``QueryUnbiasedInterruptTime`` does not -
    their difference grows exactly by the time the PC slept (independent of wall-clock changes).
    Elsewhere: the wall clock advanced much more than the monotonic clock."""

    def __init__(self, reader: Callable[[], float] | None = None, threshold_s: float = 2.0) -> None:
        self.reader = reader or _default_sleep_reader()
        self.threshold_s = threshold_s
        self._last: float | None = None

    def slept(self) -> float:
        """Seconds slept since the last call (0 = none)."""
        try:
            v = float(self.reader())
        except Exception:  # noqa: BLE001 - a missing API must not stop the detection
            return 0.0
        last, self._last = self._last, v
        if last is None:
            return 0.0
        d = v - last
        return d if d >= self.threshold_s else 0.0


def _default_sleep_reader() -> Callable[[], float]:
    if sys.platform == "win32":
        import ctypes

        k32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        k32.QueryUnbiasedInterruptTime.argtypes = [ctypes.POINTER(ctypes.c_ulonglong)]

        def read() -> float:
            unbiased = ctypes.c_ulonglong(0)
            k32.QueryUnbiasedInterruptTime(ctypes.byref(unbiased))
            return k32.GetTickCount64() / 1000.0 - unbiased.value / 1e7

        return read
    return lambda: time.time() - time.monotonic()


# ---------------------------------------------------------------------------
# endpoints on which Teams was seen during a recording (remembered across runs)
# ---------------------------------------------------------------------------
class RememberedEndpoints:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self._lock = threading.Lock()

    def load(self) -> list[dict[str, str]]:
        if self.path is None:
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            items = data.get("teams_endpoints") or []
            return [i for i in items if isinstance(i, dict) and i.get("id")][:REMEMBER_MAX]
        except (OSError, ValueError, AttributeError):
            return []

    def ids(self) -> list[str]:
        return [str(i["id"]) for i in self.load()]

    def remember(self, endpoint_id: str, name: str = "") -> None:
        if self.path is None or not endpoint_id:
            return
        with self._lock:
            items = [i for i in self.load() if i.get("id") != endpoint_id]
            items.insert(0, {"id": endpoint_id, "name": name,
                             "seen_at": datetime.now().astimezone().isoformat(timespec="seconds")})
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps({"teams_endpoints": items[:REMEMBER_MAX]}, ensure_ascii=False,
                                                indent=2), encoding="utf-8")
            except OSError:
                log.debug("Gemerkte Teams-Geräte nicht gespeichert", exc_info=True)

    def forget_all(self) -> None:
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.unlink()


def remembered_endpoints() -> RememberedEndpoints:
    from callrec import paths

    return RememberedEndpoints(paths.data_dir() / "audio-endpoints.json")


# ---------------------------------------------------------------------------
# the service
# ---------------------------------------------------------------------------
@dataclass
class DetectionStats:
    mode: str = "off"
    state: str = "aus"  # what it is doing now, German
    rounds: int = 0
    process_checks: int = 0
    probes: int = 0
    probe_errors: int = 0
    last_probe_at: str = ""
    last_result: str = ""
    last_error: str = ""
    last_resume_at: str = ""
    endpoints: list[dict[str, str]] = field(default_factory=list)  # [{id, name, why}]
    interval_s: float = 0.0
    teams_running: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


class DetectionService:
    """Runs the reminder logic on its own thread; start/stop at runtime (settings take effect at once).

    ``post_prompt(prompt)`` is called (from this thread) when the user should be asked.
    ``api_factory()`` creates the read-only Core Audio access (:class:`callrec.audio.endpoints.CoreAudio`)
    in this thread; it is only called when a Teams process runs in mode ``audio``."""

    def __init__(
        self,
        cfg: Any,
        controller: Any,
        post_prompt: Callable[[Any], None],
        *,
        api_factory: Callable[[], Any] | None = None,
        family: Callable[[list[str]], dict[int, str]] | None = None,
        thread_context: Callable[[], contextlib.AbstractContextManager[None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep_clock: SleepClock | None = None,
        remembered: RememberedEndpoints | None = None,
        set_call_active: Callable[[bool], None] | None = None,
        on_call_suspected: Callable[[], None] = lambda: None,
    ) -> None:
        self.cfg = cfg
        self.controller = controller
        self.post_prompt = post_prompt
        self.api_factory = api_factory or _real_api
        self.family = family or (lambda names: call_app_family(names))
        self.thread_context = thread_context or _com_context
        self.clock = clock
        self.wall = wall
        self.sleep_clock = sleep_clock or SleepClock()
        self.remembered = remembered if remembered is not None else RememberedEndpoints(None)
        self.set_call_active = set_call_active or _set_call_active
        self.on_call_suspected = on_call_suspected
        self.stats = DetectionStats()
        self.detector = CallDetector(cooldown=timedelta(minutes=cfg.detection.cooldown_minutes))
        self._api: Any = None
        self._ctx: Any = None
        self._comm_id: str | None = None
        self._names: dict[str, str] = {}
        self._events: list[Any] = []
        self._last_calendar = float("-inf")
        self._resumed_at = float("-inf")
        self._active_rounds = 0
        self._unknown_rounds = 0
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._lock = threading.Lock()

    # -- lifecycle (any thread) -------------------------------------------------
    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def apply_config(self) -> None:
        """Start or stop the thread for the current configuration (called after saving the settings)."""
        mode = effective_mode(self.cfg)
        with self._lock:
            if mode == "off":
                self._stop_locked()
                self.stats.mode, self.stats.state = "off", "aus"
                self.set_call_active(False)
                return
            if self.running:
                self._wake.set()  # take the new mode/interval at once
                return
            self._stop = threading.Event()
            self._wake = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(self._stop, self._wake), name="detect",
                                            daemon=True)
            self._thread.start()

    start = apply_config

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()

    def _stop_locked(self) -> None:
        t = self._thread
        self._stop.set()
        self._wake.set()
        if t is not None and t is not threading.current_thread():
            t.join(timeout=10)
        self._thread = None

    def _run(self, stop: threading.Event, wake: threading.Event) -> None:
        log.info("Call-Erkennung gestartet (Modus %s)", effective_mode(self.cfg))
        try:
            while not stop.is_set():
                try:
                    delay = self.step()
                except Exception:  # never let the reminder thread die
                    log.exception("Call-Erkennung: Runde fehlgeschlagen")
                    self._release_api()
                    delay = 60.0
                wake.wait(delay)
                wake.clear()
        finally:
            self._release_api()
            if self._ctx is not None:
                with contextlib.suppress(Exception):
                    self._ctx.__exit__(None, None, None)
                self._ctx = None
            log.info("Call-Erkennung beendet")

    # -- one round (the detection thread; tests call it directly) ---------------
    def step(self) -> float:
        cfg = self.cfg
        d = cfg.detection
        mode = effective_mode(cfg)
        now = self.clock()
        st = self.stats
        st.mode = mode
        st.rounds += 1
        if mode == "off":
            st.state = "aus"
            self._release_api()
            return 3600.0
        slept = self.sleep_clock.slept()
        if slept:
            self._resumed_at = now
            st.last_resume_at = self.wall().astimezone().isoformat(timespec="seconds")
            log.info("Call-Erkennung: Ruhezustand erkannt (%.0f s) - Pause für %.0f s", slept, RESUME_PAUSE_S)
            self._release_api()  # COM objects from before the sleep may point to vanished devices
            self._active_rounds = 0
        if now - self._resumed_at < RESUME_PAUSE_S:
            st.state = "Pause nach dem Aufwachen aus dem Ruhezustand"
            return max(1.0, RESUME_PAUSE_S - (now - self._resumed_at))
        events = self._calendar(now) if d.calendar_reminder else []
        recording = bool(self.controller.is_recording)
        active = False
        teams: bool | None = False  # for the reminder logic; None = unknown (state kept)
        interval = float(d.poll_interval_s)
        if mode == "calendar_only":
            st.state = "nur Kalender (keine Audio-Abfrage)"
            st.endpoints = []
            self._release_api()
            self.set_call_active(False)
            interval = max(interval, 30.0)
        elif recording:
            st.state = "Aufnahme läuft – die Erkennung pausiert (das Aufnahme-Ende prüft das Aufnahmegerät)"
            self._release_api()
            # not probed: keep "call seen" (as the probe during a recording did up to 0.4.1), so a stop in
            # the middle of the call does not trigger "Call erkannt – aufnehmen?" a few seconds later
            self.detector.assume_active()
            teams = None
        else:
            st.process_checks += 1
            family = self.family(list(d.teams_processes))
            st.teams_running = bool(family)
            if not family:
                st.state = "Teams läuft nicht – keine Audio-Abfrage"
                self._release_api()
                self._active_rounds = 0
                self._unknown_rounds = 0
                interval = float(d.idle_interval_s)
            else:
                res = self._probe(family)
                if res is None:  # another probe running / error: unknown, try again next round
                    active = False
                    teams = None  # unknown: neither a new call nor the end of one (Bluetooth switch ...)
                    self._unknown_rounds += 1
                else:
                    active = res
                    teams = res
                    self._unknown_rounds = 0
                self._active_rounds = self._active_rounds + 1 if active else 0
                if active and self._active_rounds == 1:
                    self.on_call_suspected()
                    interval = CONFIRM_DELAY_S
                st.state = "Teams läuft – Abfrage des Kommunikationsgeräts"
            # unknown for a round or two: the processing keeps its state (see UNKNOWN_KEEP_ROUNDS)
            if not res_unknown_keeps(self._unknown_rounds if family else 0):
                self.set_call_active(active)
        st.interval_s = interval
        prompt = self.detector.update(self.wall(), teams, recording, events)
        if prompt is not None:
            log.info("Erinnerung: %s", prompt.reason)
            self.post_prompt(prompt)
        return interval

    def _calendar(self, now: float) -> list[Any]:
        cal = getattr(self.controller, "calendar", None)
        if cal is None or getattr(cal, "source", None) is None:
            return []
        if now - self._last_calendar >= CALENDAR_INTERVAL_S:
            self._last_calendar = now
            try:
                self._events = list(cal.upcoming_online_meetings())
            except Exception:
                log.debug("Kalenderabfrage fehlgeschlagen", exc_info=True)
        return self._events

    # -- the probe ----------------------------------------------------------------
    def _ensure_api(self) -> Any:
        if self._api is None:
            if self._ctx is None:
                ctx = self.thread_context()
                ctx.__enter__()
                self._ctx = ctx
            self._api = self.api_factory()
        return self._api

    def _release_api(self) -> None:
        api, self._api = self._api, None
        self._comm_id = None
        if api is not None:
            with contextlib.suppress(Exception):
                api.release()

    def targets(self, api: Any) -> list[tuple[str, str]]:
        """[(endpoint id, why)] - the communications default, then remembered Teams endpoints."""
        out: list[tuple[str, str]] = []
        cid = api.default_id(E_CAPTURE, E_COMMUNICATIONS)
        if cid != self._comm_id:
            if self._comm_id is not None:
                log.info("Call-Erkennung: Standardgerät für Kommunikation hat gewechselt")
                api.forget(self._comm_id)
            self._comm_id = cid
        if cid:
            out.append((cid, "Windows-Standardgerät für Kommunikation"))
        for rid in self.remembered.ids():
            if rid == cid or any(rid == o[0] for o in out):
                continue
            try:
                if api.state(rid) != 1:
                    continue
            except Exception:
                continue
            out.append((rid, "Teams wurde hier bei einer Aufnahme gesehen"))
        return out

    def _name(self, api: Any, eid: str) -> str:
        if eid not in self._names:
            try:
                self._names[eid] = api.friendly_name(eid)
            except Exception:
                self._names[eid] = eid
        return self._names[eid]

    def _probe(self, family: dict[int, str]) -> bool | None:
        st = self.stats
        if not PROBE_LOCK.acquire(timeout=1.0):
            return None
        try:
            api = self._ensure_api()
            targets = self.targets(api)
            st.endpoints = [{"id": eid, "name": self._name(api, eid), "why": why} for eid, why in targets]
            st.probes += 1
            st.last_probe_at = self.wall().astimezone().isoformat(timespec="seconds")
            found = []
            for eid, _why in targets:
                for s in api.sessions(eid):
                    if s.pid in family and s.state == SESSION_ACTIVE:
                        found.append(f"{family[s.pid]} (PID {s.pid}) auf {self._name(api, eid)}")
            st.last_result = ("aktiv: " + "; ".join(found)) if found else "keine aktive Teams-Sitzung"
            st.last_error = ""
            return bool(found)
        except Exception as exc:  # device vanished (Bluetooth profile switch), audio service restart ...
            st.probe_errors += 1
            st.last_error = str(exc)[:300]
            log.debug("Call-Erkennung: Abfrage fehlgeschlagen", exc_info=True)
            self._release_api()
            return None
        finally:
            PROBE_LOCK.release()


def res_unknown_keeps(unknown_rounds: int) -> bool:
    return 0 < unknown_rounds <= UNKNOWN_KEEP_ROUNDS


def _real_api() -> Any:
    from callrec.audio.endpoints import CoreAudio

    return CoreAudio()


def _com_context() -> contextlib.AbstractContextManager[None]:
    if sys.platform != "win32":
        return contextlib.nullcontext()
    from callrec.audio.wasapi import com_initialized

    return com_initialized()


def _set_call_active(active: bool) -> None:
    from callrec.speakers.threads import set_call_active

    set_call_active(active)

"""Follows the call app's devices during a recording and warns when a track records nothing (0.4.3).

:class:`RouteRunner` is driven by the auto-stop thread (one thread with COM for every probe during a
recording, see :class:`callrec.autostop.AutoStopRunner`): every ``probe_interval_s`` it reads where
the call app captures and renders (:func:`callrec.audio.endpoints.read_topology` - all active endpoints
and the call app's sessions with state and peak meter, read-only, no ``IAudioClient``), feeds the
tracks' signal state into :class:`callrec.audio.routing.RouteGuard` and carries out its decisions:

* a switch runs on the UI thread through :meth:`callrec.controller.Controller.switch_device` (the
  thread that opened the streams);
* a warning is shown in the main window and the recording indicator (with "Umschalten") and once as a
  tray notification (optionally with a system sound);
* everything is kept for meta.json ``recording.route`` (:meth:`RouteRunner.info`).
"""

from __future__ import annotations

import contextlib
import functools
import logging
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from callrec.audio.devices import base_name
from callrec.audio.routing import CONVERSATION_WINDOW_S, Observation, RouteGuard, Switch

log = logging.getLogger(__name__)


class TopologyProbe:
    """Windows: the topology for the calling thread (COM initialised by the caller)."""

    def __init__(self, process_names: Callable[[], list[str]]) -> None:
        self.process_names = process_names
        self._api: Any = None

    def __call__(self) -> Any:
        from callrec.audio.endpoints import PROBE_LOCK, CoreAudio, read_topology

        if not PROBE_LOCK.acquire(timeout=1.0):
            return None
        try:
            if self._api is None:
                self._api = CoreAudio()
            return read_topology(self._api, self.process_names())
        except Exception:
            log.debug("Geräte der Anruf-App nicht lesbar", exc_info=True)
            self.release()
            return None
        finally:
            PROBE_LOCK.release()

    def release(self) -> None:
        api, self._api = self._api, None
        if api is not None:
            with contextlib.suppress(Exception):
                api.release()


def _beep() -> None:
    if sys.platform == "win32":
        with contextlib.suppress(Exception):
            import winsound

            winsound.MessageBeep(0x30)  # MB_ICONEXCLAMATION


class RouteRunner:
    def __init__(self, cfg: Callable[[], Any], controller: Any, post: Callable[[Callable[[], object]], None],
                 notify: Callable[[str, str], None] = lambda t, m: None, probe: Callable[[], Any] | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 wall: Callable[[], datetime] = lambda: datetime.now(UTC),
                 probe_interval_s: float = 2.0, beep: Callable[[], None] = _beep) -> None:
        self.cfg = cfg  # -> the AudioConfig
        self.controller = controller
        self.post = post
        self.notify = notify
        self.attention: Callable[[], None] = lambda: None
        self.probe = probe
        self.clock = clock
        self.wall = wall
        self.probe_interval_s = probe_interval_s
        self.beep = beep
        self._lock = threading.RLock()
        self._session = 0
        self._guard: RouteGuard | None = None
        self._last_probe = float("-inf")
        self._notified: set[tuple[str, str]] = set()
        self._probe_used = False
        self._infos: dict[int, dict[str, Any]] = {}

    # -- helpers ---------------------------------------------------------------------------------
    def _devices(self) -> dict[str, tuple[str, str]]:
        out: dict[str, tuple[str, str]] = {}
        for track, dev in (self.controller.current_devices() or {}).items():
            out[track] = (str(getattr(dev, "endpoint_id", "") or ""), base_name(str(getattr(dev, "name", ""))))
        return out

    def _new_guard(self) -> RouteGuard:
        a = self.cfg()
        cur = self._devices()
        return RouteGuard(current={"mic": cur.get("mic", ("", "")), "remote": cur.get("remote", ("", ""))},
                          auto={"mic": a.mic_device.strip().lower() == "auto",
                                "remote": a.loopback_device.strip().lower() == "auto"},
                          follow=bool(a.follow_call_app), alert_after_s=float(a.remote_silence_alert_s), wall=self.wall)

    def release(self) -> None:
        release = getattr(self.probe, "release", None)
        if callable(release):
            with contextlib.suppress(Exception):
                release()

    # -- one round (auto-stop thread) ------------------------------------------------------------
    def step(self) -> list[Switch]:
        c = self.controller
        if not c.is_recording:
            with self._lock:
                if self._guard is not None and self._session:
                    self._guard.finish(self._last_elapsed)
                    self._infos[self._session] = self._guard.info()
                self._session = 0
                self._guard = None
            if self._probe_used:
                self._probe_used = False
                self.release()
            return []
        session = c.session_id
        now = self.clock()
        with self._lock:
            if session != self._session:
                self._session = session
                self._guard = self._new_guard()
                self._last_probe = float("-inf")
                self._notified = set()
        topo = None
        failed = False
        if self.probe is not None and now - self._last_probe >= self.probe_interval_s:
            self._last_probe = now
            self._probe_used = True
            try:
                topo = self.probe()
            except Exception:
                log.debug("Gerätewahl: Abfrage fehlgeschlagen", exc_info=True)
                topo = None
            failed = topo is None
        elif self.probe is not None:
            return []  # the guard decides on fresh topologies only (silence alone is checked with them)
        rec = getattr(c, "recorder", None)
        sil = c.silence_durations()
        talk = rec.talk_seconds("mic", CONVERSATION_WINDOW_S) if rec is not None and hasattr(rec, "talk_seconds") else 0.0
        dead = rec.dead_durations() if rec is not None and hasattr(rec, "dead_durations") else {}
        elapsed = c.elapsed()
        obs = Observation(elapsed_s=elapsed, silent_s=dict(sil), mic_talk_s=talk, dead_s=dead, topology=topo,
                          probe_failed=failed)
        with self._lock:
            guard = self._guard
            if guard is None or session != self._session:
                return []
            self._last_elapsed = elapsed
            switches = guard.update(obs)
            alerts = list(guard.alerts.values())
        for sw in switches:
            log.info("Gerätewahl: %s auf %s umschalten (%s)", sw.track, sw.name, sw.reason)
            self.post(functools.partial(self._do_switch, session, sw))
        for al in alerts:
            key = (al.track, al.target_id or al.headline.split(" seit ")[0])
            if key in self._notified:
                continue
            self._notified.add(key)
            log.warning("Aufnahme-Warnung: %s", al.headline)
            self.notify("Achtung: " + al.headline.split(" – ")[0], f"{al.headline}. {al.detail}")
            self.attention()
            if bool(getattr(self.cfg(), "alert_sound", False)):
                self.beep()
        return switches

    _last_elapsed = 0.0

    # -- UI thread -------------------------------------------------------------------------------
    def _do_switch(self, session: int, sw: Switch) -> None:
        try:
            ok, msg = self.controller.switch_device(sw.track, sw.endpoint_id, sw.name, session=session,
                                                    reason=sw.reason, by=sw.by)
        except Exception as exc:  # never leave the guard waiting for a switch that will not report back
            log.exception("Gerätewahl: Umschalten fehlgeschlagen")
            ok, msg = False, str(exc) or type(exc).__name__
        with self._lock:
            guard = self._guard
            if guard is None or session != self._session:
                return
            guard.switched(sw, ok, self.controller.elapsed(), msg)
            if ok:  # a new initialisation may also have changed the other track (device gone meanwhile)
                for track, cur in self._devices().items():
                    if cur[0]:
                        guard.current[track] = cur
        what = "Mikrofon" if sw.track == "mic" else "Gegenseite"
        if ok:
            self.notify(f"{what}: Gerät gewechselt", f"Aufgenommen wird jetzt „{sw.name}“ ({sw.reason}).")
        else:
            self.notify("Problem bei der Aufnahme", f"{what} ließ sich nicht auf „{sw.name}“ umschalten: {msg}")

    def user_switch(self, track: str = "") -> bool:
        """ "Umschalten" in the main window / the recording indicator (UI thread)."""
        with self._lock:
            guard, session = self._guard, self._session
            if guard is None:
                return False
            alert = guard.alerts.get(track) if track else (guard.alerts.get("remote") or guard.alerts.get("mic"))
            if alert is None or not alert.can_switch or guard.pending(alert.track):
                return False
            sw = Switch(alert.track, alert.target_id, alert.target_name, "von Hand umgeschaltet", by="user")
            guard._pending[alert.track] = alert.target_id
        self._do_switch(session, sw)
        return True

    # -- read by the UI (any thread) ---------------------------------------------------------------
    def view(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._session or not self.controller.is_recording or self._guard is None:
                return None
            g = self._guard
            mic, rem = g.current["mic"][1], g.current["remote"][1]
            p = g.last_plan
            tag = ""
            if p is not None and p.auto_remote is not None and p.auto_remote.certain \
                    and p.auto_remote.endpoint_id == g.current["remote"][0]:
                tag = " (Teams gibt hier aus)"
            alert = g.alerts.get("remote") or g.alerts.get("mic")
            return {"line": f"Mikrofon: {mic or '?'} · Gegenseite: {rem or '?'}{tag}",
                    "alert": ({"track": alert.track, "headline": alert.headline, "detail": alert.detail,
                               "can_switch": alert.can_switch and not g.pending(alert.track)}
                              if alert is not None else None),
                    "switches": sum(1 for e in g.events if e.get("action") == "switch")}

    def info(self, session: int) -> dict[str, Any]:
        """meta.json ``recording.route`` (called by the controller at the stop, before the next step)."""
        with self._lock:
            if session == self._session and self._guard is not None:
                g = self._guard
                g.finish(self.controller.elapsed() or self._last_elapsed)
                return g.info()
            return dict(self._infos.pop(session, {}))

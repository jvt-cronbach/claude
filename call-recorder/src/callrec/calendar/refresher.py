"""Keeps today's calendar current while the app runs for days in the tray (0.5.1).

Independent of the call detection (mode ``off``/``calendar_only``/``audio``, Teams running or not) and
of the window being shown. One thread, supervised (:meth:`CalendarRefresher.ensure_running` restarts
it when it died; every round is guarded). It refreshes

* periodically while idle (:data:`IDLE_INTERVAL_S`),
* at once when the local day changed (also noticed after the laptop slept across midnight: the loop
  wakes every :data:`TICK_S` and compares the *wall-clock* date, timers are not trusted),
* after a resume from sleep (the wall clock jumped against the monotonic clock),
* when kicked (window shown, start dialog, call suspected, button, after a sign-in).

After a failure it retries with a back-off; when Microsoft throttles it waits for ``Retry-After``;
when a new sign-in is required it retries rarely and calls ``on_reauth`` once per local day.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger(__name__)

IDLE_INTERVAL_S = 300.0
TICK_S = 30.0
BACKOFF_S = (20.0, 60.0, 120.0, 300.0, 600.0, 900.0)
REAUTH_RETRY_S = 1800.0
RESUME_JUMP_S = 120.0  # wall clock advanced this much more than the monotonic clock: the PC slept


class CalendarRefresher:
    def __init__(
        self,
        service: Any,
        *,
        wall: Callable[[], datetime] = lambda: datetime.now(UTC),
        mono: Callable[[], float] = time.monotonic,
        on_reauth: Callable[[str], None] | None = None,
        sleep_clock: Any = None,
    ) -> None:
        self.service = service
        self.wall = wall
        self.mono = mono
        self.on_reauth = on_reauth
        self.sleep_clock = sleep_clock  # detection.SleepClock on Windows (counts the time asleep exactly)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._kicks: list[str] = []
        self._klock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._tlock = threading.Lock()
        self._next_due = float("-inf")
        self._last_day: Any = None
        self._offset: float | None = None  # wall - mono at the last round
        self.restarts = 0
        self.rounds = 0
        self.last_step_at: datetime | None = None
        self.last_reason = ""

    # -- triggers (any thread) ----------------------------------------------------
    def kick(self, reason: str) -> None:
        """Refresh soon (the window was shown, a start dialog / call prompt is coming, a button ...)."""
        with self._klock:
            self._kicks.append(reason)
        self._wake.set()

    # -- one round (tests call it directly) -------------------------------------------
    def step(self) -> float:
        """Decide and maybe refresh; returns the seconds until the next round."""
        self.rounds += 1
        now_wall, now_mono = self.wall(), self.mono()
        self.last_step_at = now_wall
        if getattr(self.service, "source", None) is None:
            self._last_day = None
            with self._klock:
                self._kicks.clear()
            return IDLE_INTERVAL_S
        reasons: list[str] = []
        with self._klock:
            reasons += self._kicks
            self._kicks.clear()
        day = self.service.local_date(now_wall)
        if self._last_day is not None and day != self._last_day:
            reasons.append("Tageswechsel")
        offset = now_wall.timestamp() - now_mono
        slept = 0.0
        if self.sleep_clock is not None:
            try:
                slept = float(self.sleep_clock.slept() or 0.0)
            except Exception:
                slept = 0.0
        elif self._offset is not None and offset - self._offset > RESUME_JUMP_S:
            slept = offset - self._offset
        self._offset = offset
        if slept:
            reasons.append("Aufwachen aus dem Ruhezustand")
        if now_mono >= self._next_due:
            reasons.append("regelmäßig")
        if not reasons:
            return max(1.0, min(TICK_S, self._next_due - now_mono))
        st = self.service.status
        # Microsoft asked to wait (Retry-After): honoured for every reason - a window shown again and again
        # or a suspected call must not hammer a throttled Graph (the start of a recording asks on its own)
        if st.ok is False and st.retry_at is not None and now_wall < st.retry_at:
            self._next_due = now_mono + max(1.0, (st.retry_at - now_wall).total_seconds())
            return max(1.0, min(TICK_S, self._next_due - now_mono))
        self.last_reason = ", ".join(dict.fromkeys(reasons))
        log.info("Kalender wird aktualisiert (%s)", self.last_reason)
        view = self.service.refresh(self.last_reason)
        self._last_day = day
        st = view.status
        if view.ok:
            self._next_due = now_mono + IDLE_INTERVAL_S
        elif st.kind == "throttled" and st.retry_at is not None:
            self._next_due = now_mono + max(5.0, (st.retry_at - now_wall).total_seconds())
        elif st.kind == "signin" and (st.reauth or st.last_ok_at is not None):  # was signed in: needs the user
            self._next_due = now_mono + REAUTH_RETRY_S
            if self.on_reauth is not None and self.service.reauth_notice_due(now_wall):
                try:
                    self.on_reauth(st.reason)
                except Exception:
                    log.exception("Hinweis zur Microsoft-Anmeldung nicht zugestellt")
        else:
            self._next_due = now_mono + BACKOFF_S[min(len(BACKOFF_S) - 1, max(0, st.failures - 1))]
        return max(1.0, min(TICK_S, self._next_due - now_mono))

    # -- thread -----------------------------------------------------------------------
    @property
    def alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        with self._tlock:
            if self.alive:
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="calendar", daemon=True)
            self._thread.start()

    def ensure_running(self) -> bool:
        """Supervisor (called from the app's periodic tick): restart a thread that died. True = restarted."""
        if self._stop.is_set() or self.alive:
            return False
        if self._thread is not None:
            self.restarts += 1
            log.error("Kalender-Aktualisierung war beendet - wird neu gestartet (%d. Neustart)", self.restarts)
        self.start()
        return self._thread is not None

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5)

    def _run(self) -> None:
        log.info("Kalender-Aktualisierung gestartet")
        while not self._stop.is_set():
            try:
                delay = self.step()
            except Exception:  # never let one bad round end the refresher
                log.exception("Kalender-Aktualisierung: Runde fehlgeschlagen")
                delay = 60.0
            self._wake.wait(delay)
            self._wake.clear()
        log.info("Kalender-Aktualisierung beendet")

    def info(self) -> dict[str, Any]:
        nxt = self._next_due - self.mono()
        return {"alive": self.alive, "restarts": self.restarts, "rounds": self.rounds,
                "last_step_at": self.last_step_at.astimezone().isoformat(timespec="seconds") if self.last_step_at else "",
                "last_reason": self.last_reason, "next_in_s": int(nxt) if nxt != float("-inf") and nxt > -1e9 else 0}

"""Periodic hygiene of the running app (both UIs): nothing of the audio stack and no worker may
outlive its use. Cheap - no audio API, one listing of this process's children.

* every 30 s while not recording: :class:`callrec.audio.registry.LeakWatchdog` (a PortAudio
  backend/stream that is still open is logged with its creation site and closed, the UI is told once);
* every 60 s: with an empty processing queue (seen twice in a row), leftover workers of this process
  are terminated (:func:`callrec.children.reap_idle`);
* once at the start (in a thread): orphaned workers of a crashed earlier instance of this installation;
* the state for ``callrec audio-status`` is written to ``audio-status.json`` (the CLI runs in another
  process and cannot read the app's memory).
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from typing import Any

from callrec import children
from callrec.audio.registry import API_COUNTER, REGISTRY, LeakWatchdog

log = logging.getLogger(__name__)

TICK_S = 30.0


def status_file() -> Any:
    from callrec import paths

    return paths.data_dir() / "audio-status.json"


def queue_idle(queue: Any) -> bool:
    snap = queue.snapshot() if hasattr(queue, "snapshot") else None
    return snap is None or (snap.current is None and not snap.pending)


class Housekeeping:
    def __init__(self, controller: Any, queue: Any, notify: Callable[[str, str], None],
                 detection: Any = None, *, watchdog: LeakWatchdog | None = None,
                 reap: Callable[[bool], list[str]] | None = None, write_status: bool = True) -> None:
        self.controller = controller
        self.queue = queue
        self.notify = notify
        self.detection = detection
        self.watchdog = watchdog or LeakWatchdog()
        self.reap = reap or (lambda idle: children.reap_idle(idle))
        self.write_status_enabled = write_status
        self.started = time.time()
        self._ticks = 0
        self._idle_before = False
        self._reaped_notified = False
        self.backlog: Any = None  # 0.5: callrec.backlog.BacklogMonitor once installed (the running app)
        self.daily_notice: Any = None
        self.on_backlog: Callable[[dict[str, Any]], None] | None = None  # tray tooltip/menu

    def install_backlog(self) -> Any:
        """0.5: the backlog of the queue goes to the throttle (limit, retention rule), the queue order and the
        daily notice. Only the running app calls this (it registers module-wide state)."""
        from callrec.backlog import BacklogMonitor, DailyNotice

        self.backlog = BacklogMonitor(self.queue, lambda: getattr(self.controller, "cfg", None))
        self.backlog.install()
        self.daily_notice = DailyNotice()
        return self.backlog

    def backlog_tick(self) -> None:
        if self.backlog is None:
            return
        from callrec import throttle

        cfg = getattr(self.controller, "cfg", None)
        proc = getattr(cfg, "processing", None)
        throttle.set_backlog_limit(float(getattr(proc, "backlog_max_wait_hours", 12.0)))  # settings may change
        b = self.backlog.state()
        if self.on_backlog is not None:
            from callrec.backlog import notice

            self.on_backlog(notice(b, throttle.backlog_limit_s()))
        if self.daily_notice is not None:
            self.daily_notice.check(b, throttle.backlog_limit_s(), self.notify, str(getattr(proc, "during_call", "auto")))

    def start_orphan_check(self) -> None:
        def work() -> None:
            try:  # 0.5 review: words of an engine comparison the app could not delete (killed) - never kept
                from callrec.asr.benchmark import cleanup_engine_words

                cleanup_engine_words()
            except Exception:
                log.debug("Vergleichsdateien nicht aufgeräumt", exc_info=True)
            try:
                found = children.reap_orphans()
            except Exception:
                log.exception("Prüfung auf verwaiste Arbeitsprozesse fehlgeschlagen")
                return
            if found:
                self.notify("Alte Arbeitsprozesse beendet", f"{len(found)} Prozess(e) einer früheren, unerwartet "
                            "beendeten Sitzung liefen noch und wurden beendet (Details im Protokoll).")

        threading.Thread(target=work, name="orphan-check", daemon=True).start()

    def tick(self) -> None:
        """Call every :data:`TICK_S` seconds (UI thread or app loop)."""
        self._ticks += 1
        try:
            busy = bool(getattr(self.controller, "audio_busy", self.controller.is_recording))
            text = self.watchdog.check(busy)
            if text:
                self.notify("Audiogerät geschlossen", text)
        except Exception:
            log.exception("Audio-Wächter fehlgeschlagen")
        if self._ticks % 2 == 0:
            try:
                idle = queue_idle(self.queue)
                found = self.reap(idle and self._idle_before)
                self._idle_before = idle
                if found and not self._reaped_notified:
                    self._reaped_notified = True
                    self.notify("Arbeitsprozess beendet", f"{len(found)} übrig gebliebene(r) Arbeitsprozess(e) "
                                "wurde(n) beendet (Details im Protokoll).")
            except Exception:
                log.exception("Prüfung der Arbeitsprozesse fehlgeschlagen")
        try:
            self.backlog_tick()
        except Exception:
            log.exception("Rückstandsprüfung fehlgeschlagen")
        if self.write_status_enabled:
            self.write_status()

    def status(self) -> dict[str, Any]:
        det = self.detection
        return {
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "pid": os.getpid(),
            "app_started": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.started)),
            "recording": bool(self.controller.is_recording),
            "audio": REGISTRY.snapshot(),
            "api_calls": API_COUNTER.snapshot(),
            "detection": det.stats.to_dict() if det is not None else {"mode": "off", "state": "aus"},
            "detection_interval": ({"poll_s": det.cfg.detection.poll_interval_s,
                                    "idle_s": det.cfg.detection.idle_interval_s} if det is not None else {}),
            "children": children.describe_children(),
            "children_reaped": list(children.ACTIVE.reaped[-10:]),
            "watchdog_checks": self.watchdog.checks,
            "at_epoch": time.time(),
            "loops": self._loops(),
            "throttle": self._throttle(),
            "backlog": self.backlog.state().to_dict() if self.backlog is not None else {},
        }

    @staticmethod
    def _loops() -> dict[str, Any]:
        from callrec import perf

        return perf.loop_counters()

    def _throttle(self) -> dict[str, Any]:
        from callrec import throttle

        cfg = getattr(self.controller, "cfg", None)
        mode = getattr(getattr(cfg, "processing", None), "during_call", "auto")
        try:
            return throttle.current(str(mode)).to_dict()
        except Exception:  # noqa: BLE001
            return {}

    def write_status(self) -> None:
        try:
            p = status_file()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.status(), ensure_ascii=False, indent=2, default=str), encoding="utf-8")
            tmp.replace(p)
        except Exception:
            log.debug("audio-status.json nicht geschrieben", exc_info=True)

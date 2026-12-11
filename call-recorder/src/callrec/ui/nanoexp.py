"""The Transcribe 2 Nano experiment in the settings (0.5) - shared by the web page and the classic dialog.

Runs the long steps (set-up, self-test, removal, engine comparison) in a thread and reports progress as
``report(dict)`` events: ``{"status", "fraction", "done", "error", "action"}``. The engine comparison's
side-by-side differences stay in this object's memory only (:attr:`NanoExperiment.last_compare`).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

ACTIONS = ("install", "selftest", "remove", "compare")
ACTION_TEXT = {"install": "Einrichtung", "selftest": "Selbsttest", "remove": "Entfernen", "compare": "Vergleich"}


def busy_reason() -> str:
    """Why no step of the experiment may start now ("" = fine) - for EVERY action and both settings UIs: a recording
    or a Teams call runs (the self-test and the comparison load the CPU fully and need ~2 GB more memory; a pip
    install unpacks ~600 MB), or a transcription/measurement runs (the venv and the memory are shared)."""
    from callrec.asr import nano
    from callrec.speakers.threads import busy_reason as call_reason

    why = call_reason()
    if why:
        return f"{why} – bitte danach."
    return nano.busy_reason()


class NanoExperiment:
    def __init__(self, cfg: Callable[[], Any], report: Callable[[dict[str, Any]], None],
                 on_removed: Callable[[], None] = lambda: None, busy: Callable[[], str] = lambda: "") -> None:
        self.cfg = cfg
        self.report = report
        self.on_removed = on_removed
        self.busy = busy  # "" = fine, else why not now (a recording runs ...)
        self.running = ""
        self.last_compare: dict[str, Any] | None = None
        self._lock = threading.Lock()

    def info(self) -> dict[str, Any]:
        from callrec.asr import nano

        st = nano.status()
        out: dict[str, Any] = {"status": st.to_dict(), "plan_text": nano.plan_text(), "running": self.running,
                               "selftest_lines": nano.selftest_lines(st.selftest),
                               "engine": getattr(getattr(self.cfg(), "transcription", None), "engine", "whisper")}
        try:
            import json

            att = json.loads(nano.attempt_file().read_text(encoding="utf-8"))
            if not att.get("ok") and st.state == "absent":
                out["last_error"] = str(att.get("error") or "")
        except (OSError, ValueError):
            pass
        if self.last_compare is not None:
            from callrec.asr.benchmark import engine_report_lines

            out["compare"] = {"lines": engine_report_lines(self.last_compare),
                              "verdict": self.last_compare.get("verdict", ""),
                              "differences": self.last_compare.get("differences") or []}
        return out

    def start(self, action: str) -> dict[str, Any]:
        if action not in ACTIONS:
            return {"error": "Unbekannte Aktion."}
        with self._lock:
            if self.running:
                return {"error": f"{ACTION_TEXT[self.running]} läuft bereits."}
            why = self.busy() or busy_reason()
            if why:
                return {"error": why}
            self.running = action
        threading.Thread(target=self._work, args=(action,), name=f"nano-{action}", daemon=True).start()
        return {"ok": True}

    def _emit(self, action: str, status: str, fraction: float | None = None, **extra: Any) -> None:
        try:
            self.report({"action": action, "status": status, "fraction": fraction, **extra})
        except Exception:  # noqa: BLE001 - a display problem never breaks the work
            log.debug("Fortschritt nicht angezeigt", exc_info=True)

    def _work(self, action: str) -> None:
        from callrec.asr import nano

        def progress(f: float | None, msg: str) -> None:
            self._emit(action, msg, f if f is None or f >= 0 else None)

        try:
            if action == "install":
                nano.installer_for(self.cfg(), progress).run()
                text = "Eingerichtet – Transcribe 2 Nano ist jetzt als Versuch auswählbar."
            elif action == "selftest":
                res = nano.rerun_selftest(nano.installer_for(self.cfg(), progress))
                text = "Selbsttest bestanden." if res.get("ok") else "Selbsttest nicht bestanden – " + "; ".join(
                    line for line in nano.selftest_lines(res) if line.startswith("FEHLER"))[:300]
            elif action == "remove":
                done = nano.remove(progress=progress)
                if nano.reset_engine_setting():
                    done.append("Erkennung wieder auf Whisper gestellt.")
                    self.on_removed()
                self.last_compare = None
                text = " ".join(done)
            else:
                from callrec.asr.benchmark import run_engine_comparison

                self.last_compare = run_engine_comparison(self.cfg(), progress=lambda f, m: progress(
                    None if f < 0 else f, m))
                text = str(self.last_compare.get("verdict") or "Vergleich abgeschlossen.")
            self._emit(action, text, 1.0, done=True)
        except Exception as exc:  # noqa: BLE001 - shown on the page
            log.warning("Versuch Nano (%s) fehlgeschlagen: %s", action, exc)
            extra = " Der vorherige Stand wurde wiederhergestellt." if action == "install" else ""
            self._emit(action, f"{ACTION_TEXT[action]} fehlgeschlagen: {exc}{extra}", None, done=True, error=True)
        finally:
            self.running = ""

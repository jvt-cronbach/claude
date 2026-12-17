"""Application logic of the tray app, independent of the concrete UI toolkit."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from callrec.audio.capture import CaptureBackend, DualTrackRecorder
from callrec.calendar.service import CalendarService, Suggestion
from callrec.config import Config
from callrec.consent import ConsentError, ConsentRecord, active_summary_provider, require_consent
from callrec.detect import Prompt
from callrec.jobs import ProcessingQueue
from callrec.models import CalendarEvent, Person
from callrec.naming import create_recording_folder
from callrec.paths import cloud_sync_root_for
from callrec.pipeline import ALL_STEPS, STEP_PRESETS, ProcessResult, is_cancellation
from callrec.recording import Recording, new_meta

log = logging.getLogger(__name__)

# 0.5.2: a recording interrupted by a suspend of the PC ends at the suspend point (meta.json
# recording.stop.reason "sleep", recording.cut_at_s); the audio after it (hours of inserted silence
# up to the wake-up) is cut off when the recording is finalized.
SLEEP = "sleep"
SLEEP_STOP_S = 30.0  # slept at least this long during the recording (short hiccups are no suspend)
SLEEP_TICK_SLACK_S = 5.0
SLEEP_TRAILING_GAP_S = 30.0  # a stream that stopped this shortly before the suspend is part of it, not a gap
SLEEP_DETAIL = "Aufnahme endet beim Beginn des Ruhezustands; das Aufgenommene bis dahin ist gespeichert."
EXTRA_REASON_TEXT = {SLEEP: "der PC ist in den Ruhezustand gegangen"}


def clip_route(route: dict[str, Any], cut_s: float | None) -> dict[str, Any]:
    """meta.json ``recording.route`` without the "missing" parts after the end of the recording (and
    without a gap that only began in the last seconds before it: the devices going quiet at the suspend)."""
    if cut_s is None or not route or not route.get("missing"):
        return route
    missing: dict[str, list[dict[str, Any]]] = {}
    for track, gaps in (route.get("missing") or {}).items():
        kept = []
        for g in gaps or []:
            try:
                a, b = float(g["from_s"]), float(g["to_s"])
            except (KeyError, TypeError, ValueError):
                continue
            if a >= cut_s - 0.5 or (b >= cut_s - 0.5 and cut_s - a <= SLEEP_TRAILING_GAP_S):
                continue  # after the end, or the devices going quiet while the PC went to sleep
            kept.append({**g, "to_s": round(min(b, cut_s), 1)})
        if kept:
            missing[track] = kept
    return {**route, "missing": missing}


@dataclass
class StartDecision:
    title: str
    participants: list[Person]
    event: CalendarEvent | None
    consent: ConsentRecord


class UiPort(Protocol):
    """Implemented by the Tk UI. Methods may be called from any thread."""

    def ask_start(self, suggestion: Suggestion, me: Person) -> StartDecision | None: ...

    def ask_record_prompt(self, prompt: Prompt) -> bool: ...

    def notify(self, title: str, message: str) -> None: ...

    def set_recording_state(self, recording: bool, title: str) -> None: ...

    def set_status(self, text: str) -> None: ...

    def open_review(self, rec: Recording) -> None: ...


class Controller:
    # class-level defaults (0.5.2 suspend detection; also for objects built without __init__ in tests)
    _sleep: dict[str, Any] | None = None
    sleep_reader: Callable[[], float] | None = None

    def __init__(
        self,
        cfg: Config,
        ui: UiPort,
        backend_factory: Callable[[], CaptureBackend],
        calendar: CalendarService,
        queue: ProcessingQueue,
        me_provider: Callable[[], Person],
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.cfg = cfg
        self.ui = ui
        self.backend_factory = backend_factory
        self.calendar = calendar
        self.queue = queue
        self.me_provider = me_provider
        self.clock = clock
        self.recorder: DualTrackRecorder | None = None
        self.backend: CaptureBackend | None = None
        # endpoints the auto-stop probes during the running recording (set at the start)
        self.probe_endpoints: list[str] = []
        self.teams_endpoint: tuple[str, str] | None = None
        self.current: Recording | None = None
        self._lock = threading.RLock()
        self._starting = False
        self._stopping = 0  # stops in progress (streams/backend still open after self.recorder is cleared)
        self._notified: set[str] = set()
        self._stopped_at = float("-inf")  # time.monotonic() of the last stop
        self._session = 0  # increases with every started recording (stale auto-stops are ignored)
        self._event_end: datetime | None = None
        # extra data for meta.json "recording.autostop" at the stop (set by the app: AutoStopRunner.info)
        self.stop_info: Callable[[int], dict[str, Any]] | None = None
        # meta.json "recording.route" at the stop: switches, warnings, missing parts (set by the app: RouteRunner.info)
        self.route_info: Callable[[int], dict[str, Any]] | None = None
        self.route_plan: Any = None  # callrec.audio.routing.RoutePlan of the running recording's start
        self.switches = 0  # device switches of the running recording
        # pre-flight of the start question: () -> RoutePlan | None (Windows: callrec.audio.endpoints.topology_now)
        self.route_preview: Callable[[], Any] | None = None
        # what happens with a stopped recording (the app asks first; default: process right away)
        self.after_stop: Callable[[Recording, str], None] | None = None
        # 0.5.2: seconds the PC has slept so far (cumulative; Windows: GetTickCount64 minus the unbiased
        # interrupt time). A recording interrupted by a suspend ends at the suspend point (see _sleep_cut).
        self.sleep_reader: Callable[[], float] | None = None
        self._sleep: dict[str, Any] | None = None

    @property
    def is_recording(self) -> bool:
        return self.recorder is not None and self.recorder.is_recording

    @property
    def audio_busy(self) -> bool:
        """A recording runs or is being started (PortAudio may legitimately be initialised)."""
        return self._starting or self._stopping > 0 or self.is_recording

    def add_probe_endpoint(self, endpoint_id: str) -> None:
        if endpoint_id and endpoint_id not in self.probe_endpoints:
            self.probe_endpoints = [*self.probe_endpoints, endpoint_id]

    # -- live state for the main window (cheap reads, any thread) -------
    def elapsed(self) -> float:
        r = self.recorder
        return r.elapsed if r is not None else 0.0

    def levels(self) -> dict[str, float]:
        r = self.recorder
        return r.levels() if r is not None else {"mic": 0.0, "remote": 0.0}

    @property
    def session_id(self) -> int:
        """Id of the running recording (0 = none)."""
        return self._session if self.recorder is not None else 0

    def silence_durations(self) -> dict[str, float]:
        r = self.recorder
        return r.silence_durations() if r is not None else {"mic": 0.0, "remote": 0.0}

    def current_event_end(self) -> datetime | None:
        return self._event_end if self.recorder is not None else None

    def current_title(self) -> str:
        rec = self.current
        try:
            return rec.title() if rec is not None else ""
        except (OSError, ValueError):
            return rec.folder.name if rec is not None else ""

    def is_busy(self, rec: Recording) -> bool:
        """Being recorded right now or waiting/running in the processing queue."""
        from callrec.paths import folder_key

        cur = self.current
        return (cur is not None and (cur.folder == rec.folder or folder_key(cur.folder) == folder_key(rec.folder))) \
            or self.queue.is_busy_with(rec.folder)

    # A double click on "stop" (window button, hotkey pressed twice) must not open the dialog of
    # a new recording right away: within this time after a stop a toggle does not start one.
    TOGGLE_GUARD_S = 1.5

    def just_stopped(self) -> bool:
        return time.monotonic() - self._stopped_at < self.TOGGLE_GUARD_S

    def toggle(self) -> None:
        if self.is_recording:
            self.stop()
        elif self.just_stopped():
            log.info("Start ignoriert: Aufnahme wurde gerade erst beendet (Doppelklick?)")
        else:
            self.start()

    # ------------------------------------------------------------------
    def start(self, suggestion: Suggestion | None = None) -> bool:
        with self._lock:
            if self.is_recording or self._starting:
                return False
            self._starting = True
        try:
            return self._start(suggestion)
        finally:
            self._starting = False

    def _start(self, suggestion: Suggestion | None) -> bool:
        me = self.me_provider()
        if suggestion is None:
            suggestion = self.calendar.suggest()  # refreshed now (0.5.1: a stale calendar -> "Ohne Termin")
        else:
            # 0.5.1: an event picked from a list shown earlier (the page, the main window) never names the
            # recording or gives it participants when it is not of today
            vet = getattr(self.calendar, "vet", None)
            if callable(vet):
                suggestion = vet(suggestion)
        self._preview_devices(suggestion)
        decision = self.ui.ask_start(suggestion, me)
        if decision is None:
            log.info("Aufnahme abgebrochen (keine Einwilligungsbestätigung)")
            return False
        try:
            consent = require_consent(decision.consent, self.clock(), active_summary_provider(self.cfg.summary))
        except ConsentError as exc:
            self.ui.notify("Keine Aufnahme", str(exc))
            return False

        root = self.cfg.recordings_path()
        if cloud_sync_root_for(root):
            self.ui.notify(
                "Achtung: Cloud-Ordner",
                f"Der Aufnahmeordner {root} liegt in OneDrive - Aufnahmen würden in die Cloud synchronisiert.",
            )
        backend: CaptureBackend | None = None
        started_ok = False
        try:
            try:
                backend = self.backend_factory()
                mic, loop = backend.resolve_devices(self.cfg.audio.mic_device, self.cfg.audio.loopback_device)
            except Exception as exc:
                log.exception("Audiogeräte nicht verfügbar")
                self.ui.notify("Aufnahme nicht möglich", f"Audiogeräte nicht verfügbar: {exc}")
                return False

            started = self.clock().astimezone()
            folder = create_recording_folder(root, started, decision.title)
            rec = Recording(folder)
            rec.save_meta(
                new_meta(
                    title=decision.title,
                    event=decision.event,
                    participants=decision.participants,
                    self_person=me,
                    consent=consent,
                    devices={"mic": mic.to_dict(), "loopback": loop.to_dict()},
                    started_at=started,
                )
            )
            plan = getattr(backend, "route_plan", None)
            if plan is not None:
                rec.update_meta(["recording", "route"], {"start": plan.to_dict()})
            recorder = DualTrackRecorder(
                backend, folder, mic, loop, self.cfg.audio.gap_threshold_s, self.cfg.audio.frames_per_buffer,
                silence_dbfs=self.cfg.autostop.silence_dbfs,
            )
            try:
                recorder.start(consent)
            except Exception as exc:
                rec.update_meta(["recording", "status"], "failed")
                self.ui.notify("Aufnahme fehlgeschlagen", str(exc))
                return False
            started_ok = True
        finally:
            if not started_ok and backend is not None:
                # every early exit (device resolution, folder, meta.json, stream open) releases PortAudio
                try:
                    backend.close()
                except Exception:
                    log.exception("Audio-Backend ließ sich nicht schließen")
        self.probe_endpoints = list(getattr(backend, "probe_endpoints", []) or [])
        self.route_plan = getattr(backend, "route_plan", None)
        self.switches = 0
        self.teams_endpoint = getattr(backend, "teams_endpoint", None)
        if self.teams_endpoint and self.teams_endpoint[0]:
            try:  # the idle detection probes this endpoint from now on, too (Teams set to a specific device)
                from callrec.detection import remembered_endpoints

                remembered_endpoints().remember(*self.teams_endpoint)
            except Exception:
                log.debug("Teams-Gerät nicht gemerkt", exc_info=True)
        with self._lock:
            self._session += 1
            self.recorder, self.backend, self.current = recorder, backend, rec
            self._event_end = decision.event.end if decision.event is not None else None
            self._sleep = {"base": self._slept_total(), "started": started, "last_tick_s": 0.0}
        self._notified = set()
        self.ui.set_recording_state(True, decision.title)
        from callrec.speakers.threads import set_recording_active

        set_recording_active(True)  # background speaker separation uses fewer cores meanwhile
        mismatch = " ".join(self.route_plan.mismatches) if self.route_plan is not None else ""
        self.ui.notify("Aufnahme läuft", f"{decision.title}\nMikrofon: {mic.name}\nGegenseite: {loop.name}"
                       + (f"\nAchtung: {mismatch}" if mismatch else ""))
        return True

    # -- device switch during a recording (0.4.3) -------------------------------------------------
    def current_devices(self) -> dict[str, Any]:
        r = self.recorder
        if r is None:
            return {}
        return {"mic": r.mic, "remote": r.loopback}

    def switch_device(self, track: str, endpoint_id: str, name: str, *, session: int | None = None,
                      reason: str = "", by: str = "automatic") -> tuple[bool, str]:
        """Record ``track`` ("mic" | "remote") from the endpoint ``endpoint_id``/``name`` from now on.

        Runs on the thread that started the recording (PortAudio's streams were opened there). A device
        PortAudio already lists: only that track's stream is replaced. A device connected after the start
        (not in PortAudio's device list - PyAudioWPatch cannot refresh it): both streams are stopped,
        PortAudio is initialised anew and both are opened again (a gap of about a second on both tracks,
        filled with silence - the timeline stays aligned). Returns (ok, message)."""
        from dataclasses import replace

        with self._lock:
            recorder, backend = self.recorder, self.backend
            if recorder is None or backend is None or (session is not None and session != self._session):
                return False, "keine laufende Aufnahme"
        kind = "mic" if track == "mic" else "loopback"
        find = getattr(backend, "find_device", None)
        try:
            dev = find(track, name, endpoint_id) if callable(find) else None
        except Exception as exc:  # e.g. the backend was closed by a re-initialisation that failed
            log.warning("Gerät %s in der PortAudio-Liste nicht ermittelbar: %s", name, exc)
            dev = None
        if dev is not None:
            try:
                recorder.replace_stream(track, replace(dev, kind=kind))
                self._after_switch(track, endpoint_id, name, reason, by)
                return True, ""
            except Exception as exc:
                log.warning("Umschalten von %s auf %s ohne Neuinitialisierung fehlgeschlagen: %s", track, name, exc)
        return self._switch_reinit(recorder, backend, track, endpoint_id, name, reason, by)

    def _switch_reinit(self, recorder: DualTrackRecorder, backend: CaptureBackend, track: str, endpoint_id: str,
                       name: str, reason: str, by: str) -> tuple[bool, str]:
        from dataclasses import replace

        cur = {"mic": recorder.mic, "remote": recorder.loopback}
        log.info("Umschalten (%s auf %s): PortAudio wird neu initialisiert", track, name)
        recorder.suspend()
        try:
            backend.close()
        except Exception:
            log.exception("Audio-Backend ließ sich nicht schließen")
        try:
            new_backend = self.backend_factory()
        except Exception as exc:
            log.exception("PortAudio ließ sich nicht neu initialisieren")
            self.ui.notify("Problem bei der Aufnahme", f"Audiogeräte nicht verfügbar: {exc}")
            recorder.reopen(backend, {})  # no stream now: the guard tries again, the device-lost stop counts
            return False, str(exc)
        with self._lock:
            # the recording may have been stopped meanwhile from another thread (Windows session end):
            # then the new initialisation must not outlive it
            still = self.recorder is recorder
            if still:
                self.backend = new_backend
        if not still:
            try:
                new_backend.close()
            except Exception:
                log.exception("Audio-Backend ließ sich nicht schließen")
            return False, "keine laufende Aufnahme"
        find = getattr(new_backend, "find_device", None)
        want: dict[str, Any] = {}
        for t in ("mic", "remote"):
            k = "mic" if t == "mic" else "loopback"
            n, e = (name, endpoint_id) if t == track else (cur[t].name.replace(" [Loopback]", ""), cur[t].endpoint_id)
            d = find(t, n, e) if callable(find) else None
            if d is None and t != track:
                try:  # the other device vanished meanwhile: what the settings resolve to now
                    m, lp = new_backend.resolve_devices(self.cfg.audio.mic_device, self.cfg.audio.loopback_device)
                    d = m if t == "mic" else lp
                except Exception:
                    log.exception("Ersatzgerät für %s nicht ermittelbar", t)
            want[t] = replace(d, kind=k) if d is not None else None
        errors = recorder.reopen(new_backend, want)
        if track in errors:
            # the target did not open: at least record the old device again, if it still exists
            old = find(track, cur[track].name.replace(" [Loopback]", ""), cur[track].endpoint_id) if callable(find) else None
            if old is not None:
                recorder.reopen(new_backend, {track: replace(old, kind="mic" if track == "mic" else "loopback")})
            return False, errors[track]
        self._after_switch(track, endpoint_id, name, reason, by)
        return True, ""

    def _after_switch(self, track: str, endpoint_id: str, name: str, reason: str, by: str) -> None:
        self.switches += 1
        if track == "mic":
            self.add_probe_endpoint(endpoint_id)
            if endpoint_id:
                try:
                    from callrec.detection import remembered_endpoints

                    remembered_endpoints().remember(endpoint_id, name)
                except Exception:
                    log.debug("Teams-Gerät nicht gemerkt", exc_info=True)
        log.info("Umgeschaltet: %s nimmt jetzt auf von %s (%s, %s)", track, name, reason or "-", by)

    def _preview_devices(self, suggestion: Suggestion) -> None:
        """Pre-flight for the start question: which microphone and which output will be recorded and
        whether that differs from where the call app captures/renders (no PortAudio, read-only)."""
        if self.route_preview is None:
            return
        try:
            plan = self.route_preview()
        except Exception:
            log.debug("Gerätevorschau nicht ermittelbar", exc_info=True)
            return
        if plan is None:
            return
        suggestion.devices = "Aufgenommen wird – " + plan.preview_line()
        suggestion.device_warning = " ".join(plan.mismatches)

    def stop(self, reason: str = "manual", *, session: int | None = None, by: str = "user",
             detail: str = "") -> Recording | None:
        """The one stop path (button, hotkey, tray, overlay, app exit and the automatic end).

        ``reason``: manual | call_ended | silence | max_duration | app_quit (stored in meta.json).
        ``session``: only stop if this recording is still the running one - an automatic stop that
        was decided for a recording the user stopped meanwhile does nothing (returns None)."""
        from callrec.autostop import REASON_TEXT as AUTO_REASON_TEXT

        REASON_TEXT = {**AUTO_REASON_TEXT, **EXTRA_REASON_TEXT}
        with self._lock:
            recorder, rec, backend = self.recorder, self.current, self.backend
            if recorder is None or rec is None:
                return None
            if session is not None and session != self._session:
                return None
            cut = self._sleep_cut()
            self._sleep = None
            if cut is not None and reason != SLEEP:
                # e.g. the maximum duration fired right after waking up: the recording really ended at the suspend
                detail = (f"{SLEEP_DETAIL} (bemerkt beim Aufwachen: {REASON_TEXT.get(reason, reason)})"
                          + (f" {detail}" if detail else ""))
                reason, by = SLEEP, "automatic"
            stopped_session = self._session
            devices_now = {"mic": recorder.mic.to_dict(), "loopback": recorder.loopback.to_dict()}
            self._stopping += 1
            self.recorder = None
            self.current = None
            self.backend = None
            self._event_end = None
            self._stopped_at = time.monotonic()
        try:
            result = recorder.stop()
        finally:
            try:
                if backend is not None:
                    try:
                        backend.close()  # always, also when stopping a stream raised
                    except Exception:
                        log.exception("Audio-Backend ließ sich nicht schließen")
            finally:
                with self._lock:
                    self._stopping -= 1
                from callrec.speakers.threads import set_recording_active

                # here, not only at the end: a stop that raises must never leave the processing paused for good
                set_recording_active(False)
        stopped_at = self.clock().astimezone().isoformat()
        info: dict[str, Any] = {}
        if self.stop_info is not None:
            try:
                info = self.stop_info(stopped_session)
            except Exception:
                log.exception("Angaben zum automatischen Ende nicht ermittelbar")
        route: dict[str, Any] = {}
        if self.route_info is not None:
            try:
                route = self.route_info(stopped_session)
            except Exception:
                log.exception("Angaben zur Gerätewahl nicht ermittelbar")
        stop_entry = {"reason": reason, "reason_text": REASON_TEXT.get(reason, reason), "by": by, "at": stopped_at}
        if detail:
            stop_entry["detail"] = detail
        duration = float(result.duration_s)
        extra: dict[str, Any] = {}
        if cut is not None:
            cut_s, slept_s, suspended_at = cut
            cut_s = max(0.0, min(cut_s, duration))
            extra = {"cut_at_s": round(cut_s, 3), "slept_s": round(slept_s, 1), "suspended_at": suspended_at,
                     "recorded_s": round(duration, 3)}
            removed = duration - cut_s
            duration = cut_s
            stop_entry["at"] = stopped_at = suspended_at
            route = clip_route(route, cut_s)
            log.warning("Ruhezustand während der Aufnahme (%.0f s): Aufnahme endet bei %.0f s statt %.0f s",
                        slept_s, cut_s, cut_s + removed)
        else:
            removed = 0.0
        rec.update_meta(
            ["recording"],
            {
                **(rec.load_meta().get("recording") or {}),
                "status": "stopped",
                "stopped_at": stopped_at,
                "duration_s": round(duration, 3),
                "inserted_silence_s": {
                    "mic": round(max(0.0, result.mic.inserted_silence_s - removed), 3),
                    "remote": round(max(0.0, result.remote.inserted_silence_s - removed), 3),
                },
                "warnings": result.warnings,
                "stop": stop_entry,
                **extra,
                **({"autostop": info} if info else {}),
            },
        )
        prev_route = clip_route((rec.load_meta().get("recording") or {}).get("route") or {}, extra.get("cut_at_s"))
        if route or self.switches or extra:
            rec.update_meta(["recording", "route"], {**prev_route, **route, "devices_at_stop": devices_now})
        log.info("Aufnahme beendet: %s (%s)%s", reason, by, f" - {detail}" if detail else "")
        self.ui.set_recording_state(False, "")
        from callrec.speakers.threads import set_recording_active

        set_recording_active(False)
        next_text = "Die Verarbeitung läuft im Hintergrund." if self.after_stop is None else "Die Aufnahme ist gespeichert."
        if by == "automatic":
            self.ui.notify("Aufnahme automatisch beendet", f"{REASON_TEXT.get(reason, reason)}. {detail} {next_text}".strip())
        else:
            self.ui.notify("Aufnahme beendet", next_text)
        if self.after_stop is not None:
            try:
                self.after_stop(rec, reason)
            except Exception:
                log.exception("Nach der Aufnahme: Verarbeitung konnte nicht angestoßen werden")
                self.process(rec)
        else:
            self.process(rec)
        self._stopped_at = time.monotonic()  # again: recorder.stop() can take a moment
        return rec

    def process(self, rec: Recording, steps: frozenset[str] = ALL_STEPS, language: str | None = None,
                preset: str | None = None, profile: str | None = None, engine: str | None = None) -> None:
        kwargs: dict[str, Any] = {}
        if language:
            kwargs["language"] = language
        if preset:
            kwargs["preset"] = preset
        if profile:
            kwargs["profile"] = profile
        if engine:
            kwargs["engine"] = engine
        self.queue.submit(rec, steps, on_done=self._on_processed, **kwargs)

    # Named operations used by tray, main window and CLI alike
    def resummarize(self, rec: Recording) -> None:
        self.process(rec, STEP_PRESETS["resummarize"])

    def retranscribe(self, rec: Recording, language: str | None = None, preset: str | None = None,
                     profile: str | None = None, engine: str | None = None) -> None:
        self.process(rec, STEP_PRESETS["retranscribe"], language=language, preset=preset, profile=profile,
                     engine=engine)

    def reprocess(self, rec: Recording) -> None:
        self.process(rec, ALL_STEPS)

    def rename(self, rec: Recording, title: str) -> str:
        from callrec.library import LibraryError, rename_recording

        if self.is_busy(rec):
            raise LibraryError("Die Aufnahme wird gerade aufgenommen oder verarbeitet - bitte danach umbenennen.")
        title = rename_recording(rec, title)
        if rec.utterances_path.exists():
            self.process(rec, STEP_PRESETS["render"])  # new title in the transcript header (same version)
        return title

    def delete(self, rec: Recording, permanent: bool = False) -> str:
        """The whole recording ("recycled" / "deleted") - through :meth:`remove`."""
        from callrec.retention import SCOPE_RECORDING

        text = self.remove(rec, SCOPE_RECORDING, "permanent" if permanent else "recycle_bin")
        return "recycled" if "Papierkorb" in text else "deleted"

    def remove(self, rec: Recording, scope: str, mode: str, by: str = "user", reason: str = "") -> str:
        """The one delete path (manual deletion in both UIs, the CLI and the automatic retention):
        never while the recording is recorded, queued or processed."""
        from callrec.library import LibraryError
        from callrec.retention import remove

        if self.is_busy(rec):
            raise LibraryError("Die Aufnahme wird gerade aufgenommen oder verarbeitet - Löschen ist erst danach möglich.")
        return remove(rec, self.cfg.recordings_path(), scope, mode, by=by, reason=reason)

    def _on_processed(self, job: Any, result: ProcessResult | None, error: BaseException | None) -> None:
        rec: Recording = job.recording
        if error is not None:
            if is_cancellation(error) or getattr(job, "cancel_requested", False):
                self.ui.notify("Verarbeitung abgebrochen", rec.folder.name)
            else:
                self.ui.notify("Verarbeitung fehlgeschlagen", f"{rec.folder.name}: {error}")
            return
        assert result is not None
        if "reconstruct" in result.steps_done:
            self.ui.notify(f"Gegenseite: {rec.title()}", result.messages[-1] if result.messages else "Fertig.")
            return
        msg = "Transkript erstellt."
        if result.summary_skipped:
            msg += f" Zusammenfassung übersprungen: {result.summary_skipped}"
            if result.summary_failed:
                msg += " Später nachholen: im Hauptfenster „Zusammenfassung neu erstellen“."
        elif "summarize" in result.steps_done:
            msg += " Zusammenfassung erstellt."
        self.ui.notify(f"Fertig: {rec.title()}", msg)
        if getattr(result, "remote_missing", ""):
            hint = (" Prüfen: Hauptfenster › Aufnahme › „Gegenseite fehlt – aus der Mikrofonspur rekonstruieren“."
                    if "nicht aufgenommen" in result.remote_missing else "")
            self.ui.notify("Achtung: Aufnahme unvollständig", f"{rec.title()}: {result.remote_missing}{hint}")
        if result.unassigned_speakers and self.cfg.ui.open_review_after_processing and "identify" in result.steps_done:
            self.ui.open_review(rec)

    # -- suspend during a recording (0.5.2) ----------------------------------------------------------
    def _slept_total(self) -> float:
        if self.sleep_reader is None:
            from callrec.detection import _default_sleep_reader

            try:
                self.sleep_reader = _default_sleep_reader()
            except Exception:  # noqa: BLE001 - without the API there is no suspend detection
                self.sleep_reader = lambda: 0.0
        try:
            return float(self.sleep_reader())
        except Exception:  # noqa: BLE001
            return 0.0

    def _elapsed_s(self) -> float:
        st = self._sleep
        if st is None:
            return 0.0
        return max(0.0, (self.clock() - st["started"]).total_seconds())

    def _sleep_cut(self) -> tuple[float, float, str] | None:
        """(end of the recording in s, seconds slept, suspend time) when the PC slept during the running
        recording; None otherwise. The end is the suspend point: the wall clock jumped by the time slept,
        so it is "now minus slept" - but never more than a few seconds after the last health check before."""
        st = self._sleep
        if st is None:
            return None
        slept = self._slept_total() - float(st["base"])
        if slept < SLEEP_STOP_S:
            return None
        elapsed = self._elapsed_s()
        cut = max(0.0, elapsed - slept)
        if st.get("last_tick_s"):
            # the wall clock may be corrected on wake-up (time sync): never before the last health check that ran
            # while awake (that audio was recorded), never more than a few seconds after it
            last = float(st["last_tick_s"])
            cut = min(max(cut, last), last + SLEEP_TICK_SLACK_S)
        at = (st["started"] + timedelta(seconds=cut)).astimezone().isoformat()
        return cut, slept, at

    # both streams dead this long (devices removed, PC was asleep): stop cleanly with what was recorded
    DEVICE_LOST_STOP_S = 10.0
    FOLLOW_GRACE_S = 20.0

    def tick(self) -> list[str]:
        """Periodic health check while recording."""
        if self.recorder is None:
            return []
        recorder = self.recorder
        with self._lock:
            cut = self._sleep_cut()
            if cut is None and self._sleep is not None:
                self._sleep["last_tick_s"] = self._elapsed_s()
        if cut is not None:
            log.warning("Ruhezustand während der Aufnahme erkannt (%.0f s) - Aufnahme wird beendet", cut[1])
            self.stop(SLEEP, session=self._session, by="automatic", detail=SLEEP_DETAIL)
            return []
        warnings = recorder.health_warnings()
        dead = getattr(recorder, "all_streams_dead_s", lambda: 0.0)()
        # following the call app to another device takes a few seconds: give it that time first
        limit = self.DEVICE_LOST_STOP_S + (self.FOLLOW_GRACE_S if self.cfg.audio.follow_call_app else 0.0)
        if dead >= limit:
            log.warning("Beide Audio-Streams liefern seit %.0f s nichts - Aufnahme wird beendet", dead)
            self.stop("device_lost", session=self._session, by="automatic",
                      detail="Das Aufgenommene bis dahin ist gespeichert; für den Rest bitte neu starten.")
            return warnings
        for w in warnings:
            self.ui.set_status(w)
            key = w.split(" seit ")[0]
            if key not in self._notified:  # a tooltip alone is easily missed during a call
                self._notified.add(key)
                self.ui.notify("Problem bei der Aufnahme", w)
        return warnings

    def on_reminder(self, prompt: Prompt) -> None:
        """Ask (never auto-start); on 'yes' the normal consent flow follows."""
        if self.is_recording:
            return
        if self.ui.ask_record_prompt(prompt):
            sugg = None
            if prompt.event is not None:
                sugg = Suggestion(prompt.event, prompt.event.participants(), source="graph")
            try:
                self.start(sugg)
            finally:
                # a decision made in the prompt (mode "ask") is valid for exactly this start; if the start
                # was refused before asking (another start dialog open, already recording), it must not be
                # picked up by the next, unrelated start
                drop = getattr(self.ui, "drop_prepared_start", None)
                if callable(drop):
                    drop()

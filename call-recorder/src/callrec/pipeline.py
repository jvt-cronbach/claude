"""Post-processing pipeline: finalize -> transcribe -> diarize -> identify -> render -> summarize.

All heavy components are injected, so the orchestration is testable with fakes.
Each step persists its result in the recording folder, which makes every step
re-runnable on its own (re-transcribe, re-diarize, re-summarise, re-render after
speaker assignment).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from callrec.asr import quality
from callrec.audio.finalize import finalize_recording, find_audio, has_unfinished_parts
from callrec.config import Config
from callrec.consent import cloud_summary_covered
from callrec.models import (
    SELF_SPEAKER_ID,
    SOURCE_AUTO,
    SOURCE_MANUAL,
    SOURCE_SELF,
    SOURCE_SELF_ECHO,
    USER_DECIDED,
    AsrResult,
    Person,
    SpeakerInfo,
    SpeakerTurn,
)
from callrec.proctimes import awake_time
from callrec.recording import Recording
from callrec.review import carry_over_assignments, load_turns, mark_summary_outdated, speaker_names
from callrec.speakers.assign import UNKNOWN, assign_remote, assign_single
from callrec.speakers.diarize import Diarizer, Embedder, speaker_embeddings
from callrec.speakers.profiles import AUTO_SOURCES, ProfileStore
from callrec.summary import Summarizer, SummaryUnavailable, missing_sections, render_summary_md
from callrec.transcript import (
    auto_name_notes,
    fmt_ts,
    merge_utterances,
    render_lines,
    render_markdown,
    speaker_lists,
    unreviewed_auto_names,
)
from callrec.userfiles import Rule, apply_replacements
from callrec.versions import adopt_legacy, fingerprint, latest, write_version

log = logging.getLogger(__name__)

IDENTIFY_RULE = "participants-v3"  # 0.4.1: relative decision among participants  # meta.json processing.identification.rule of this version
# below this similarity, clusters merged by the participant limit are probably different people:
# the merged speaker is still named after the only participant, but teaches no voice profile
SOLE_MIN_MERGE_SIMILARITY = 0.3
LEGACY_ALL_THRESHOLD, LEGACY_ALL_MARGIN = 0.55, 0.08  # match_scope = "all_profiles": at least these
# an unnamed cluster is merged into one you named (re-run with a speaker limit) only when it is clearly the
# same voice split in two (measured 0.90-0.98) - 0.4.1 had tied this to match_threshold, lowered to 0.45,
# which lets a different person on the same kind of device (0.47-0.75) be filed under your decision
NAMED_MERGE_MIN = 0.80
PARALLEL_DIAR_THREADS = 2  # speaker separation alongside the transcription
PARALLEL_MIN_CORES = 6  # without a benchmark: parallel only from this many physical cores
PAUSE_POLL_S = 5.0
STEPS = ("finalize", "transcribe", "diarize", "identify", "render", "summarize")
ALL_STEPS = frozenset(STEPS)
# 0.4.3: on request only (never part of a full run): rebuild the remote side from the mic track
EXTRA_STEPS = ("reconstruct",)
# steps that wait while a call runs (processing.during_call): the CPU-heavy ones, and the summary when a LOCAL
# model writes it (ollama / a local server). Writing the transcript and a summary by the Claude API cost next to
# nothing - a summary asked for during a call must not wait for its end (review of 0.4.4)
PAUSED_STEPS = ("transcribe", "diarize", "identify", "reconstruct")
KNOWN_STEPS = ALL_STEPS | frozenset(EXTRA_STEPS)
RECONSTRUCT_MIN_VOICE_S = 20.0  # a voice needs this much speech on the mic track to count as a second voice
RECONSTRUCTED_FILE = "transcript.rekonstruiert.md"
# Named step sets, shared by the CLI, the tray and the main window (one source of truth).
STEP_PRESETS: dict[str, frozenset[str]] = {
    "all": ALL_STEPS,
    "retranscribe": frozenset({"transcribe", "identify", "render", "summarize"}),
    "rediarize": frozenset({"diarize", "identify", "render", "summarize"}),
    "resummarize": frozenset({"summarize"}),
    "render": frozenset({"render"}),
    "reconstruct": frozenset({"reconstruct"}),
}


class ProcessingCancelled(RuntimeError):
    """The user cancelled a queued/running job; raised between two steps."""

    def __init__(self, message: str = "Verarbeitung abgebrochen") -> None:
        super().__init__(message)

ProgressFn = Callable[[str, float, str], None]  # (step, fraction 0..1, message)
AudioLoader = Callable[[Any, int], tuple[np.ndarray, int]]


def _notice_once(text: str) -> None:
    """Show ``text`` once in the next UI - and never again (marker in the data folder)."""
    import hashlib

    from callrec import notices, paths

    try:
        marker = paths.data_dir() / "shown-hints" / (hashlib.sha256(text.encode()).hexdigest()[:16] + ".txt")
        if marker.exists():
            return
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(text, encoding="utf-8")
        notices.add(text)
    except OSError:
        log.debug("Hinweis nicht vorgemerkt", exc_info=True)


def _now_iso() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


@dataclass
class Components:
    transcriber_factory: Callable[[], Any]  # -> Transcriber (lazy: heavy)
    diarizer_factory: Callable[[], Diarizer] | None
    embedder_factory: Callable[[], Embedder] | None
    profiles: ProfileStore
    summarizer_factory: Callable[[], Summarizer] | None
    audio_loader: AudioLoader
    glossary: list[str] = field(default_factory=list)
    replacements: list[Rule] = field(default_factory=list)
    # speaker separation in a child process: (remote audio, threads, work dir, progress) -> result of
    # callrec.speakers.worker.run_job; None = in this process with diarizer_factory/embedder_factory
    speaker_worker: Callable[[Any, int, Any, Callable[[float], None]], dict[str, Any]] | None = None


@dataclass
class ProcessResult:
    steps_done: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    summary_skipped: str = ""
    summary_failed: bool = False  # an error, not a deliberate skip (the transcript is still fine)
    unassigned_speakers: int = 0
    language_note: str = ""
    transcript_warnings: list[str] = field(default_factory=list)
    remote_missing: str = ""  # 0.4.3: (part of) the remote side is missing - told to the user


def missing_notes(meta: dict[str, Any]) -> list[str]:
    """What is missing of this recording (0.4.3): parts the recorder knew about (meta.json
    ``recording.route.missing``: device switches, warnings) and a remote track found silent afterwards."""
    from callrec.audio.routing import missing_text

    rec_meta = meta.get("recording") or {}
    out = missing_text((rec_meta.get("route") or {}).get("missing"), fmt_ts)
    tc = (((meta.get("processing") or {}).get("identification") or {}).get("trackcheck") or {})
    if tc.get("remote_missing"):
        out.append(str(tc["remote_missing"]))
    return out


def is_cancellation(exc: BaseException) -> bool:
    from callrec.asr.transcriber import TranscriptionCancelled

    return isinstance(exc, ProcessingCancelled | TranscriptionCancelled)


def summary_retry_hint(rec: Recording) -> str:
    return ("Das Transkript ist fertig (transcript.md). Zusammenfassung später nachholen: im Hauptfenster "
            f"„Zusammenfassung neu erstellen“ oder callrec summarize \"{rec.folder}\"")


def _accepts(fn: Any, name: str) -> bool:
    import inspect

    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def initial_prompt_for(participants: list[Person], self_person: Person) -> str:
    names = [p.name for p in [self_person, *participants] if p.name and "@" not in p.name]
    names = list(dict.fromkeys(names))
    if not names:
        return ""
    return "Gespräch mit " + ", ".join(names) + "."


def self_track_line(utterances: list[Any], speakers: dict[str, SpeakerInfo]) -> str:
    """ "Joost (Mikrofonspur): 12 Beiträge, 04:31 Sprechzeit" for the transcript header."""
    mine = [u for u in utterances if u.speaker == SELF_SPEAKER_ID]
    me = speakers.get(SELF_SPEAKER_ID)
    name = me.display if me is not None else "Ich"
    talk = sum(u.end - u.start for u in mine)
    return f"{name} (Mikrofonspur, nicht in der Sprecherzuordnung): {len(mine)} Beiträge, {fmt_ts(talk, 'mm:ss')} Sprechzeit"


def _run_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


class Pipeline:
    def __init__(self, cfg: Config, components: Components) -> None:
        self.cfg = cfg
        # 0.5.2: True = never compute and store missing track envelopes (the aggregate report only reads)
        self.readonly_signals = False
        self.c = components
        self._language: str | None = None  # one-off override for run(): "de", "en", ... or "auto"
        self._profile: str | None = None  # one-off transcription profile for run()
        self._engine: str | None = None  # 0.5: one-off recognition engine for run() ("whisper" | "nano")
        self._should_cancel: Callable[[], bool] = lambda: False
        self._timing: dict[str, Any] = {}  # details of this run's stages (meta processing.timings)
        self._parallel: Any = None  # speaker separation running alongside the transcription
        self._mix_pending = False

    # -- settings snapshots (recorded in meta.json for before/after comparison) --
    def effective_prompt(self, rec: Recording) -> str:
        parts = []
        if self.cfg.transcription.initial_prompt.strip():
            parts.append(self.cfg.transcription.initial_prompt.strip())
        if self.cfg.transcription.use_participant_names_as_prompt:
            names = initial_prompt_for(rec.participants(), rec.self_person())
            if names:
                parts.append(names)
        return " ".join(parts)

    def hotwords(self) -> str:
        return ", ".join(self.c.glossary) if self.cfg.transcription.use_glossary else ""

    def asr_settings(self, rec: Recording) -> dict[str, Any]:
        import dataclasses

        from callrec.asr.profiles import decoding_for

        return {
            **dataclasses.asdict(self.cfg.transcription),
            "effective_initial_prompt": self.effective_prompt(rec),
            "hotwords": self.hotwords(),
            "preset": self.cfg.active_preset,
            "effective_profile": decoding_for(self.cfg.transcription, self._profile).to_dict(),
            "engine": self._engine or self.cfg.transcription.engine,
        }

    def parallel_diarization(self) -> bool:
        """Run the speaker separation alongside the transcription? ("auto": benchmark, else >= 6 cores)."""
        mode = self.cfg.processing.parallel_diarization
        if mode == "off" or self.c.speaker_worker is None or not self.cfg.diarization.enabled:
            return False
        if mode == "on":
            return True
        from callrec.asr.benchmark import parallel_decision
        from callrec.speakers.threads import physical_cores

        measured = parallel_decision()
        return measured if measured is not None else physical_cores() >= PARALLEL_MIN_CORES

    def paused_steps(self) -> tuple[str, ...]:
        local_summary = str(getattr(getattr(self.cfg, "summary", None), "provider", "ollama")) != "anthropic"
        return PAUSED_STEPS + (("summarize",) if local_summary else ())

    def _wait_while_busy(self, progress: ProgressFn, step: str) -> None:
        """While a call/recording runs and :mod:`callrec.throttle` says pause (``processing.during_call``
        "pause", or "auto" on a notebook): wait before a stage - no worker is started meanwhile."""
        from callrec import throttle

        def waiting(t: Any) -> None:
            progress(step, -1.0, f"{throttle.PAUSED_TEXT} ({t.reason})")
            if self._should_cancel():
                raise ProcessingCancelled()

        throttle.wait_until_allowed(self.cfg.processing.during_call, self._should_cancel, waiting, PAUSE_POLL_S)
        if self._should_cancel():
            raise ProcessingCancelled()

    def render_settings(self) -> dict[str, Any]:
        import dataclasses

        return {
            **dataclasses.asdict(self.cfg.transcript),
            "replacements": [r.source for r in self.c.replacements] if self.cfg.transcript.apply_replacements else [],
        }

    def diarization_settings(self) -> dict[str, Any]:
        import dataclasses

        return {"diarization": dataclasses.asdict(self.cfg.diarization), "speakers": dataclasses.asdict(self.cfg.speakers)}

    def run(
        self,
        rec: Recording,
        steps: Iterable[str] = ALL_STEPS,
        progress: ProgressFn = lambda s, f, m: None,
        language: str | None = None,
        should_cancel: Callable[[], bool] | None = None,
        profile: str | None = None,
        engine: str | None = None,
    ) -> ProcessResult:
        """``language`` overrides transcription.language for this run ("auto" = detect again).

        ``should_cancel`` is checked before every step and, inside the transcription, before every
        worker process (language detection, each track); a running worker is stopped separately
        via ``cancel_running_workers``."""
        self._language = language or None
        self._profile = profile or None
        self._engine = engine or None
        self._should_cancel = should_cancel or (lambda: False)
        self._timing, self._parallel, self._mix_pending = {}, None, False
        wanted = set(steps)
        unknown = wanted - KNOWN_STEPS
        if unknown:
            raise ValueError(f"Unbekannte Schritte: {', '.join(sorted(unknown))}")
        from callrec.retention import SCOPE_AUDIO, SCOPE_AUDIO_TRANSCRIPT, pending_scope, removed_scope

        meta0 = rec.load_meta() if rec.meta_path.exists() else {}
        gone = removed_scope(meta0)
        if pending_scope(meta0):  # a deletion of this recording did not finish: never processed again
            raise FileNotFoundError("Diese Aufnahme wurde nicht vollständig gelöscht (eine Datei war gesperrt) – "
                                    "sie wird nicht mehr verarbeitet; Löschen erneut ausführen.")
        if gone == SCOPE_AUDIO_TRANSCRIPT:  # never an empty summary from a deleted transcript
            raise FileNotFoundError("Audio und Transkript dieser Aufnahme wurden gelöscht – nur die Zusammenfassung "
                                    "ist noch vorhanden.")
        if gone == SCOPE_AUDIO and wanted & {"finalize", "transcribe", "diarize"}:
            raise FileNotFoundError("Das Audio dieser Aufnahme wurde gelöscht – neu transkribieren oder Sprecher neu "
                                    "trennen ist nicht mehr möglich.")
        result = ProcessResult()
        # an extra step on request ("reconstruct") runs on a finished recording: its outcome must not turn the
        # recording's own processing state into "error"/"done" (list, retention and "Jetzt verarbeiten" read it)
        extra_only = wanted <= set(EXTRA_STEPS)
        prev_status = (meta0.get("processing") or {}).get("status")
        rec.update_meta(["processing", "status"], "running")

        from callrec.asr.transcriber import reset_cancel

        reset_cancel()
        started = awake_time()
        steps_s: dict[str, float] = {}
        try:
            for step in (*STEPS, *EXTRA_STEPS):
                if step not in wanted:
                    continue
                if should_cancel is not None and should_cancel():
                    raise ProcessingCancelled()
                if step in self.paused_steps():
                    self._wait_while_busy(progress, step)
                if step == "transcribe" and "diarize" in wanted and self.parallel_diarization():
                    self._start_parallel_diarization(rec)
                progress(step, 0.0, "")
                t0 = awake_time()
                getattr(self, f"_step_{step}")(rec, result, lambda f, m="", s=step: progress(s, f, m))
                steps_s[step] = round(awake_time() - t0, 2)
                progress(step, 1.0, "")
                result.steps_done.append(step)
                if step == "render" and self._mix_pending:
                    self._build_mix(rec)
            if self._mix_pending:
                self._build_mix(rec)
        except Exception as exc:
            if self._parallel is not None:  # do not let the speaker separation run on for minutes
                from callrec.asr.transcriber import cancel_running_workers

                cancel_running_workers()
            self._join_parallel()
            if extra_only:
                rec.update_meta(["processing", "status"], prev_status)
                if "reconstruct" in wanted and not is_cancellation(exc):
                    rec.update_meta(["processing", "reconstruction"], {"status": "failed", "error": str(exc),
                                                                       "at": _now_iso()})
            else:
                rec.update_meta(["processing", "status"], "cancelled" if is_cancellation(exc) else f"error: {exc}")
            raise
        if extra_only:
            rec.update_meta(["processing", "status"], prev_status)
            return result
        self._record_timings(rec, steps_s, awake_time() - started)
        rec.update_meta(["processing", "status"], "done")
        rec.update_meta(["processing", "last_run"], _now_iso())
        return result

    def _record_timings(self, rec: Recording, steps_s: dict[str, float], total_s: float) -> None:
        """Per-stage times of this run (meta.json, recording details, estimates for later recordings)."""
        from callrec import proctimes

        try:
            meta = rec.load_meta()
            entry = proctimes.make_entry(steps_s, total_s, rec.duration() or 0.0, self._timing, meta,
                                         self._profile or self.cfg.transcription.profile)
            rec.update_meta(["processing", "timings"], entry)
            if {"transcribe", "diarize"} <= set(steps_s):
                rec.update_meta(["processing", "timings_full"], entry)
            proctimes.append_history(entry)
            log.info("Verarbeitung %s: %s", rec.folder.name, proctimes.summary_text(entry))
        except Exception:  # noqa: BLE001 - timings are a diagnostic
            log.warning("Verarbeitungszeiten nicht gespeichert (%s)", rec.folder.name, exc_info=True)

    def _build_mix(self, rec: Recording) -> None:
        """The listening mix is not needed for the transcript: built after it (FLAC encoding of a
        1-h call takes several seconds)."""

        from callrec.audio.finalize import audio_paths, build_mix

        self._mix_pending = False
        fa = find_audio(rec.folder)
        if fa is None or fa.mix is not None:
            return
        fmt = "flac" if fa.mic.suffix == ".flac" else "opus"
        t0 = awake_time()
        try:
            mix = build_mix(fa.mic, fa.remote, audio_paths(rec.folder, fmt).mic.with_name(f"mix{fa.mic.suffix}"), fmt)
            meta = rec.load_meta()
            files = dict((meta.get("audio") or {}).get("files") or {})
            files["mix"] = mix.name
            rec.update_meta(["audio", "files"], files)
        except Exception:  # noqa: BLE001 - only for listening; the tracks are complete
            log.warning("Hörfassung (mix) nicht erstellt (%s)", rec.folder.name, exc_info=True)
        self._timing["mix_s"] = round(awake_time() - t0, 2)

    # -- steps ---------------------------------------------------------
    def _step_finalize(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        if not has_unfinished_parts(rec.folder):
            existing = find_audio(rec.folder)
            if existing is not None:
                self._mix_pending = self.cfg.audio.write_mix and existing.mix is None
                return
        # the listening mix follows after the transcript (see _build_mix)
        cut = (rec.load_meta().get("recording") or {}).get("cut_at_s")  # 0.5.2: ended at a suspend of the PC
        fa = finalize_recording(rec.folder, self.cfg.audio.format, False, self.cfg.audio.keep_wav,
                                max_duration_s=float(cut) if isinstance(cut, int | float) else None)
        self._mix_pending = self.cfg.audio.write_mix
        files = {"mic": fa.mic.name, "remote": fa.remote.name}
        rec.update_meta(["audio"], {"format": self.cfg.audio.format, "files": files})
        meta = rec.load_meta()
        if (meta.get("recording") or {}).get("status") == "recording":
            # interrupted recording recovered after a crash
            import soundfile as sf

            rec.update_meta(["recording", "status"], "recovered")
            rec.update_meta(["recording", "duration_s"], float(sf.info(str(fa.mic)).duration))
            result.messages.append("Unterbrochene Aufnahme wurde wiederhergestellt.")

    def _audio(self, rec: Recording) -> Any:
        fa = find_audio(rec.folder)
        if fa is None:
            raise FileNotFoundError(f"Keine fertigen Audiodateien in {rec.folder} (Schritt 'finalize' ausführen)")
        return fa

    def _step_transcribe(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        fa = self._audio(rec)
        transcriber = self.c.transcriber_factory()
        prompt = self.effective_prompt(rec)
        hotwords = self.hotwords()
        old = (rec.load_meta().get("processing") or {}).get("transcription") or {}
        # keep the previous ASR result for before/after comparison
        archive = rec.data_dir / "archive"
        archived: dict[str, Any] = {}
        for track in ("mic", "remote"):
            p = rec.asr_path(track)
            if p.exists():
                archive.mkdir(parents=True, exist_ok=True)
                archived[track] = archive / f"asr_{track}.{old.get('run_id', 'alt')}.json"
                p.replace(archived[track])
        try:
            self._transcribe_tracks(rec, result, progress, fa, transcriber, prompt, hotwords)
        except BaseException:
            # cancelled or failed: put the previous result back, so the recording stays consistent with
            # meta.json (render, speaker review, rename and a later retry keep working on it)
            for track, src in archived.items():
                try:
                    if src.exists():
                        src.replace(rec.asr_path(track))
                except OSError:
                    log.warning("Vorherige Transkription %s nicht wiederhergestellt", track, exc_info=True)
            raise

    def _check_cancel(self) -> None:
        if self._should_cancel():
            raise ProcessingCancelled()

    def _language_spec(self, names: list[str]) -> dict[str, Any]:
        """What the session worker should do about the language: forced (with the decision) or detect."""
        from callrec.asr import language as lang
        from callrec.asr.profiles import decoding_for

        tcfg = self.cfg.transcription
        override = (self._language or "").strip().lower()
        if override and override != "auto":
            return {"mode": "forced", "decision": lang.forced(override, names, "für diese Verarbeitung gewählt")}
        if not override and tcfg.language != "auto":
            return {"mode": "forced", "decision": lang.forced(tcfg.language, names, "fest eingestellt")}
        dec = decoding_for(tcfg, self._profile)
        return {"mode": "auto", "candidates": list(tcfg.language_candidates),
                "threshold": tcfg.language_switch_threshold, "min_speech_s": tcfg.language_min_speech_s,
                "windows": dec.detection_windows, "early_stop": dec.detection_early_stop}

    def engine_choice(self) -> tuple[str, str, str]:
        """(engine to use, engine asked for, note): Transcribe 2 Nano only while the experiment is set up and its
        self-test passed - otherwise Whisper, with a note (0.5)."""
        from callrec.asr.engines import NANO, WHISPER

        requested = (self._engine or self.cfg.transcription.engine or WHISPER).strip().lower()
        if requested != NANO:
            return WHISPER, WHISPER, ""
        from callrec.asr import nano

        st = nano.status()
        if not st.ready:
            return WHISPER, NANO, f"Transcribe 2 Nano ist nicht nutzbar ({st.text}) – mit Whisper transkribiert."
        return NANO, NANO, ""

    def _transcribe_session(self, rec: Recording, result: ProcessResult, progress: Callable[..., None], fa: Any,
                            transcriber: Any, prompt: str, hotwords: str, engine: str = "whisper",
                            engine_meta: dict[str, Any] | None = None) -> None:
        """0.4: one worker process for the language detection and both tracks (0.5: with ``engine``)."""
        run_id = _run_id()
        selection = str(getattr(transcriber, "selection_note", "") or "")
        if selection:
            result.messages.append(selection)
            log.info("Transkription: %s", selection)
        self._check_cancel()
        tracks = {"mic": fa.mic, "remote": fa.remote}
        spec = self._language_spec(list(tracks))

        def session_progress(f: float, msg: str = "") -> None:
            progress(-1.0 if f < 0 else f, msg)

        from callrec.speakers.threads import physical_cores

        reserve = PARALLEL_DIAR_THREADS if self._parallel is not None and physical_cores() > PARALLEL_DIAR_THREADS else 0
        extra: dict[str, Any] = {}
        if _accepts(transcriber.transcribe_session, "unload_after_s"):
            extra["unload_after_s"] = self.cfg.processing.unload_after_minutes * 60.0
        if engine != "whisper":
            extra["engine"] = engine
        res = transcriber.transcribe_session(
            tracks, {t: rec.asr_path(t) for t in tracks}, language=spec, work_dir=rec.data_dir,
            initial_prompt=prompt, hotwords=hotwords, progress=session_progress, profile=self._profile,
            reserve_threads=reserve, during_call=self.cfg.processing.during_call, **extra)
        decision = dict(res.decision or {})
        result.language_note = str(decision.get("reason") or "")
        log.info("Sprache %s: %s", rec.folder.name, result.language_note)
        result.messages.append(f"Sprache: {result.language_note}")
        tcfg = self.cfg.transcription
        asr_meta: dict[str, Any] = {}
        stats = dict(res.stats or {})
        for track in tracks:
            asr: AsrResult = res.asr[track]
            rec.save_asr(track, asr)
            asr_meta[track] = {"model": asr.model, "device": asr.device, "compute_type": asr.compute_type,
                               "language": asr.language}
            q = quality.check(asr.segments, tcfg.repetition_warn_min_repeats, tcfg.compression_ratio_threshold)
            asr_meta[track]["quality"] = q
            for r in q["repetitions"]:
                log.warning("Spur %s: mögliche Wiederholungsschleife bei %.0f s: %r x%d (%s)",
                            track, r["start"], r["phrase"], r["repeats"], rec.folder.name)
            tstats = dict((stats.get("tracks") or {}).get(track) or {})
            if tstats:
                asr_meta[track]["timing"] = tstats
                if tstats.get("skipped"):
                    result.messages.append(f"Spur {track}: {tstats['skipped']}")
        timing = dict(stats.get("timing") or {})
        audio_s = max((float((stats.get("tracks") or {}).get(t, {}).get("audio_s") or 0.0) for t in tracks), default=0.0)
        if audio_s > 0 and timing.get("wall_s"):
            timing["rtf"] = round(float(timing["wall_s"]) / audio_s, 3)  # both tracks, per second of the call
        self._timing["transcription"] = {**timing, "threads": stats.get("threads"), "pieces": stats.get("pieces")}
        log.info("Transkription %s: %s, Profil %s, %s", rec.folder.name, timing,
                 (stats.get("decoding") or {}).get("profile"), (stats.get("threads") or {}))
        tmeta: dict[str, Any] = {**asr_meta, "run_id": run_id, "settings": self.asr_settings(rec),
                                 "language_detection": decision, "finished_at": _now_iso(),
                                 "profile": (stats.get("decoding") or {}).get("profile"),
                                 # what the worker really used (e.g. "batched" is off without VAD)
                                 "decoding": stats.get("decoding"),
                                 "timing": timing, "threads": stats.get("threads")}
        result.transcript_warnings = quality.warning_lines({t: asr_meta[t]["quality"] for t in ("mic", "remote")},
                                                           lambda x: fmt_ts(x))
        for w in result.transcript_warnings:
            result.messages.append(f"Warnung: {w}")
        if selection:
            tmeta["selection_note"] = selection
        tmeta["engine"] = {**(engine_meta or {}), "used": engine, **({"info": stats["engine"]} if stats.get("engine") else {})}
        tmeta["engine"].setdefault("requested", engine)
        rec.update_meta(["processing", "transcription"], tmeta)

    def _transcribe_tracks(self, rec: Recording, result: ProcessResult, progress: Callable[..., None], fa: Any,
                           transcriber: Any, prompt: str, hotwords: str) -> None:
        engine, requested, note = self.engine_choice()
        if engine != "whisper" and not _accepts(getattr(transcriber, "transcribe_session", None), "engine"):
            engine, note = "whisper", "Diese Transkription kennt nur Whisper."
        engine_meta: dict[str, Any] = {"requested": requested}
        if note:
            engine_meta["fallback_reason"] = note
            result.messages.append(f"Hinweis: {note}")
            log.warning("%s: %s", rec.folder.name, note)
        if callable(getattr(transcriber, "transcribe_session", None)):
            from callrec.asr.transcriber import EngineFailedError, TranscriptionCancelled, TranscriptionError

            try:
                if engine != "whisper":
                    from callrec.asr.engines import label

                    result.messages.append(f"Transkription mit {label(engine)}")
                    if hotwords or prompt:
                        result.messages.append("Hinweis: Glossar und Zusatzkontext wirken bei Transcribe 2 Nano nicht "
                                               "(die Korrekturliste gilt weiter).")
                    try:
                        return self._transcribe_session(rec, result, progress, fa, transcriber, prompt, hotwords,
                                                        engine, engine_meta)
                    except EngineFailedError as exc:
                        if self._should_cancel():
                            raise ProcessingCancelled() from exc
                        why = f"Transcribe 2 Nano lieferte kein brauchbares Ergebnis ({exc.reason}) – diese " \
                              "Aufnahme wurde mit Whisper transkribiert."
                        log.warning("%s: %s", rec.folder.name, why)
                        result.messages.append(f"Hinweis: {why}")
                        engine_meta["fallback_reason"] = why
                        for track in ("mic", "remote"):
                            p = rec.asr_path(track)
                            if p.exists():
                                p.unlink()
                return self._transcribe_session(rec, result, progress, fa, transcriber, prompt, hotwords,
                                                 "whisper", engine_meta)
            except TranscriptionCancelled:
                raise
            except (TranscriptionError, OSError, ValueError, KeyError) as exc:
                # the 0.4 session (one process, parallel lanes) failed: transcribe this recording the
                # conservative 0.3 way (one worker per track, faster-whisper's own VAD) instead of
                # leaving it without a transcript
                if self._should_cancel():
                    raise ProcessingCancelled() from exc
                log.warning("Transkription in einem Prozess fehlgeschlagen (%s) - %s wird Spur für Spur "
                            "transkribiert (wie bis 0.3)", exc, rec.folder.name)
                result.messages.append("Hinweis: schnelle Transkription fehlgeschlagen – Spur für Spur "
                                       f"transkribiert (langsamer). Details: {exc}")
                for track in ("mic", "remote"):
                    p = rec.asr_path(track)
                    if p.exists():
                        p.unlink()
                self._transcribe_tracks_sequential(rec, result, progress, fa, transcriber, prompt, hotwords,
                                                   fallback=str(exc), engine_meta=engine_meta)
                return None
        return self._transcribe_tracks_sequential(rec, result, progress, fa, transcriber, prompt, hotwords,
                                                  engine_meta=engine_meta)

    def _transcribe_tracks_sequential(self, rec: Recording, result: ProcessResult, progress: Callable[..., None],
                                      fa: Any, transcriber: Any, prompt: str, hotwords: str,
                                      fallback: str = "", engine_meta: dict[str, Any] | None = None) -> None:
        """Up to 0.3 (and the fallback of the 0.4 session): language detection, then one worker per track."""
        run_id = _run_id()
        asr_meta: dict[str, Any] = {}
        selection = str(getattr(transcriber, "selection_note", "") or "")
        if selection:
            result.messages.append(selection)
            log.info("Transkription: %s", selection)
        self._check_cancel()
        decision = self._decide_language(rec, transcriber, {"mic": fa.mic, "remote": fa.remote}, progress)
        result.language_note = str(decision.get("reason") or "")
        log.info("Sprache %s: %s", rec.folder.name, result.language_note)
        result.messages.append(f"Sprache: {result.language_note}")
        tcfg = self.cfg.transcription
        for i, (track, path) in enumerate((("mic", fa.mic), ("remote", fa.remote))):

            def track_progress(f: float, msg: str = "", i: int = i, track: str = track) -> None:
                # f < 0: indeterminate phase (model download/loading) - report the message, not "0 %"
                label = f"Spur {track}: {msg}" if msg else f"Spur {track}"
                progress(-1.0 if f < 0 else (i + f) / 2, label)

            self._check_cancel()  # the worker of the previous track is done; do not start the next one
            lang = str((decision.get("tracks") or {}).get(track, {}).get("language") or "") or None
            kwargs: dict[str, Any] = {"language": lang} if _accepts(transcriber.transcribe, "language") else {}
            asr: AsrResult = transcriber.transcribe(
                path,
                rec.asr_path(track),
                initial_prompt=prompt,
                hotwords=hotwords,
                progress=track_progress,
                **kwargs,
            )
            rec.save_asr(track, asr)
            asr_meta[track] = {"model": asr.model, "device": asr.device, "compute_type": asr.compute_type, "language": asr.language}
            q = quality.check(asr.segments, tcfg.repetition_warn_min_repeats, tcfg.compression_ratio_threshold)
            asr_meta[track]["quality"] = q
            for r in q["repetitions"]:
                log.warning("Spur %s: mögliche Wiederholungsschleife bei %.0f s: %r x%d (%s)",
                            track, r["start"], r["phrase"], r["repeats"], rec.folder.name)
            stats = getattr(transcriber, "last_stats", None)
            if isinstance(stats, dict) and stats:
                asr_meta[track]["timing"] = dict(stats)
                if stats.get("rtf") is not None:
                    log.info("Transkription Spur %s: %.1f s Audio in %.1f s (Echtzeitfaktor %.2f, Modell %s, %s/%s, Laden %.1f s)",
                             track, stats.get("audio_s", 0.0), stats.get("transcribe_s", 0.0), stats["rtf"],
                             asr.model, asr.device, asr.compute_type, stats.get("load_s", 0.0))
        tmeta: dict[str, Any] = {**asr_meta, "run_id": run_id, "settings": self.asr_settings(rec),
                                 "language_detection": decision, "finished_at": _now_iso()}
        if fallback:  # the effective settings are the individual values, not the profile's
            from callrec.asr.profiles import EIGENE, decoding_for

            tmeta["settings"]["effective_profile"] = decoding_for(tcfg, EIGENE).to_dict()
            tmeta["profile"] = EIGENE
            tmeta["fallback"] = {"reason": fallback, "path": "per_track",
                                 "beam_size": tcfg.beam_size, "temperature_fallback": tcfg.temperature_fallback}
        result.transcript_warnings = quality.warning_lines({t: asr_meta[t]["quality"] for t in ("mic", "remote")},
                                                           lambda x: fmt_ts(x))
        for w in result.transcript_warnings:
            result.messages.append(f"Warnung: {w}")
        if selection:
            tmeta["selection_note"] = selection
        tmeta["engine"] = {"requested": "whisper", **(engine_meta or {}), "used": "whisper"}
        rec.update_meta(["processing", "transcription"], tmeta)

    def _decide_language(self, rec: Recording, transcriber: Any, tracks: dict[str, Any],
                         progress: Callable[..., None]) -> dict[str, Any]:
        from callrec.asr import language as lang

        tcfg = self.cfg.transcription
        names = list(tracks)
        override = (self._language or "").strip().lower()
        if override and override != "auto":
            return lang.forced(override, names, "für diese Verarbeitung gewählt")
        if not override and tcfg.language != "auto":
            return lang.forced(tcfg.language, names, "fest eingestellt")
        candidates = list(tcfg.language_candidates)
        prior = candidates[0]
        detect = getattr(transcriber, "detect_languages", None)
        if detect is None:
            return {**lang.forced(prior, names, "Vorgabe – Spracherkennung nicht verfügbar"), "mode": "prior"}
        from callrec.asr.transcriber import TranscriptionCancelled

        # Detection is an optimisation: whatever goes wrong in it (worker, its output, the decision)
        # falls back to the prior language - only a user cancellation stops the transcription.
        try:
            raw = detect(tracks, rec.data_dir / "language_detect.json",
                         progress=lambda f, m="": progress(-1.0, m or "Sprache wird erkannt"))
            if not raw.get("multilingual_model", True):
                return lang.forced("en", names, "das gewählte Modell kann nur Englisch")
            windows = {t: list(((raw.get("tracks") or {}).get(t) or {}).get("windows") or []) for t in names}
            decision = lang.decide(windows, candidates, tcfg.language_switch_threshold, tcfg.language_min_speech_s)
            decision["detect_s"] = raw.get("detect_s")
            return decision
        except TranscriptionCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - see above
            log.warning("Spracherkennung fehlgeschlagen (%s: %s) - verwende %s", exc.__class__.__name__, exc, prior)
            return {**lang.forced(prior, names, "Vorgabe – Spracherkennung fehlgeschlagen"), "mode": "prior"}

    def _transcript_language(self, rec: Recording) -> str:
        """Detected/forced language of the call ("" if unknown, "de+en" if the tracks differ)."""
        tmeta = (rec.load_meta().get("processing") or {}).get("transcription") or {}
        langs = [str((tmeta.get(t) or {}).get("language") or "") for t in ("mic", "remote")]
        langs = [x for x in dict.fromkeys(langs) if x]
        return "+".join(langs)

    def _step_diarize(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        import json

        old_turns = load_turns(rec)
        old_speakers = rec.load_speakers()
        turns: list[SpeakerTurn] = []
        embeddings: dict[str, np.ndarray] = {}
        self_embedding: np.ndarray | None = None
        model_id = ""
        timing: dict[str, Any] = {}
        signal: dict[str, Any] = {}
        if self.cfg.diarization.enabled and self.c.speaker_worker is not None:
            turns, embeddings, self_embedding, model_id, signal, timing = self._diarize_in_child(rec, result, progress)
        elif self.cfg.diarization.enabled and self.c.diarizer_factory is not None:
            fa = self._audio(rec)
            t0 = awake_time()
            samples, sr = self.c.audio_loader(fa.remote, 16000)
            timing["audio_s"] = round(samples.size / sr, 1) if sr else 0.0
            if samples.size and float(np.max(np.abs(samples))) > 1e-4:
                t1 = awake_time()
                diarizer = self.c.diarizer_factory()
                timing["num_threads"] = getattr(diarizer, "num_threads", None)
                t2 = awake_time()
                turns = diarizer.diarize(samples, sr, lambda f: progress(0.8 * f, "Sprechertrennung"))
                t3 = awake_time()
                timing.update(load_s=round(t2 - t1, 2), diarize_s=round(t3 - t2, 2))
                embedder = None
                if self.c.embedder_factory is not None and turns:
                    embedder = self.c.embedder_factory()
                    model_id = embedder.model_id
                    progress(0.85, "Stimmmerkmale")
                    embeddings = speaker_embeddings(turns, samples, sr, embedder)
                timing["embed_s"] = round(awake_time() - t3, 2)
                t4 = awake_time()
                progress(0.92, "Mikrofonspur prüfen")
                self_embedding, signal = self._track_signals(rec, fa, samples, sr, embedder)
                timing["trackcheck_s"] = round(awake_time() - t4, 2)
            else:
                result.messages.append("Gegenseite ist stumm - keine Sprechertrennung.")
            del samples
            timing["total_s"] = round(awake_time() - t0, 2)
            if timing.get("audio_s"):
                timing["rtf"] = round(timing["total_s"] / timing["audio_s"], 3)
            log.info("Sprechertrennung %s: %s", rec.folder.name, timing)
        if timing:
            self._timing["diarization"] = timing
        rec.data_dir.mkdir(parents=True, exist_ok=True)
        rec.turns_path.write_text(
            json.dumps([t.__dict__ for t in turns], ensure_ascii=False), encoding="utf-8"
        )
        rec.save_embeddings(embeddings, model_id, self_embedding)
        rec.save_raw_diarization(turns, embeddings, model_id)  # unbounded; the identification limits the count
        rec.save_trackcheck({"signal": signal} if signal else {})
        # Speaker ids of the earlier diarization are no longer valid; manual assignments are
        # carried over to the new clusters where the speaking times clearly overlap.
        carried = carry_over_assignments(old_turns, old_speakers, turns)
        if rec.speakers_path.exists():
            rec.speakers_path.unlink()
        # automatic contributions of the old clusters to voice profiles are no longer valid
        self.c.profiles.forget(rec.uid, sources=AUTO_SOURCES)
        if carried:
            rec.save_speakers(carried)
            result.messages.append(f"{len(carried)} manuelle Sprecherzuordnung(en) übernommen.")
        rec.update_meta(
            ["processing", "diarization"],
            {
                "backend": "sherpa-onnx" if turns else "none",
                "embedding_model": model_id,
                "speakers": len({t.speaker for t in turns}),
                "run_id": _run_id(),
                "settings": self.diarization_settings(),
                "timing": timing,
                "finished_at": _now_iso(),
            },
        )

    # -- speaker separation in a child process (0.4) -----------------------------------------------
    def _start_parallel_diarization(self, rec: Recording) -> None:
        """Start the speaker separation now, alongside the transcription (own process, 2 threads)."""
        import threading

        fa = self._audio(rec) if find_audio(rec.folder) is not None else None
        if fa is None or self.c.speaker_worker is None:
            return
        box: dict[str, Any] = {"progress": 0.0}
        worker = self.c.speaker_worker

        def run() -> None:

            t0 = awake_time()
            try:
                box["result"] = worker(fa.remote, PARALLEL_DIAR_THREADS, rec.data_dir,
                                       lambda f: box.__setitem__("progress", f))
            except BaseException as exc:  # noqa: BLE001 - raised again in the diarize step
                box["error"] = exc
            box["wall_s"] = round(awake_time() - t0, 2)

        th = threading.Thread(target=run, name="diarize-parallel", daemon=True)
        box["thread"] = th
        self._parallel = box
        log.info("Sprechertrennung startet parallel zur Transkription (%d Threads)", PARALLEL_DIAR_THREADS)
        th.start()

    def _join_parallel(self) -> dict[str, Any] | None:
        box, self._parallel = self._parallel, None
        if box is None:
            return None
        box["thread"].join()
        return box

    def _diarize_in_child(self, rec: Recording, result: ProcessResult, progress: Callable[..., None],
                          ) -> tuple[list[SpeakerTurn], dict[str, np.ndarray], np.ndarray | None, str,
                                     dict[str, Any], dict[str, Any]]:

        from callrec.speakers.threads import effective_threads

        fa = self._audio(rec)
        t0 = awake_time()
        box = self._join_parallel()
        if box is not None and "error" in box:
            err = box["error"]
            if is_cancellation(err) or self._should_cancel() or not isinstance(err, Exception):
                raise err
            # e.g. out of memory next to the Whisper worker: once more on its own, as in 0.3 (0.4.4: or ended
            # during a long call to free its memory - then it runs again once the call is over)
            log.warning("Parallele Sprechertrennung fehlgeschlagen (%s) - neuer Versuch allein", err)
            box = None
        if box is not None:
            raw = box["result"]
            parallel = True
        else:
            assert self.c.speaker_worker is not None
            from callrec import throttle

            while True:  # a worker ended during a long call (memory freed) runs again after it
                self._wait_while_busy(lambda s, f, m: progress(f, m), "diarize")
                t = throttle.current(self.cfg.processing.during_call)
                threads = effective_threads(self.cfg.diarization.num_threads)
                if t.action == throttle.GENTLE and self.cfg.diarization.num_threads <= 0:
                    threads = min(threads, throttle.GENTLE_THREADS)
                try:
                    raw = self.c.speaker_worker(fa.remote, threads, rec.data_dir,
                                                lambda f: progress(0.9 * f, "Sprechertrennung"))
                    break
                except throttle.WorkerUnloaded:
                    log.info("Sprechertrennung während des Calls beendet - läuft nach dem Call erneut")
            parallel = False
        timing: dict[str, Any] = {**dict(raw.get("timing") or {}), "parallel": parallel}
        if box is not None:
            timing["parallel_wall_s"] = box.get("wall_s")
        turns = [SpeakerTurn(float(t["start"]), float(t["end"]), str(t["speaker"])) for t in raw.get("turns") or []]
        embeddings = {k: np.asarray(v, dtype=np.float32) for k, v in (raw.get("embeddings") or {}).items()}
        model_id = str(raw.get("model_id") or "")
        if raw.get("silent"):
            result.messages.append("Gegenseite ist stumm - keine Sprechertrennung.")
        self_embedding: np.ndarray | None = None
        signal: dict[str, Any] = {}
        t4 = awake_time()
        progress(0.92, "Mikrofonspur prüfen")
        remote_env = None
        env_path = raw.get("envelope")
        if env_path:
            try:
                remote_env = np.load(str(env_path))
            except (OSError, ValueError):
                remote_env = None
        if not raw.get("silent"):
            embedder = self.c.embedder_factory() if self.c.embedder_factory is not None and turns else None
            self_embedding, signal = self._track_signals(rec, fa, None, 16000, embedder, remote_env=remote_env)
        if env_path:
            try:
                Path(str(env_path)).unlink()
            except OSError:
                pass
        timing["trackcheck_s"] = round(awake_time() - t4, 2)
        timing["total_s"] = round(awake_time() - t0, 2)
        if timing.get("audio_s"):
            timing["rtf"] = round(float(timing.get("load_audio_s", 0) or 0) / timing["audio_s"]
                                  + float(timing.get("diarize_s", 0) or 0) / timing["audio_s"]
                                  + float(timing.get("embed_s", 0) or 0) / timing["audio_s"], 3)
        log.info("Sprechertrennung %s: %s", rec.folder.name, timing)
        return turns, embeddings, self_embedding, model_id, signal, timing

    def _track_signals(self, rec: Recording, fa: Any, remote: np.ndarray | None, sr: int,
                       embedder: Embedder | None, remote_env: np.ndarray | None = None,
                       ) -> tuple[np.ndarray | None, dict[str, Any]]:
        """Loudness-envelope correlation of both tracks and the embedding of the mic track.

        Computed once per diarization (both need the audio) and cached in the recording; the
        identification only reads them, so re-checking the assignment never touches the audio."""
        from callrec.speakers import leakage, trackcheck
        from callrec.speakers.diarize import embed_spans

        try:
            if remote_env is None:
                if remote is None:
                    remote, sr = self.c.audio_loader(fa.remote, 16000)
                remote_env = trackcheck.envelope(remote, sr)
            mic, msr = self.c.audio_loader(fa.mic, 16000)
            mic_env = trackcheck.envelope(mic, msr)
            corr, lag = trackcheck.envelope_correlation(mic_env, remote_env)
            signal: dict[str, Any] = {"envelope_corr": round(corr, 3), "lag_s": round(lag, 2)}
            # 0.5.2: both envelopes are kept (small: 2 bytes per 20 ms) - the direction of a leak between the
            # tracks is judged per remote speaker at identification time, after the speaker limit
            rec.save_envelopes(mic_env, np.asarray(remote_env))
            emb = None
            if embedder is not None:
                # your voice only where the remote track is silent: the whole mic track also holds the other
                # side when it leaks into the microphone (0.5.1 then took the remote person for you)
                spans = leakage.mic_only_spans(trackcheck.speech_spans(rec.load_asr("mic")), np.asarray(remote_env))
                if spans:
                    emb = embed_spans(spans, mic, msr, embedder, max_total_s=60.0, label="Mikrofonspur")
                signal["self_embedding"] = "mic_only"
            return emb, signal
        except Exception:  # noqa: BLE001 - a diagnostic must never fail the processing
            log.warning("Prüfung der Mikrofonspur fehlgeschlagen (%s)", rec.folder.name, exc_info=True)
            return None, {}

    # -- identification ------------------------------------------------------
    def self_name(self, rec: Recording) -> str:
        from callrec.selfname import display_name

        return display_name(self.cfg, rec.self_person())

    def _participants(self, rec: Recording) -> list[Person]:
        """This recording's participants without you."""
        from callrec.selfname import self_people
        from callrec.speakers.names import is_one_of, persons_match

        me_all = self_people(self.cfg, rec.self_person())
        out: list[Person] = []
        for p in rec.participants():
            if not is_one_of(p, me_all) and not any(persons_match(p, q) for q in out):
                out.append(p)
        return out

    def plan_bound(self, rec: Recording) -> tuple[list[SpeakerTurn], dict[str, np.ndarray], str,
                                                  dict[str, SpeakerInfo], dict[str, Any]]:
        """The diarization as the identification should use it: the unbounded result with the number
        of remote speakers limited to the participants (``speakers.limit_to_participants``, lifted per
        recording by "Weitere Sprecher zulassen"). Works on the cached turns and embeddings only.

        Returns (turns, embeddings, model_id, speakers carried over, bound meta); reads only."""
        from callrec.speakers import trackcheck
        from callrec.speakers.bound import merge_to_bound
        from callrec.speakers.diarize import speech_seconds

        cur_turns = load_turns(rec)
        cur_emb, model_id = rec.load_embeddings()
        cur_sp = rec.load_speakers()
        raw = rec.load_raw_diarization()
        raw_turns, raw_emb, raw_model = raw if raw is not None else (cur_turns, cur_emb, model_id)
        meta = rec.load_meta()
        lifted = bool((meta.get("speaker_limit") or {}).get("lifted"))
        sc = self.cfg.speakers
        classified = self.classified_participants(rec)
        participants = [c.person for c in classified if not c.excluded]
        # the limit counts everybody who can be a voice (rooms and distribution lists cannot). People who
        # declined or did not answer are not *expected* (single-participant rule, elimination), but they do
        # join: counting only the expected ones merged a declined person's voice into an invitee's, whose name
        # it then carried (0.4.1 before this review). Down to the expected count only clusters that are
        # clearly one voice split in two are merged (soft_bound)
        n_expected = sum(1 for c in classified if c.expected) or len(participants)
        bound = (len(participants) + sc.extra_remote_speakers
                 if sc.limit_to_participants and participants and not lifted else None)
        leak = self.leak_report(rec, raw_turns)
        report = trackcheck.check(rec.load_asr("mic"), rec.load_asr("remote"), raw_turns, raw_emb,
                                  rec.load_self_embedding(), rec.load_trackcheck().get("signal"), meta.get("devices"),
                                  leak=leak)
        keep = carry_over_assignments(cur_turns, cur_sp, raw_turns)
        keep_apart = {sid: i.name for sid, i in keep.items() if i.source == SOURCE_MANUAL}
        # only a cluster that IS your voice by level and timing is left out of the count - a mere suspicion
        # (same words / similar voice, which an echo of the other side produces just as well) never
        exclude = {sid for sid in report.self_suspects if report.measured_self(sid)} | {
            sid for sid, i in keep.items() if i.source == SOURCE_SELF_ECHO}
        # short fragments are not a participant: neither counted for the limit nor merged into a voice
        from callrec.speakers.fragments import minor_ids

        fragments = minor_ids(raw_turns, sc.min_named_speech_s, set(keep))
        exclude |= fragments
        soft = (n_expected + sc.extra_remote_speakers if bound is not None and n_expected < len(participants)
                else None)
        res = merge_to_bound(raw_turns, raw_emb, speech_seconds(raw_turns), bound, keep_apart, exclude,
                             named_merge_min=max(sc.match_threshold, NAMED_MERGE_MIN), soft_bound=soft)
        raw_n = len({t.speaker for t in raw_turns})
        info: dict[str, Any] = {"participants": len(participants), "expected": n_expected if participants else 0, "bound": bound, "lifted": lifted,
                                "raw_speakers": raw_n, "speakers": len({t.speaker for t in res.turns}),
                                "merged": res.merged, "fragments": sorted(fragments), "changed": False}
        same = [(t.start, t.end, t.speaker) for t in res.turns] == \
            [(t.start, t.end, t.speaker) for t in sorted(cur_turns, key=lambda t: (t.start, t.end))]
        if same:
            return cur_turns, cur_emb, model_id, cur_sp, info
        info["changed"] = True
        carried = carry_over_assignments(cur_turns, cur_sp, res.turns) if cur_turns else {}
        # a decision of yours follows its cluster into the merged one, whatever its share of the time
        import dataclasses

        for raw_sid, decided in keep.items():
            new_sid = res.mapping.get(raw_sid)
            if new_sid is not None and new_sid not in carried:
                carried[new_sid] = dataclasses.replace(decided, id=new_sid)
        return res.turns, res.embeddings, raw_model or model_id, carried, info

    def leak_report(self, rec: Recording, turns: list[SpeakerTurn]) -> Any:
        """Direction of a leak between the tracks per remote speaker (:mod:`callrec.speakers.leakage`).

        Recordings processed before 0.5.2 have no cached envelopes: they are computed once from the audio
        (if it still exists), and the embedding of your own voice is rebuilt from the parts where only the
        microphone is active - so "Sprecher neu erkennen" repairs a remote speaker taken for you."""
        from callrec.speakers import leakage

        env = rec.load_envelopes()
        if env is None and not self.readonly_signals:
            env = self._backfill_track_signals(rec)
        if env is None:
            return None
        return leakage.analyse(env[0], env[1], turns)

    def _backfill_track_signals(self, rec: Recording) -> tuple[np.ndarray, np.ndarray] | None:
        from callrec.speakers import leakage, trackcheck
        from callrec.speakers.diarize import embed_spans

        fa = find_audio(rec.folder)
        if fa is None:
            return None
        try:
            mic, msr = self.c.audio_loader(fa.mic, 16000)
            remote, rsr = self.c.audio_loader(fa.remote, 16000)
            mic_env, rem_env = trackcheck.envelope(mic, msr), trackcheck.envelope(remote, rsr)
            del remote
            rec.save_envelopes(mic_env, rem_env)
            tc = rec.load_trackcheck()
            sig = dict(tc.get("signal") or {})
            if sig.get("self_embedding") != "mic_only" and self.c.embedder_factory is not None:
                embs, model_id = rec.load_embeddings()
                spans = leakage.mic_only_spans(trackcheck.speech_spans(rec.load_asr("mic")), rem_env)
                emb = embed_spans(spans, mic, msr, self.c.embedder_factory(), max_total_s=60.0,
                                  label="Mikrofonspur") if spans else None
                rec.save_embeddings(embs, model_id, emb)
                sig["self_embedding"] = "mic_only"
                rec.save_trackcheck({**tc, "signal": sig})
            return mic_env, rem_env
        except Exception:  # noqa: BLE001 - a diagnostic must never fail the processing
            log.warning("Hüllkurven der Spuren nicht berechnet (%s)", rec.folder.name, exc_info=True)
            return None

    def classified_participants(self, rec: Recording) -> list[Any]:
        """This recording's participants without you, each with its kind (expected / optional /
        declined / room), see :mod:`callrec.speakers.candidates`."""
        from callrec.speakers.candidates import classify

        return classify(self._participants(rec), rec.load_meta().get("event"))

    def compute_identification(self, rec: Recording, diar: tuple[Any, ...] | None = None,
                               ) -> tuple[dict[str, SpeakerInfo], dict[str, Any], list[Any]]:
        """(speakers, identification meta, profile updates) - reads only, changes nothing.

        Rule ("participants", default, see :mod:`callrec.speakers.identify`): a remote speaker is named
        automatically only as a participant of THIS recording (calendar invitation, entered at the
        start, via "Teilnehmende bearbeiten"/"Termin zuordnen", or assigned by you) or a person set to
        "immer erkennen". Assignments you made (source "manual"/"self_echo") are always kept."""
        from callrec.selfname import self_people
        from callrec.speakers import trackcheck
        from callrec.speakers.diarize import speech_seconds

        if diar is not None:  # (turns, embeddings, model_id, speakers) from plan_bound
            turns, embeddings, model_id, old = diar[0], diar[1], diar[2], diar[3]
        else:
            turns = load_turns(rec)
            embeddings, model_id = rec.load_embeddings()
            old = rec.load_speakers()
        me = rec.self_person()
        sc = self.cfg.speakers
        speakers: dict[str, SpeakerInfo] = {
            SELF_SPEAKER_ID: SpeakerInfo(id=SELF_SPEAKER_ID, label="Ich", name=self.self_name(rec), email=me.email,
                                         source=SOURCE_SELF)
        }
        ids = list(dict.fromkeys(t.speaker for t in sorted(turns, key=lambda t: t.start)))
        for n, sid in enumerate(ids, 1):
            speakers[sid] = SpeakerInfo(id=sid, label=f"Sprecher {n}")
        for sid, info in old.items():
            if sid in speakers and sid != SELF_SPEAKER_ID and info.source in USER_DECIDED:
                info.label = speakers[sid].label
                info.clear_hints()
                info.rule = ""
                speakers[sid] = info
        meta = rec.load_meta()
        report = trackcheck.check(rec.load_asr("mic"), rec.load_asr("remote"), turns, embeddings,
                                  rec.load_self_embedding(), rec.load_trackcheck().get("signal"), meta.get("devices"),
                                  leak=self.leak_report(rec, turns))
        speech = speech_seconds(turns)
        me_all = self_people(self.cfg, me)
        classified = self.classified_participants(rec)
        participants = [c.person for c in classified if not c.excluded]
        strict = sc.match_scope == "participants"
        from callrec.speakers.fragments import minor_ids

        decided = {sid for sid in ids if speakers[sid].source in USER_DECIDED}
        fragments = minor_ids(turns, sc.min_named_speech_s, decided)
        for sid in fragments:
            info = speakers[sid]
            info.minor = True
            info.note = (f"kurzes Fragment ({speech.get(sid, 0.0):.1f} s Sprache, weniger als "
                         f"{sc.min_named_speech_s:.0f} s) – nicht zur Zuordnung angeboten")
        for sid in ids:
            if sid not in decided and sid not in fragments and sid in report.self_suspects:
                speakers[sid].self_suspect = True
                if not report.measured_self(sid):
                    speakers[sid].note = ("Hinweis: Stimme ähnelt der eigenen Spur – falls das die eigene Stimme ist: "
                                          "„Das bin ich“")
        learn: list[Any] = []
        outcomes: dict[str, Any] = {}
        if strict:
            outcomes, learn = self._identify_participants(rec, ids, speakers, turns, embeddings, model_id, speech,
                                                          fragments, report, classified, me_all, meta)
        else:
            learn = self._identify_all_profiles(rec, ids, speakers, embeddings, model_id, speech, fragments,
                                                report, participants, me_all)
        ident = {
            "rule": IDENTIFY_RULE,
            "scope": sc.match_scope,
            "policy": sc.ask_policy,  # 0.5.2: when an automatic name is a question
            "app_version": __import__("callrec").__version__,
            "participants": len(participants),
            "expected": sum(1 for c in classified if c.expected),
            "participant_kinds": [{"expected": c.expected, "excluded": c.excluded, "why": c.why} for c in classified],
            "auto": sum(1 for s in speakers.values() if s.source == SOURCE_AUTO),
            "manual": sum(1 for s in speakers.values() if s.source in USER_DECIDED),
            "speech_s": speech,
            "fragments": sorted(fragments),
            "min_named_speech_s": sc.min_named_speech_s,
            "decisions": {sid: {"match": o.name, "rule": o.rule, "reason": o.why, "score": o.score,
                                "learn": o.learn, "confirm": o.confirm, **o.explain}
                          for sid, o in outcomes.items()},
            "trackcheck": report.to_dict(),
        }
        return speakers, ident, learn

    def _identify_participants(self, rec: Recording, ids: list[str], speakers: dict[str, SpeakerInfo],
                               turns: list[SpeakerTurn], embeddings: dict[str, np.ndarray], model_id: str,
                               speech: dict[str, float], fragments: set[str], report: Any, classified: list[Any],
                               me_all: list[Person], meta: dict[str, Any]) -> tuple[dict[str, Any], list[Any]]:
        from callrec.speakers.identify import Params, Voice, build_candidates, identify

        sc = self.cfg.speakers
        participants = [c.person for c in classified if not c.excluded]
        expected = [c.person for c in classified if c.expected]
        profiles = [p for p in self.c.profiles.all_profiles() if p.model_id == model_id] if model_id else []
        cands, others = build_candidates(participants, expected, profiles, me_all)
        voices: list[Voice] = []
        for sid in ids:
            info = speakers[sid]
            blocked = ""
            if sid in fragments:
                blocked = info.note
            elif report.measured_self(sid):
                # measured (mic is the source, at your speaking level): your voice on the remote track. A mere
                # suspicion never blocks - the participant rules still apply to the voice (0.5.2)
                blocked = "die eigene Stimme (auf der Spur der Gegenseite: Mithören/Sidetone gemessen)"
            elif info.source == SOURCE_SELF_ECHO:
                blocked = "als eigene Stimme markiert"
            decided = info.name if info.source == SOURCE_MANUAL else ""
            voices.append(Voice(sid, embeddings.get(sid), speech.get(sid, 0.0), decided=decided, blocked=blocked))
        lifted = bool((meta.get("speaker_limit") or {}).get("lifted"))
        params = Params.from_config(sc)
        if not sc.limit_to_participants or lifted:
            params.single = False  # more voices than invited are allowed: one voice proves nothing
        merged = (((meta.get("processing") or {}).get("diarization") or {}).get("bound") or {}).get("merged") or []
        merged_apart = any(len(m) >= 3 and float(m[2]) < SOLE_MIN_MERGE_SIMILARITY for m in merged)
        from callrec.speakers.calibrate import Calibrator
        from callrec.speakers.names import is_one_of

        # calibrated scores against the voices of everybody else the installation knows (0.5.2); what this
        # recording itself taught a profile never counts for it
        cal = Calibrator([p for p in profiles if not is_one_of(p.person, me_all)], ignore_recording=rec.uid)
        outcomes = identify(voices, cands, others, params, recording=rec.uid, has_participants=bool(participants),
                            mic_unreliable=report.mic_unreliable, merged_apart=merged_apart, cal=cal,
                            participant_list=bool(classified) or bool(meta.get("event")))
        learn: list[Any] = []
        for sid, o in outcomes.items():
            info = speakers[sid]
            if info.source in USER_DECIDED or sid in fragments:
                continue
            hint = info.note if info.self_suspect and not report.measured_self(sid) else ""
            if o.name:
                info.name, info.email, info.profile_id = o.name, o.email, o.profile_id
                info.score, info.source, info.rule = o.score, SOURCE_AUTO, o.rule
                info.needs_confirmation = o.confirm
                info.note = o.why + (f" – {hint}" if hint else "")
                if o.suggestion is not None:  # named after the invitation, but the voice sounds like somebody else
                    info.suggested_name, info.suggested_email = o.suggestion[0], o.suggestion[1]
                    info.suggested_score = round(o.suggestion[2], 4)
                if o.learn == "auto" and not sc.auto_update_on_match:
                    o.learn = ""
                if o.learn and model_id and sid in embeddings:
                    learn.append((Person(o.name, o.email), sid, embeddings[sid], speech.get(sid, 0.0), o.learn,
                                  o.profile_id))
            else:
                if report.measured_self(sid):
                    info.note = info.note or o.why
                else:
                    info.note = o.why + (f" – {hint}" if hint and o.why else hint)
                info.preselect_name, info.preselect_profile_id = o.preselect, o.preselect_profile_id
                info.preselect_score = o.preselect_score
                if o.suggestion is not None:
                    info.suggested_name, info.suggested_email = o.suggestion[0], o.suggestion[1]
                    info.suggested_score = round(o.suggestion[2], 4)
        return outcomes, learn

    def _identify_all_profiles(self, rec: Recording, ids: list[str], speakers: dict[str, SpeakerInfo],
                               embeddings: dict[str, np.ndarray], model_id: str, speech: dict[str, float],
                               fragments: set[str], report: Any, participants: list[Person],
                               me_all: list[Person]) -> list[Any]:
        """match_scope = "all_profiles" (behaviour of earlier versions, opt-in): every profile competes."""
        sc = self.cfg.speakers
        open_ids = [sid for sid in ids if speakers[sid].source not in USER_DECIDED and sid not in fragments]
        not_eligible: dict[str, str] = {}
        for sid in open_ids:
            if report.measured_self(sid):
                not_eligible[sid] = "die eigene Stimme (auf der Spur der Gegenseite: Mithören/Sidetone gemessen)"
            elif speech.get(sid, 0.0) < sc.min_match_speech_s:
                not_eligible[sid] = (f"zu wenig Sprache für eine automatische Erkennung ({speech.get(sid, 0.0):.0f} s, "
                                     f"mindestens {sc.min_match_speech_s:.0f} s)")
        to_match = {sid: embeddings[sid] for sid in open_ids if sid in embeddings}
        decisions = self.c.profiles.decide(
            # against every profile the 0.4.0 values stay the floor (the relaxed values are safe only
            # because the participants' profiles compete among themselves)
            to_match, model_id, participants=None, threshold=max(sc.match_threshold, LEGACY_ALL_THRESHOLD),
            margin=max(sc.match_margin, LEGACY_ALL_MARGIN),
            exclude=me_all, not_eligible=not_eligible, bonus=sc.invitee_bonus, preferred=participants,
            ignore_recording=rec.uid) if to_match and model_id else {}
        learn: list[Any] = []
        for sid in open_ids:
            info, d = speakers[sid], decisions.get(sid)
            if d is None:
                info.note = info.note or not_eligible.get(sid, "")
                continue
            if d.match is not None:
                m = d.match
                info.name, info.email, info.profile_id = m.profile.name, m.profile.email, m.profile.id
                info.score, info.source, info.rule = round(m.similarity, 4), SOURCE_AUTO, "profile"
                if (sc.auto_update_on_match and m.similarity >= max(sc.auto_update_threshold, 0.75)
                        and speech.get(sid, 0.0) >= sc.min_learn_speech_s):
                    learn.append((m.profile.person, sid, embeddings[sid], speech.get(sid, 0.0), "auto", m.profile.id))
            else:
                info.note = d.reason
                if d.suggestion is not None:
                    s = d.suggestion
                    info.suggested_name, info.suggested_email = s.profile.name, s.profile.email
                    info.suggested_score = round(s.similarity, 4)
        return learn

    def _step_identify(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:

        t0 = awake_time()
        import json

        before = rec.load_speakers()
        turns, embs, model_id, carried, binfo = self.plan_bound(rec)
        rid = rec.uid
        if binfo["changed"]:
            if rec.load_raw_diarization() is None:  # recording of an earlier version: keep the original
                old_emb, old_model = rec.load_embeddings()
                rec.save_raw_diarization(load_turns(rec), old_emb, old_model)
            rec.turns_path.write_text(json.dumps([t.__dict__ for t in turns], ensure_ascii=False), encoding="utf-8")
            rec.save_embeddings(embs, model_id, rec.load_self_embedding())
            rec.save_speakers(carried)
            if binfo["speakers"] < binfo["raw_speakers"]:
                result.messages.append(f"Sprecher der Gegenseite auf {binfo['speakers']} begrenzt (Teilnehmende des "
                                       f"Termins); zuvor {binfo['raw_speakers']} getrennte Stimmen.")
        rec.update_meta(["processing", "diarization", "bound"], {k: v for k, v in binfo.items() if k != "changed"})
        speakers, ident, learn = self.compute_identification(rec, (turns, embs, model_id, rec.load_speakers()))
        # automatic contributions of an earlier run of this recording are replaced, never repeated
        self.c.profiles.forget(rid, sources=AUTO_SOURCES)
        for person, sid, emb, secs, source, pid in learn:
            try:
                prof = self.c.profiles.learn(person.name, person.email, emb, model_id, recording=rid, speaker=sid,
                                             source=source, seconds=secs, title=rec.title(), folder=rec.folder.name,
                                             profile_id=pid)
            except ValueError:
                log.warning("Stimmprofil nicht aktualisiert (%s %s)", rec.folder.name, sid, exc_info=True)
                continue
            speakers[sid].profile_id = prof.id
        entries = [(s.profile_id, {"speaker": sid, "how": s.rule, "score": s.score, "folder": rec.folder.name})
                   for sid, s in speakers.items() if s.source == SOURCE_AUTO and s.profile_id and s.rule]
        self.c.profiles.record_outcomes(rid, entries, speakers={sid for sid, s in speakers.items()
                                                                if s.source not in USER_DECIDED})
        rec.save_speakers(speakers)
        mark_summary_outdated(rec, before, speakers)
        ident["timing"] = {"identify_s": round(awake_time() - t0, 3)}
        ident["at"] = _now_iso()
        rec.update_meta(["processing", "identification"], ident)
        for w in ident["trackcheck"]["warnings"]:
            result.messages.append(f"Hinweis: {w}")
            log.warning("%s: %s", rec.folder.name, w)
        for text in ident["trackcheck"].get("info") or []:
            _notice_once(text)  # a calm fact (e.g. open-ear headset): once, not after every call
            log.info("%s: %s", rec.folder.name, text)
        result.unassigned_speakers = sum(1 for s in speakers.values() if not s.name and not s.minor)

    def preview_identification(self, rec: Recording) -> list[tuple[str, str, str]]:
        """ "Sprecherzuordnung neu prüfen": what would change, as (label, before, after); nothing is saved."""
        turns, embs, model_id, carried, _b = self.plan_bound(rec)
        new, _ident, _learn = self.compute_identification(rec, (turns, embs, model_id, carried))
        old = rec.load_speakers()
        out: list[tuple[str, str, str]] = []
        for sid, info in new.items():
            if sid == SELF_SPEAKER_ID:
                continue
            before = old.get(sid)
            b = before.display if before is not None else info.label
            if info.minor and not (before is not None and before.minor):
                out.append((info.label, b, "kurzes Fragment – wird nicht mehr zur Zuordnung angeboten"))
                continue
            if b != info.display:
                out.append((info.label, b, info.display + (f" – {info.note}" if info.note and not info.name else "")))
        # speakers that the limit to the participants merges away must not vanish from the preview
        for sid, info in old.items():
            if sid != SELF_SPEAKER_ID and sid not in new:
                out.append((info.label, info.display, "mit einem anderen Sprecher zusammengelegt (gleiche Person)"))
        return out

    def _step_render(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        mic = rec.load_asr("mic")
        remote = rec.load_asr("remote")
        if mic is None or remote is None:
            raise FileNotFoundError("Transkription fehlt (Schritt 'transcribe' ausführen)")
        turns = load_turns(rec)
        speakers = rec.load_speakers()
        if not speakers:
            self._step_identify(rec, result, progress)
            speakers = rec.load_speakers()
        tc = self.cfg.transcript
        gap, max_len = tc.split_pause_s, tc.max_paragraph_s
        join_gap = tc.merge_max_gap_s if tc.merge_same_speaker else None
        self._apply_self_name(rec, speakers)
        # 0.5.2: the other side audible on the microphone - their words on the mic transcript are copies
        # (they would appear twice, once under your name): kept once, under the remote speaker
        from callrec.speakers.leakage import LeakReport, echo_source, leaked_mic_words, to_db, without_words

        ident0 = ((rec.load_meta().get("processing") or {}).get("identification") or {})
        source_ok = echo_source(ident0.get("trackcheck"))
        echo_removed = 0
        leak0 = LeakReport.from_dict((ident0.get("trackcheck") or {}).get("leak"))
        env = rec.load_envelopes() if source_ok is not None and leak0 is not None else None
        if source_ok is not None and env is not None and leak0 is not None and leak0.own_level_db is not None:
            # only words that are quiet on the microphone (a copy, not your own voice) - measured, never guessed
            mine = {sid for sid, s in speakers.items() if s.source == SOURCE_SELF_ECHO}
            drop = leaked_mic_words(mic, remote, turns, lambda sid: sid not in mine and source_ok(sid),
                                    mic_db=to_db(env[0]), own_level_db=leak0.own_level_db)
            if drop:
                mic = without_words(mic, drop)
                echo_removed = len(drop)
        rec.update_meta(["processing", "echo_removed_words"], echo_removed)
        mic_u = assign_single(mic, SELF_SPEAKER_ID, "mic", max_gap=gap, max_len=max_len)
        self_ids = {sid for sid, s in speakers.items() if s.source == SOURCE_SELF_ECHO}
        if turns:
            from callrec.speakers.assign import words_of
            from callrec.speakers.fragments import plan_fragments

            embs, _model = rec.load_embeddings()
            plan = plan_fragments(turns, speakers, embs, self.cfg.speakers.match_threshold,
                                  self.cfg.speakers.min_named_speech_s, margin=self.cfg.speakers.match_margin)
            rec.update_meta(["processing", "fragments"], plan.record)
            remote_u = assign_remote(remote, plan.turns, max_gap=gap, max_len=max_len, self_ids=self_ids,
                                     self_speaker=SELF_SPEAKER_ID, mic_words=words_of(mic) if self_ids else None)
        else:
            remote_u = assign_single(remote, "S1", "remote", max_gap=gap, max_len=max_len)
            speakers.setdefault("S1", SpeakerInfo(id="S1", label="Gegenseite"))
        if any(u.speaker == UNKNOWN for u in remote_u):
            speakers.setdefault(UNKNOWN, SpeakerInfo(id=UNKNOWN, label="Unbekannt"))
        rec.save_speakers(speakers)
        utterances = merge_utterances(mic_u, remote_u, join_gap=join_gap)
        if tc.apply_replacements and self.c.replacements:
            for u in utterances:
                u.text = apply_replacements(u.text, self.c.replacements)
        rec.save_utterances(utterances)
        meta = rec.load_meta()
        proc = meta.get("processing") or {}
        tmeta = proc.get("transcription") or {}
        dmeta = proc.get("diarization") or {}
        note = ""
        if tmeta.get("mic"):
            m = tmeta["mic"]
            used = str((tmeta.get("engine") or {}).get("used") or "whisper")
            if used == "nano":
                note = f"Transcribe 2 Nano (Versuch) ({m.get('device', '')}"
            else:
                note = f"faster-whisper {m.get('model', '')} ({m.get('device', '')}"
            note += f", {m['compute_type']})" if m.get("compute_type") and m.get("device") == "cpu" else ")"
            session_rtf = (tmeta.get("timing") or {}).get("rtf")
            rtf = (m.get("timing") or {}).get("rtf")
            if session_rtf is not None:  # 0.4: both tracks in one session, per second of the call
                note += f", Echtzeitfaktor {session_rtf:.2f} für beide Spuren"
                if tmeta.get("profile"):
                    from callrec.asr.profiles import label as profile_label

                    note += f", Profil {profile_label(str(tmeta['profile']))}"
            elif rtf is not None:
                note += f", Echtzeitfaktor {rtf:.2f}"
            if tmeta.get("selection_note"):
                note += f" – {tmeta['selection_note']}"
            if (tmeta.get("engine") or {}).get("requested") == "nano" and used != "nano":
                note += " – Transcribe 2 Nano war gewählt, Whisper hat übernommen"
        settings = {
            "transcription": tmeta.get("settings", {}),
            "diarization": dmeta.get("settings", {}),
            "rendering": self.render_settings(),
            "preset": self.cfg.active_preset,
        }
        fp = fingerprint({"asr": tmeta.get("run_id"), "diar": dmeta.get("run_id"), "render": settings["rendering"]})
        adopt_legacy(rec, "transcript")
        prev = latest(rec, "transcript")
        n = int(prev["version"]) + (0 if prev and prev.get("fingerprint") == fp else 1) if prev else 1
        preset = f", Preset {self.cfg.active_preset}" if self.cfg.active_preset else ""
        from callrec.asr.language import header_text, language_name

        lang_note = header_text(tmeta.get("language_detection") or {})
        if not lang_note and mic.language:
            lang_note = language_name(mic.language) if mic.language == remote.language else \
                f"Ich: {language_name(mic.language)}, Gegenseite: {language_name(remote.language)}"
        warnings = quality.warning_lines({t: (tmeta.get(t) or {}).get("quality") or {} for t in ("mic", "remote")},
                                         lambda x: fmt_ts(x))
        ident = proc.get("identification") or {}
        md = render_markdown(
            rec.title(), rec.started_at(), rec.duration() or mic.duration, rec.participants(), utterances, speakers, note,
            ts_format=tc.timestamp_format, join_gap=join_gap, version_note=f"v{n}{preset}",
            language_note=lang_note, warnings=warnings, self_line=self_track_line(utterances, speakers),
            capture_notes=list((ident.get("trackcheck") or {}).get("warnings") or []),
            info_notes=[f"Gegenseite war auf dem Mikrofon zu hören – {echo_removed} doppelt erkannte Wörter aus der "
                        "eigenen Spur entfernt (sie stehen bei der Gegenseite)."] if echo_removed else [],
            missing_notes=missing_notes(meta),
            auto_notes=auto_name_notes(speakers, {u.speaker for u in utterances}),
        )
        notes = missing_notes(meta)
        if notes:
            result.remote_missing = " ".join(notes)
            log.warning("%s: Aufnahme unvollständig: %s", rec.folder.name, result.remote_missing)
        spoken, unassigned, _silent = speaker_lists(utterances, speakers)
        result.unassigned_speakers = len(unassigned)
        # for the recording list of the main window (cheap to read, no utterances needed)
        with_text = {u.speaker for u in utterances}
        unconfirmed = sum(1 for s in speakers.values() if s.source == SOURCE_AUTO and s.name and s.needs_confirmation
                          and not s.minor and s.id in with_text)
        rec.update_meta(["processing", "speakers"], {"spoken": len(spoken), "unassigned": len(unassigned),
                                                     "unconfirmed": unconfirmed, "at": _now_iso()})
        n2, new = write_version(rec, "transcript", md, fp, settings)
        if new and n2 > 1:
            result.messages.append(f"Neue Transkript-Version v{n2} erstellt (vorherige bleibt als transcript.v{n2 - 1}.md erhalten).")

    def _apply_self_name(self, rec: Recording, speakers: dict[str, SpeakerInfo]) -> None:
        """Your own contributions under the configured/derived name (transcript.self_display_name)."""
        name = self.self_name(rec)
        me = speakers.get(SELF_SPEAKER_ID)
        if me is None:
            speakers[SELF_SPEAKER_ID] = SpeakerInfo(id=SELF_SPEAKER_ID, label="Ich", name=name, source=SOURCE_SELF)
        else:
            me.name = name
        for s in speakers.values():
            if s.source == SOURCE_SELF_ECHO:
                s.name = name

    # -- 0.4.3: "Gegenseite fehlt – aus der Mikrofonspur rekonstruieren" ---------------------------------
    def _step_reconstruct(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        out = self.reconstruct_remote(rec, progress)
        result.messages.append(out["text"])

    def reconstruct_remote(self, rec: Recording, progress: Callable[..., None] = lambda f, m="": None) -> dict[str, Any]:
        """Speaker separation on the MIC track of a recording whose remote track is missing.

        If the remote voices reached the microphone acoustically (speakerphone, loudspeaker), the mic
        track holds more than one voice: its existing transcription is then split by voice into a
        separate, clearly labelled file (``transcript.rekonstruiert.md``) - the regular transcript stays
        as it is. With only one voice the remote side is lost, and that is said plainly."""

        mic_asr = rec.load_asr("mic")
        if mic_asr is None:
            raise FileNotFoundError("Die Mikrofonspur ist noch nicht transkribiert – zuerst verarbeiten.")
        fa = self._audio(rec)
        t0 = awake_time()
        turns: list[SpeakerTurn] = []
        if self.c.speaker_worker is not None:
            from callrec.speakers.threads import effective_threads

            work = rec.data_dir / "reconstruct"
            work.mkdir(parents=True, exist_ok=True)
            raw = self.c.speaker_worker(fa.mic, effective_threads(self.cfg.diarization.num_threads), work,
                                        lambda f: progress(0.9 * f, "Stimmen auf der Mikrofonspur trennen"))
            turns = [SpeakerTurn(float(t["start"]), float(t["end"]), str(t["speaker"])) for t in raw.get("turns") or []]
        elif self.c.diarizer_factory is not None:
            samples, sr = self.c.audio_loader(fa.mic, 16000)
            if samples.size and float(np.max(np.abs(samples))) > 1e-4:
                turns = self.c.diarizer_factory().diarize(samples, sr, lambda f: progress(0.9 * f, "Stimmen trennen"))
            del samples
        else:
            raise RuntimeError("Die Sprechertrennung ist ausgeschaltet (Einstellungen › Sprecher) – ohne sie lässt "
                               "sich nicht prüfen, ob auf der Mikrofonspur weitere Stimmen sind.")
        per: dict[str, float] = {}
        for t in turns:
            per[t.speaker] = per.get(t.speaker, 0.0) + max(0.0, t.end - t.start)
        voices = sorted((spk for spk, secs in per.items() if secs >= RECONSTRUCT_MIN_VOICE_S), key=lambda k: -per[k])
        info: dict[str, Any] = {"voices": len(voices), "speech_s": {k: round(v, 1) for k, v in per.items()},
                                "at": _now_iso(), "duration_s": round(awake_time() - t0, 1)}
        path = rec.folder / RECONSTRUCTED_FILE
        if len(voices) < 2:
            info.update(status="lost", text=(
                "Auf der Mikrofonspur ist nur eine Stimme zu hören – die Gegenseite ist in dieser Aufnahme verloren "
                "und lässt sich nicht rekonstruieren."))
            rec.update_meta(["processing", "reconstruction"], info)
            return info
        labels = {spk: f"Stimme {i} (rekonstruiert)" for i, spk in enumerate(voices, start=1)}
        kept = [t for t in turns if t.speaker in labels]
        tc = self.cfg.transcript
        utterances = assign_remote(mic_asr, kept, max_gap=tc.split_pause_s, max_len=tc.max_paragraph_s)
        speakers = {spk: SpeakerInfo(id=spk, label=lab) for spk, lab in labels.items()}
        if any(u.speaker == UNKNOWN for u in utterances):
            speakers[UNKNOWN] = SpeakerInfo(id=UNKNOWN, label="Unbekannt")
        note = ("Rekonstruiert aus der Mikrofonspur: Die Gegenseite wurde nicht direkt aufgenommen; ihre Stimmen "
                f"kamen nur über den Raum ans Mikrofon. {len(voices)} Stimmen getrennt – eine davon ist die eigene. "
                "Qualität und Zuordnung sind deutlich unsicherer als bei einer normalen Aufnahme.")
        md = render_markdown(f"{rec.title()} (rekonstruiert)", rec.started_at(), rec.duration() or mic_asr.duration,
                             rec.participants(), utterances, speakers, ts_format=tc.timestamp_format,
                             join_gap=tc.merge_max_gap_s if tc.merge_same_speaker else None, missing_notes=[note])
        from callrec.recording import write_text_atomic

        write_text_atomic(path, md)
        info.update(status="reconstructed", file=RECONSTRUCTED_FILE, text=(
            f"Auf der Mikrofonspur sind {len(voices)} Stimmen – rekonstruiertes Transkript (klar gekennzeichnet) "
            f"gespeichert: {RECONSTRUCTED_FILE}."))
        rec.update_meta(["processing", "reconstruction"], info)
        return info

    def _step_summarize(self, rec: Recording, result: ProcessResult, progress: Callable[..., None]) -> None:
        if not self.cfg.summary.enabled or self.c.summarizer_factory is None:
            result.summary_skipped = "Zusammenfassung ist deaktiviert."
            rec.update_meta(["processing", "summary"], {"skipped": result.summary_skipped})
            return
        utterances = rec.load_utterances()
        if not utterances:
            result.summary_skipped = "Kein Transkript vorhanden."
            rec.update_meta(["processing", "summary"], {"skipped": result.summary_skipped})
            return
        speakers = rec.load_speakers()
        self._apply_self_name(rec, speakers)  # the same name as in the transcript, also after a settings change
        tc = self.cfg.transcript
        lines = render_lines(utterances, speakers, "hh:mm:ss", tc.merge_max_gap_s if tc.merge_same_speaker else None)
        if missing_notes(rec.load_meta()):  # never a one-sided summary that reads as the whole call
            lines = ["[Hinweis zur Aufnahme: Die Gegenseite fehlt ganz oder teilweise – vorhanden sind nur die "
                     "eigenen Beiträge. Keine Aussagen der Gegenseite erfinden.]", *lines]
        names = list(dict.fromkeys(s.display for s in speakers.values() if s.id != UNKNOWN and not s.minor))
        start = rec.started_at()
        date = f"{start:%d.%m.%Y %H:%M}" if start else ""
        provider_name = self.cfg.summary.provider
        if not cloud_summary_covered(rec.load_meta(), provider_name):
            result.summary_skipped = (
                "Die Einwilligung dieser Aufnahme erwähnt die Übertragung an Anthropic nicht - Zusammenfassung "
                "nicht erstellt. Nachholen mit Bestätigung: im Hauptfenster „Zusammenfassung neu erstellen“ oder "
                "'callrec summarize <Ordner> --confirm-anthropic'."
            )
            result.messages.append(result.summary_skipped)
            rec.update_meta(["processing", "summary"], {"skipped": result.summary_skipped, "at": _now_iso()})
            log.warning("Zusammenfassung übersprungen: Einwilligung deckt Anthropic nicht ab (%s)", rec.folder.name)
            return
        started = datetime.now(UTC)
        try:
            summarizer = self.c.summarizer_factory()
            if hasattr(summarizer, "progress"):
                summarizer.progress = lambda f, m="": progress(f, m)
            kwargs: dict[str, Any] = {}
            call_lang = self._transcript_language(rec)
            if call_lang and _accepts(summarizer.summarize, "transcript_language"):
                kwargs["transcript_language"] = call_lang
            body = summarizer.summarize(rec.title(), names, lines, date=date, **kwargs)
        except Exception as exc:  # noqa: BLE001 - a failed summary never fails the recording
            unexpected = not isinstance(exc, SummaryUnavailable)
            waited = int((datetime.now(UTC) - started).total_seconds())
            reason = str(exc) if not unexpected else f"unerwarteter Fehler ({exc.__class__.__name__}: {exc})"
            result.summary_skipped = reason
            result.summary_failed = True
            hint = summary_retry_hint(rec)
            result.messages.append(f"Zusammenfassung nicht erstellt (nach {waited} s): {reason} {hint}")
            rec.update_meta(["processing", "summary"], {"skipped": reason, "status": "failed", "waited_s": waited,
                                                        "at": _now_iso()})
            if unexpected:
                log.exception("Zusammenfassung fehlgeschlagen (%s)", rec.folder.name)
            else:
                log.warning("Zusammenfassung übersprungen nach %d s: %s", waited, exc)
            return
        created = datetime.now().strftime("%d.%m.%Y %H:%M")
        describe = getattr(summarizer, "describe", None)
        llm = describe() if callable(describe) else {"model": summarizer.model_name}
        tv = latest(rec, "transcript")
        settings = {"llm": llm, "transcript_version": tv["version"] if tv else None}
        fp = fingerprint({**settings, "input": fingerprint(lines)})
        adopt_legacy(rec, "summary")
        missing = missing_sections(body)
        if missing:
            msg = "Zusammenfassung ohne erwartete Abschnitte: " + ", ".join(missing)
            log.warning("%s (%s)", msg, rec.folder.name)
            result.messages.append(msg)
        served = str(llm.get("served_model") or summarizer.model_name)
        notice = " ".join(missing_notes(rec.load_meta()))
        if notice:
            result.remote_missing = notice
        # automatic names nobody confirmed: one line in the head of the document (not an instruction to the model)
        unreviewed = unreviewed_auto_names(speakers, {u.speaker for u in utterances})
        n, _new = write_version(rec, "summary", render_summary_md(
            rec.title(), body, served, created,
            local=bool(getattr(getattr(summarizer, "provider", None), "is_local", True)),
            provider=str(llm.get("provider", "")), notice=notice, unreviewed=unreviewed,
        ), fp, settings)
        rec.update_meta(["processing", "summary"], {**llm, "version": n, "missing_sections": missing, "finished_at": _now_iso(),
                                                    "speaker_names": speaker_names(speakers),
                                                    "unreviewed_auto": unreviewed})
        log.info("Zusammenfassung v%d erstellt (%s, Modell %s)", n, llm.get("provider", "?"), served)

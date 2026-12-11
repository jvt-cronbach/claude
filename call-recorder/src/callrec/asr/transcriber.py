"""Parent side of the Whisper worker: builds the command, streams progress, falls back to CPU."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from callrec.asr.gpu import AsrPlan, plan_asr
from callrec.config import TranscriptionConfig
from callrec.models import AsrResult
from callrec.speakers.threads import AsrThreads, pc_busy

log = logging.getLogger(__name__)

ProgressFn = Callable[..., None]  # progress(fraction) or progress(fraction, message); fraction < 0 = indeterminate
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
CONTROL_POLL_S = 2.0


class TranscriptionError(RuntimeError):
    pass


class EngineFailedError(TranscriptionError):
    """0.5: the chosen engine (Transcribe 2 Nano) gave no usable result - the caller transcribes with
    Whisper instead and says so. ``reason`` is plain German."""

    def __init__(self, reason: str, engine: str = "nano") -> None:
        super().__init__(reason)
        self.reason = reason
        self.engine = engine


@dataclass
class SessionResult:
    asr: dict[str, AsrResult]
    decision: dict[str, Any]  # language decision (callrec.asr.language)
    stats: dict[str, Any]  # timing, threads, per-track figures


class Transcriber(Protocol):
    def transcribe(
        self, audio: Path, out_json: Path, *, initial_prompt: str, hotwords: str, progress: ProgressFn
    ) -> AsrResult: ...


def console_python(executable: str | None = None) -> str:
    """The tray app runs under pythonw.exe; the worker uses python.exe (reliable stdout pipe).

    CREATE_NO_WINDOW keeps the console window hidden.
    """
    exe = Path(executable or sys.executable)
    if exe.name.lower() == "pythonw.exe":
        candidate = exe.with_name("python.exe")
        if candidate.exists():
            return str(candidate)
    return str(exe)


_GPU_ONLY_TYPES = {"float16", "int8_float16", "bfloat16", "int8_bfloat16"}


def compute_type_for(device: str, configured: str) -> str:
    """GPU-only precisions are replaced by 'auto' (= int8) for the CPU fallback."""
    if device == "cpu" and configured in _GPU_ONLY_TYPES:
        return "auto"
    return configured or "auto"


class TranscriptionCancelled(TranscriptionError):
    pass


_ACTIVE: set[subprocess.Popen[str]] = set()
_ACTIVE_LOCK = threading.Lock()
_CANCEL = threading.Event()


def reset_cancel() -> None:
    """A new processing run starts: an earlier cancellation no longer applies."""
    _CANCEL.clear()


def cancel_running_workers() -> int:
    """Stop running Whisper workers (tray "Verarbeitung abbrechen", app exit, Ctrl+C)."""
    _CANCEL.set()
    with _ACTIVE_LOCK:
        procs = list(_ACTIVE)
    for proc in procs:
        try:
            proc.kill()
        except OSError:
            pass
    return len(procs)


class WorkerOutput:
    """Parses the worker's stdout protocol (see :mod:`callrec.asr.worker`)."""

    def __init__(self, progress: Callable[..., None]) -> None:
        from callrec.asr.download import DownloadDisplay

        self.progress = progress
        self.timing: dict[str, float] = {}
        self.stage = ""  # last STAGE reported by the worker ("download" = failed while downloading)
        self.download = DownloadDisplay()
        self.engine_failed = ""  # 0.5: ENGINEFAILED <reason> of the session worker
        self.last_line_at = time.monotonic()  # 0.5: the Nano stall watchdog (any output = alive)

    def _report(self, frac: float, msg: str = "") -> None:
        try:
            self.progress(frac, msg) if msg else self.progress(frac)
        except TypeError:  # progress(fraction) only
            if frac >= 0:
                self.progress(frac)

    def feed(self, line: str) -> None:
        self.last_line_at = time.monotonic()
        parts = line.strip().split()
        if not parts:
            return
        kind = parts[0]
        try:
            if kind == "PROGRESS":
                self._report(float(parts[1]))
            elif kind == "STAGE" and len(parts) > 1:
                self.stage = parts[1]
                if parts[1] == "load":
                    self._report(-1.0, "Modell wird geladen")
                elif parts[1] == "download":
                    self._report(-1.0, "Modell wird heruntergeladen")
                elif parts[1] == "transcribe":
                    self._report(0.0, "")
                elif parts[1] == "detect":
                    self._report(-1.0, "Sprache wird erkannt")
                elif parts[1] == "prepare":
                    self._report(-1.0, "Audio wird vorbereitet")
            elif kind in ("DOWNLOAD", "DOWNLOADDISK", "DOWNLOADED"):
                text = self.download.feed(parts)
                if text:
                    self._report(-1.0, text)
            elif kind == "ENGINEFAILED":
                self.engine_failed = line.strip().split(" ", 1)[1] if len(parts) > 1 else "unbekannter Grund"
            elif kind == "TIMING" and len(parts) >= 4:
                self.timing = {"download_s": float(parts[1]), "load_s": float(parts[2]), "transcribe_s": float(parts[3])}
        except (ValueError, IndexError):
            pass


def run_child(cmd: list[str], log_path: Path, feed: Callable[[str], None],
              control: Callable[[Any], None] | None = None, role: str | None = None) -> int:
    """Start a worker process (below-normal priority, no console window), stream its stdout lines to
    ``feed`` and its stderr to ``log_path``; registered for ``cancel_running_workers``. ``role``
    overrides the role derived from the command line (e.g. a speaker worker of the benchmark, which
    runs outside the processing queue and must not count as a leftover speaker separation)."""
    from callrec import children

    role = role or children.role_for(cmd)
    env = children.child_env(role, dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"),
                             heartbeat=control is not None)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    # utf-8-sig: BOM only when the file is new, so Windows PowerShell 5.1 shows umlauts correctly
    with open(log_path, "a", encoding="utf-8-sig") as errlog:
        errlog.write("\n$ " + " ".join(cmd) + "\n")
        errlog.flush()
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, no shell
            cmd,
            stdin=subprocess.PIPE if control is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=errlog,
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            # below normal: a following call (Teams) and a new recording always come first
            creationflags=(CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY_CLASS) if sys.platform == "win32" else 0,
        )
        with _ACTIVE_LOCK:
            _ACTIVE.add(proc)
        children.ACTIVE.add(proc, role, cmd)
        watcher = None
        if control is not None:
            watcher = threading.Thread(target=control, args=(proc,), name="worker-control", daemon=True)
            watcher.start()
            children.start_heartbeat(proc)  # the worker ends by itself when these stop (WorkerGuard)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                feed(line)
            return proc.wait()
        except KeyboardInterrupt:
            proc.kill()
            proc.wait()
            raise
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(proc)
            children.ACTIVE.remove(proc)
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            if watcher is not None:
                watcher.join(timeout=5)


GENTLE_RESTART_S = 180.0  # full power this long: a worker started with the gentle plan is restarted (0.5 review)
GENTLE_RESTARTS_MAX = 3  # per transcription (back-to-back calls must not make it restart over and over)
NANO_STALL_S = 15 * 60.0  # Nano worker silent this long while allowed to compute = hung (0.5)


def nano_stall_watch(proc: Any, ctl: Any, output: WorkerOutput, stall_s: float | None = None,
                     poll_s: float = 5.0, clock: Callable[[], float] = time.monotonic,
                     sleep: Callable[[float], None] = time.sleep) -> bool:
    """Kill a Nano session worker that printed nothing for ``stall_s`` seconds of time in which it was allowed to
    compute (paused / duty-cycled off time does not count). The worker prints progress after every batch of rows
    (at most ~60 s of audio) and a stage before loading. Returns True if it killed the worker."""
    limit = NANO_STALL_S if stall_s is None else stall_s
    quiet = 0.0
    seen = output.last_line_at
    last = clock()
    while proc.poll() is None:
        sleep(poll_s)
        now = clock()
        dt, last = now - last, now
        if output.last_line_at != seen:
            seen, quiet = output.last_line_at, 0.0
        elif getattr(ctl, "sent", None) != "LANES 0":
            quiet += dt
        if quiet >= limit:
            output.engine_failed = f"keine Rückmeldung seit {limit / 60:.0f} min – Arbeitsprozess beendet"
            log.warning("Transcribe 2 Nano: %s", output.engine_failed)
            with contextlib.suppress(Exception):
                proc.kill()
            return True
    return False


class WhisperSubprocessTranscriber:
    _cuda_failed = False  # remembered for the lifetime of the app

    def __init__(
        self,
        cfg: TranscriptionConfig,
        download_root: Path,
        command_prefix: Sequence[str] | None = None,
        gpu_usable: Callable[[], bool | None] | None = None,
        on_cuda_failed: Callable[[str], None] | None = None,
    ) -> None:
        self.cfg = cfg
        self.download_root = download_root
        self.command_prefix = list(command_prefix) if command_prefix else [console_python(), "-m", "callrec.asr.worker"]
        self._gpu_usable = gpu_usable or (lambda: None)
        self._on_cuda_failed = on_cuda_failed or (lambda reason: None)
        self.last_stats: dict[str, Any] = {}
        self._plan: AsrPlan | None = None

    def plan(self) -> AsrPlan:
        if self._plan is None:
            usable = False if (self.cfg.device == "auto" and WhisperSubprocessTranscriber._cuda_failed) else self._gpu_usable()
            self._plan = plan_asr(self.cfg, usable)
        return self._plan

    @property
    def selection_note(self) -> str:
        return self.plan().note

    def devices_to_try(self) -> list[str]:
        if self.cfg.device == "auto" and WhisperSubprocessTranscriber._cuda_failed:
            return ["cpu"]
        return list(self.plan().devices)

    def _common_args(self, device: str) -> list[str]:
        c = self.cfg
        return [
            "--model", self.plan().model_for(device),
            "--device", device,
            "--compute-type", compute_type_for(device, c.compute_type),
            "--download-root", str(self.download_root),
            "--vad-threshold", str(c.vad_threshold),
            "--vad-min-silence-ms", str(c.vad_min_silence_ms),
            "--vad-speech-pad-ms", str(c.vad_speech_pad_ms),
        ]

    def build_command(self, audio: Path, out_json: Path, device: str, initial_prompt: str, hotwords: str = "",
                      language: str | None = None) -> list[str]:
        c = self.cfg
        cmd = self.command_prefix + [
            "--audio", str(audio),
            "--out", str(out_json),
            *self._common_args(device),
            "--language", language or c.language,
            "--beam-size", str(c.beam_size),
            "--vad" if c.vad_filter else "--no-vad",
            "--condition-on-previous-text" if c.condition_on_previous_text else "--no-condition-on-previous-text",
            "--hallucination-silence-threshold", str(c.hallucination_silence_threshold),
            "--compression-ratio-threshold", str(c.compression_ratio_threshold),
            "--log-prob-threshold", str(c.log_prob_threshold),
            "--no-speech-threshold", str(c.no_speech_threshold),
            "--temperature-fallback" if c.temperature_fallback else "--no-temperature-fallback",
            "--repetition-penalty", str(c.repetition_penalty),
            "--no-repeat-ngram-size", str(c.no_repeat_ngram_size),
            "--multilingual" if c.multilingual else "--no-multilingual",
        ]
        if initial_prompt:
            cmd += ["--initial-prompt", initial_prompt]
        if hotwords:
            cmd += ["--hotwords", hotwords]
        return cmd

    def _run(self, cmd: list[str], progress: ProgressFn, log_path: Path, output: WorkerOutput | None = None,
             control: Callable[[Any], None] | None = None) -> int:
        """Run the worker; ``control(proc)`` (if given) runs on its own thread while it works and may
        write commands to its stdin (``LANES n``)."""
        output = output or WorkerOutput(progress)
        return run_child(cmd, log_path, output.feed, control)

    def detect_languages(self, tracks: dict[str, Path], out_json: Path,
                         progress: ProgressFn = lambda f: None) -> dict[str, Any]:
        """Language probabilities of speech windows per track (worker ``--detect-language``)."""
        errors: list[str] = []
        log_path = out_json.with_suffix(".log")
        _CANCEL.clear()
        for device in self.devices_to_try():
            if out_json.exists():
                out_json.unlink()
            cmd = self.command_prefix + ["--detect-language", "--out", str(out_json), *self._common_args(device),
                                         "--detect-windows", str(self.cfg.language_detection_windows)]
            for track, path in tracks.items():
                cmd += ["--detect-audio", f"{track}={path}"]
            output = WorkerOutput(progress)
            rc = self._run(cmd, progress, log_path, output)
            if _CANCEL.is_set():
                raise TranscriptionCancelled("Transkription abgebrochen.")
            if rc == 0 and out_json.exists():
                return dict(json.loads(out_json.read_text(encoding="utf-8")))
            msg = f"Spracherkennung auf {device.upper()} fehlgeschlagen (Exit-Code {rc}), Details: {log_path}"
            log.warning(msg)
            errors.append(msg)
            if device == "cuda" and output.stage != "download":
                WhisperSubprocessTranscriber._cuda_failed = True
                self._on_cuda_failed(f"Spracherkennung auf CUDA fehlgeschlagen (Exit-Code {rc})")
        raise TranscriptionError("; ".join(errors))

    def transcribe(
        self, audio: Path, out_json: Path, *, initial_prompt: str = "", hotwords: str = "",
        progress: ProgressFn = lambda f: None, language: str | None = None,
    ) -> AsrResult:
        errors: list[str] = []
        log_path = out_json.with_suffix(".log")
        _CANCEL.clear()
        self.last_stats = {}
        for device in self.devices_to_try():
            if out_json.exists():
                out_json.unlink()
            cmd = self.build_command(audio, out_json, device, initial_prompt, hotwords, language)
            log.info("Starte Transkription (%s, Modell %s) von %s", device, self.plan().model_for(device), audio.name)
            output = WorkerOutput(progress)
            started = time.monotonic()
            rc = self._run(cmd, progress, log_path, output)
            if _CANCEL.is_set():
                raise TranscriptionCancelled("Transkription abgebrochen.")
            if rc == 0 and out_json.exists():
                data = json.loads(out_json.read_text(encoding="utf-8"))
                result = AsrResult.from_dict(data)
                self.last_stats = self._stats(output.timing or dict(data.get("timing") or {}), result.duration,
                                              time.monotonic() - started)
                return result
            msg = f"Transkription auf {device.upper()} fehlgeschlagen (Exit-Code {rc}), Details: {log_path}"
            log.warning(msg)
            errors.append(msg)
            if device == "cuda" and output.stage != "download":
                # a failed model download (offline, Hub unreachable) says nothing about the GPU
                WhisperSubprocessTranscriber._cuda_failed = True
                self._on_cuda_failed(f"Transkription auf CUDA fehlgeschlagen (Exit-Code {rc})")
        raise TranscriptionError("; ".join(errors))

    # -- session (0.4): one worker for the whole recording ------------------------------------------
    def thread_plan(self, device: str, reserve: int = 0, gentle: bool = False) -> AsrThreads:
        """``gentle``: started while a call runs in the gentle mode - one lane with few threads."""
        from callrec.asr.benchmark import load_tuned
        from callrec.speakers.threads import asr_threads, physical_cores
        from callrec.throttle import GENTLE_THREADS

        if device != "cpu":
            return AsrThreads(1, 0, physical_cores(), pc_busy(), "GPU")
        if gentle and self.cfg.cpu_threads <= 0:
            return AsrThreads(1, min(GENTLE_THREADS, physical_cores()), physical_cores(), True, "Sparmodus")
        return asr_threads(self.cfg.cpu_threads, self.cfg.parallel_lanes, reserve=reserve, tuned=load_tuned())

    def session_job(self, device: str, tracks: dict[str, Path], outs: dict[str, Path], language: dict[str, Any],
                    initial_prompt: str, hotwords: str, profile: str | None, plan: AsrThreads,
                    active_lanes: int, engine: str = "whisper") -> dict[str, Any]:
        from callrec.asr.profiles import decoding_for

        c = self.cfg
        job = self._whisper_job(device, tracks, outs, language, initial_prompt, hotwords, profile, plan, active_lanes)
        if engine != "whisper":
            from callrec.asr import nano

            job.update(engine=engine, engine_spec=nano.engine_spec(), lanes=1, threads=plan.total, active_lanes=min(1, active_lanes),
                       options={**job["options"], "initial_prompt": "", "hotwords": ""})
            job["decoding"] = {**decoding_for(c, profile).to_dict(), "batched": False, "engine": engine}
        return job

    def _whisper_job(self, device: str, tracks: dict[str, Path], outs: dict[str, Path], language: dict[str, Any],
                     initial_prompt: str, hotwords: str, profile: str | None, plan: AsrThreads,
                     active_lanes: int) -> dict[str, Any]:
        from callrec.asr.profiles import decoding_for

        c = self.cfg
        return {
            "model": self.plan().model_for(device), "device": device,
            "compute_type": compute_type_for(device, c.compute_type), "download_root": str(self.download_root),
            "lanes": plan.lanes, "threads": plan.threads, "active_lanes": active_lanes,
            "tracks": {t: {"audio": str(p), "out": str(outs[t])} for t, p in tracks.items()},
            "language": language, "decoding": decoding_for(c, profile).to_dict(), "vad_filter": c.vad_filter,
            "options": {
                "condition_on_previous_text": c.condition_on_previous_text, "initial_prompt": initial_prompt,
                "hotwords": hotwords, "hallucination_silence_threshold": c.hallucination_silence_threshold,
                "compression_ratio_threshold": c.compression_ratio_threshold, "log_prob_threshold": c.log_prob_threshold,
                "no_speech_threshold": c.no_speech_threshold, "repetition_penalty": c.repetition_penalty,
                "no_repeat_ngram_size": c.no_repeat_ngram_size, "multilingual": c.multilingual,
            },
        }

    def transcribe_session(
        self, tracks: dict[str, Path], outs: dict[str, Path], *, language: dict[str, Any], work_dir: Path,
        initial_prompt: str = "", hotwords: str = "", progress: ProgressFn = lambda f: None,
        profile: str | None = None, reserve_threads: int = 0, during_call: str = "auto",
        busy: Callable[[], bool] | None = None, unload_after_s: float = 0.0,
        throttle_fn: Callable[[str], Any] | None = None, engine: str = "whisper",
    ) -> SessionResult:
        """Language detection and both tracks in ONE worker process (model loaded once).

        ``language``: {"mode": "forced", "decision": ...} or {"mode": "auto", "candidates", ...}.
        While a call/recording runs the worker follows :mod:`callrec.throttle` (``during_call``): no lane
        (pause), one lane at idle priority in efficiency mode (gentle) or one lane (reduce). A worker
        paused for ``unload_after_s`` is ended and started again after the call from its checkpoint
        (finished pieces are not transcribed again). ``busy`` (tests): replaces the call/recording
        signal; ``throttle_fn(mode)`` replaces :func:`callrec.throttle.current`.

        ``engine`` (0.5): "whisper" or "nano" (experiment, CPU only). A Nano worker that fails or gives an
        implausible result raises :class:`EngineFailedError` - the caller transcribes with Whisper."""
        from callrec import throttle as th

        if throttle_fn is None:
            if busy is not None:
                def throttle_fn(mode: str, busy: Callable[[], bool] = busy) -> Any:
                    resolved, rule = th.resolve(mode)
                    return th.Throttle(resolved if busy() else th.FULL, "Gespräch läuft" if busy() else "", mode,
                                       resolved, rule)
            else:
                throttle_fn = th.current
        errors: list[str] = []
        work_dir.mkdir(parents=True, exist_ok=True)
        log_path = work_dir / "transcription.log"
        job_path, res_path = work_dir / "session_job.json", work_dir / "session_result.json"
        checkpoint = work_dir / "asr_checkpoint"
        _CANCEL.clear()
        self.last_stats = {}
        other = engine != "whisper"
        if other and (language or {}).get("mode") == "auto":
            # the app's decision (Whisper's detection, German prior) in a process of its own - Whisper and
            # PyTorch never compute in one process (each brings Intel OpenMP); the engine gets it forced
            language = {"mode": "forced", "decision": self._decide_for_engine(tracks, language, work_dir, progress)}
        for device in (["cpu"] if other else self.devices_to_try()):
            unloads = restarts = 0
            while True:
                for p in (res_path, *outs.values()):
                    if p.exists():
                        p.unlink()
                t_now = throttle_fn(during_call)
                plan = self.thread_plan(device, reserve_threads, gentle=t_now.action == th.GENTLE)
                lanes = 1 if other else plan.lanes
                # a worker started in the gentle mode has 1 lane x GENTLE_THREADS for good: after some minutes at
                # full power it continues from its checkpoint with all threads (0.5 review, see WorkerThrottle)
                restart_s = GENTLE_RESTART_S if plan.source == "Sparmodus" and restarts < GENTLE_RESTARTS_MAX else 0.0
                ctl = th.WorkerThrottle(lambda: during_call, lanes=lanes, busy_lanes=plan.busy_lanes,
                                        unload_after_s=unload_after_s, current_fn=throttle_fn,
                                        lane_threads=plan.total if other else plan.threads, whole_engine=other,
                                        restart_when_full_s=restart_s)
                first = int(ctl.initial().split()[1])
                job = self.session_job(device, tracks, outs, language, initial_prompt, hotwords, profile, plan, first,
                                       engine)
                job["checkpoint"] = str(checkpoint)
                job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
                cmd = self.command_prefix + ["--session", str(job_path), "--out", str(res_path)]
                log.info("Starte Transkription (%s, Modell %s, %s, Profil %s)%s", device, job["model"], plan.describe(),
                         job["decoding"]["profile"], " - Fortsetzung" if unloads or restarts else "")
                output = WorkerOutput(progress)
                ctl.sent = f"LANES {first}"

                def report(t: Any, output: WorkerOutput = output) -> None:
                    if t.paused:
                        output._report(-1.0, f"{th.PAUSED_TEXT} ({t.reason})")

                ctl.report = report
                if t_now.paused:
                    report(t_now)
                started = time.monotonic()
                def control(proc: Any, ctl: Any = ctl, output: WorkerOutput = output) -> None:
                    if other:  # 0.5: a hung Nano worker (deadlock, endless generate) ends in a fallback to Whisper
                        threading.Thread(target=nano_stall_watch, args=(proc, ctl, output), name="nano-watch",
                                         daemon=True).start()
                    ctl.run(proc, CONTROL_POLL_S)

                rc = self._run(cmd, progress, log_path, output, control=control)
                if _CANCEL.is_set():
                    raise TranscriptionCancelled("Transkription abgebrochen.")
                if ctl.restarted:  # started with the gentle plan, now full power: again with all threads
                    restarts += 1
                    continue
                if ctl.unloaded:  # ended during a long pause: continue after the call from the checkpoint
                    unloads += 1
                    def freed(t: Any, output: WorkerOutput = output) -> None:
                        output._report(-1.0, f"{th.PAUSED_TEXT} ({t.reason}) – Arbeitsspeicher freigegeben")

                    th.wait_until_allowed(during_call, _CANCEL.is_set, freed, poll_s=max(CONTROL_POLL_S, 0.05) * 2.5,
                                          current_fn=throttle_fn)
                    if _CANCEL.is_set():
                        raise TranscriptionCancelled("Transkription abgebrochen.")
                    continue
                break
            if rc == 0 and res_path.exists() and all(p.exists() for p in outs.values()):
                res = json.loads(res_path.read_text(encoding="utf-8"))
                asr = {t: AsrResult.from_dict(json.loads(p.read_text(encoding="utf-8"))) for t, p in outs.items()}
                wall = time.monotonic() - started
                stats = {"timing": {**dict(res.get("timing") or {}), "wall_s": round(wall, 2)},
                         "threads": plan.to_dict(), "tracks": dict(res.get("tracks") or {}),
                         "decoding": dict(res.get("decoding") or {}), "pieces": res.get("pieces"),
                         "engine": dict(res.get("engine") or {"engine": "whisper"})}
                if restarts:
                    stats["restarted_after_gentle"] = restarts
                if unloads:
                    stats["unloaded_during_call"] = unloads
                    stats["resumed_pieces"] = res.get("resumed_pieces")
                self.last_stats = stats
                return SessionResult(asr, dict(res.get("language_detection") or {}), stats)
            if other:  # never "try the CPU next" for the experiment: Whisper takes over
                from callrec.asr.engines import label

                why = output.engine_failed or f"Arbeitsprozess endete mit Exit-Code {rc} (Details: {log_path})"
                log.warning("%s fehlgeschlagen: %s", label(engine), why)
                raise EngineFailedError(why, engine)
            msg = f"Transkription auf {device.upper()} fehlgeschlagen (Exit-Code {rc}), Details: {log_path}"
            log.warning(msg)
            errors.append(msg)
            if device == "cuda" and output.stage != "download":
                WhisperSubprocessTranscriber._cuda_failed = True
                self._on_cuda_failed(f"Transkription auf CUDA fehlgeschlagen (Exit-Code {rc})")
        raise TranscriptionError("; ".join(errors))

    def _decide_for_engine(self, tracks: dict[str, Path], spec: dict[str, Any], work_dir: Path,
                           progress: ProgressFn) -> dict[str, Any]:
        """Language decision for another engine (0.5): Whisper's ``--detect-language`` worker, the app's rule."""
        from callrec.asr import language as lang

        names = list(tracks)
        candidates = list(spec.get("candidates") or ["de"])
        prior = candidates[0]
        try:
            raw = self.detect_languages(tracks, work_dir / "language_detect.json",
                                        progress=lambda f, m="": progress(-1.0, m or "Sprache wird erkannt"))
            if not raw.get("multilingual_model", True):
                return lang.forced("en", names, "das gewählte Modell kann nur Englisch")
            windows = {t: list(((raw.get("tracks") or {}).get(t) or {}).get("windows") or []) for t in names}
            decision = lang.decide(windows, candidates, float(spec.get("threshold", 0.75)),
                                   float(spec.get("min_speech_s", 20.0)))
            decision["detect_s"] = raw.get("detect_s")
            return decision
        except TranscriptionCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - the detection is an optimisation: the prior language
            log.warning("Spracherkennung fehlgeschlagen (%s: %s) - verwende %s", exc.__class__.__name__, exc, prior)
            return {**lang.forced(prior, names, "Vorgabe – Spracherkennung fehlgeschlagen"), "mode": "prior"}

    @staticmethod
    def _stats(timing: dict[str, float], audio_s: float, wall_s: float) -> dict[str, Any]:
        transcribe_s = float(timing.get("transcribe_s") or 0.0) or max(
            0.0, wall_s - float(timing.get("load_s") or 0.0) - float(timing.get("download_s") or 0.0))
        stats: dict[str, Any] = {
            "audio_s": round(audio_s, 2),
            "transcribe_s": round(transcribe_s, 2),
            "load_s": round(float(timing.get("load_s") or 0.0), 2),
            "download_s": round(float(timing.get("download_s") or 0.0), 2),
            "wall_s": round(wall_s, 2),
            # real-time factor: processing time / audio time (< 1 = faster than real time)
            "rtf": round(transcribe_s / audio_s, 3) if audio_s > 0 else None,
            "rtf_total": round(wall_s / audio_s, 3) if audio_s > 0 else None,
        }
        return stats

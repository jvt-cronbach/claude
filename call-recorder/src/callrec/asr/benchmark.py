"""``callrec benchmark``: measure on THIS PC which thread layout and profile transcribe fastest.

A short clip (default 90 s, the part of an existing recording with the most speech) runs through
the candidate configurations in one worker process:

* thread layouts: CTranslate2's own default (1 lane x 4 threads = up to 0.3), 1 lane x all
  physical cores, 2 lanes x half the cores (3 lanes from 9 cores), and - from 6 cores - the
  layout that is left while the speaker separation runs alongside (cores - 2);
* profile "Ausgewogen" on every layout, then "Schnell", "Genau" and "Ausgewogen" in batches on
  the fastest layout. Agreement with "Genau" (same words in the same order) shows what the
  faster profiles cost on this audio.

The speaker separation is measured on the same clip (2 threads and the automatic count). The
result is stored in ``benchmark.json``; with automatic settings the app then uses the fastest
layout and decides from these numbers whether the speaker separation runs in parallel. Nothing
of the clip's content is stored - only timings and agreement figures.
"""

from __future__ import annotations

import difflib
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from callrec import paths

log = logging.getLogger(__name__)

DEFAULT_SECONDS = 90.0
CT2_DEFAULT_THREADS = 4  # CTranslate2 4.9.0 with intra_threads=0 and no OMP_NUM_THREADS: min(4, cores)
DIAR_PARALLEL_THREADS = 2
# rough shape of a call for the parallel/sequential decision: Whisper works on the speech of both
# tracks (~0.9 x call length together), the speaker separation on the whole remote track (it is
# measured on dense speech here, a real remote track has pauses: ~0.7)
SPEECH_SHARE = 0.9
DIAR_SHARE = 0.7


def result_file() -> Path:
    return paths.data_dir() / "benchmark.json"


def load_result(path: Path | None = None) -> dict[str, Any] | None:
    try:
        data = json.loads((path or result_file()).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def load_tuned(path: Path | None = None) -> dict[str, Any] | None:
    """{"cores", "lanes", "threads"} of the fastest layout measured on this PC (None = not measured)."""
    data = load_result(path)
    tuned = (data or {}).get("tuned")
    return dict(tuned) if isinstance(tuned, dict) else None


def parallel_decision(path: Path | None = None) -> bool | None:
    data = load_result(path)
    v = (data or {}).get("parallel_diarization")
    return v if isinstance(v, bool) else None


# -- candidates and choice (pure) -----------------------------------------------------------------
def thread_configs(cores: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []

    def add(lanes: int, threads: int, label: str, budget: int) -> None:
        if threads >= 1 and not any(c["lanes"] == lanes and c["threads"] == threads for c in out):
            out.append({"lanes": lanes, "threads": threads, "label": label, "budget": budget})

    add(1, min(CT2_DEFAULT_THREADS, cores), "bisher (Standard von CTranslate2)", cores)
    add(1, cores, "1 Spur mit allen Kernen", cores)
    if cores >= 4:
        add(2, cores // 2, "2 parallele Spuren", cores)
    if cores >= 9:
        add(3, cores // 3, "3 parallele Spuren", cores)
    if cores >= 6:
        rest = cores - DIAR_PARALLEL_THREADS
        add(2, rest // 2, "2 Spuren neben der Sprechertrennung", rest)
    return out


def word_agreement(a: list[str], b: list[str]) -> float:
    if not a and not b:
        return 1.0
    return round(difflib.SequenceMatcher(None, a, b, autojunk=False).ratio(), 4)


def choose(result: dict[str, Any], cores: int) -> dict[str, Any]:
    """Fastest full-PC layout, the reduced layout for parallel stages, and the parallel decision."""
    runs = [r for r in result.get("runs") or [] if r.get("profile") == "ausgewogen" and not r.get("batched")]
    full = [r for r in runs if int(r.get("budget", cores)) == cores]
    best = min(full, key=lambda r: r["rtf"]) if full else None
    reduced = [r for r in runs if int(r.get("budget", cores)) < cores]
    out: dict[str, Any] = {}
    if best is not None:
        out["tuned"] = {"cores": cores, "lanes": int(best["lanes"]), "threads": int(best["threads"]),
                        "rtf": best["rtf"]}
        base = next((r for r in full if r.get("label", "").startswith("bisher")), None)
        if base is not None and best["rtf"] > 0:
            out["speedup_vs_before"] = round(base["rtf"] / best["rtf"], 2)
    diar = result.get("diarization") or {}
    if best is not None and reduced and diar.get("rtf_parallel") and diar.get("rtf_full"):
        w_full = best["rtf"] * SPEECH_SHARE
        w_red = min(r["rtf"] for r in reduced) * SPEECH_SHARE
        seq = w_full + diar["rtf_full"] * DIAR_SHARE
        par = max(w_red, diar["rtf_parallel"] * DIAR_SHARE)
        out["parallel_diarization"] = par < 0.95 * seq
        out["estimate_rtf"] = {"sequential": round(seq, 3), "parallel": round(par, 3)}
    elif best is not None and diar.get("rtf_full"):
        out["parallel_diarization"] = False
        out["estimate_rtf"] = {"sequential": round(best["rtf"] * SPEECH_SHARE + diar["rtf_full"] * DIAR_SHARE, 3)}
    return out


def fmt_rtf(rtf: float | None) -> str:
    return "–" if rtf is None else f"{rtf:.2f}".replace(".", ",")


def report_lines(result: dict[str, Any]) -> list[str]:
    """German summary (CLI output and settings page)."""
    from callrec.asr.profiles import label

    lines: list[str] = []
    clip = result.get("clip") or {}
    lines.append(f"Messung vom {result.get('at', '')[:16].replace('T', ' ')}: {clip.get('seconds', 0):.0f} s Ausschnitt "
                 f"({clip.get('speech_s', 0):.0f} s Sprache), Modell {result.get('model', '')}, "
                 f"{result.get('cores', '?')} physische Kerne")
    if result.get("power_warning"):
        lines.append(f"Achtung: {result['power_warning']}")
    lines.append("Echtzeitfaktor = Rechenzeit / Länge des Ausschnitts (kleiner ist schneller):")
    for r in result.get("runs") or []:
        prof = label(str(r.get("profile", ""))) + (" (in Stapeln)" if r.get("batched") and r.get("profile") != "schnell" else "")
        agree = r.get("agreement")
        extra = (f", Übereinstimmung mit „Genau“ {agree * 100:.1f} %".replace(".", ",")
                 if isinstance(agree, float) and r.get("profile") != "genau" else "")
        lines.append(f"  {prof}, {r.get('label', '')} ({r['lanes']}×{r['threads']} Threads): {fmt_rtf(r.get('rtf'))}{extra}")
    d = result.get("diarization") or {}
    if d:
        lines.append(f"  Sprechertrennung: {fmt_rtf(d.get('rtf_full'))} mit {d.get('threads_full')} Threads, "
                     f"{fmt_rtf(d.get('rtf_parallel'))} mit {d.get('threads_parallel')} Threads")
    tuned = result.get("tuned") or {}
    if tuned:
        lines.append(f"Gewählt: {tuned['lanes']} Spur(en) × {tuned['threads']} Threads"
                     + (f" – {result['speedup_vs_before']:.1f}× so schnell wie bisher".replace(".", ",")
                        if result.get("speedup_vs_before") else ""))
    if result.get("not_applied"):
        lines.append(f"Ergebnis nicht übernommen ({result['not_applied'].get('why', '')}) – die automatische "
                     "Einstellung bleibt; bitte mit Netzteil und ohne laufende Aufnahme erneut messen.")
    if "parallel_diarization" in result:
        lines.append("Sprechertrennung: " + ("gleichzeitig mit der Transkription (schneller gemessen)"
                                             if result["parallel_diarization"] else "nach der Transkription"))
    est = (result.get("estimate_rtf") or {})
    if est:
        best = min(v for v in est.values())
        lines.append(f"Geschätzt für ein Gespräch von 60 min: etwa {best * 60:.0f} min für Transkription und "
                     "Sprechertrennung (ohne Zusammenfassung).")
    return lines


# -- worker side -----------------------------------------------------------------------------------
def densest_window(chunks: list[dict[str, int]], seconds: float, sr: int = 16000) -> tuple[int, float]:
    """(start sample, speech seconds) of the ``seconds`` window with the most VAD speech."""
    win = int(seconds * sr)
    best = (0, 0.0)
    for c in chunks:
        start = int(c["start"])
        end = start + win
        speech = sum(max(0, min(int(d["end"]), end) - max(int(d["start"]), start)) for d in chunks) / sr
        if speech > best[1]:
            best = (start, speech)
    return best


def clip_chunks(chunks: list[dict[str, int]], start: int, end: int) -> list[dict[str, int]]:
    return [{"start": max(int(c["start"]), start), "end": min(int(c["end"]), end)}
            for c in chunks if int(c["end"]) > start and int(c["start"]) < end]


def worker_main(job_path: str, out_path: str, model_factory: Any = None) -> int:
    """``python -m callrec.asr.worker --benchmark JOB --out RESULT``."""
    from callrec.asr import worker as w
    from callrec.asr.session import LaneGate, decoding_kwargs, plan_pieces, run_lanes, transcribe_piece

    w.lower_priority()
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    if model_factory is None:
        from faster_whisper import WhisperModel

        model_factory = WhisperModel
    w.disable_onnxruntime_telemetry()
    seconds = float(job.get("seconds", DEFAULT_SECONDS))
    profiles: dict[str, dict[str, Any]] = job["profiles"]
    w.emit_safe("STAGE prepare")
    samples: dict[str, Any] = {t: w._decode_track(p) for t, p in job["tracks"].items()}
    base_vad = profiles["ausgewogen"]["vad"]
    best_clip: tuple[str, int, float] = ("", 0, -1.0)
    for t, x in samples.items():
        start, speech = densest_window(w._vad_chunks(x, base_vad), seconds)
        if speech > best_clip[2]:
            best_clip = (t, start, speech)
    track, start, speech = best_clip
    end = min(len(samples[track]), start + int(seconds * 16000))
    x = samples[track]
    vad_cache: dict[str, list[dict[str, int]]] = {}

    def chunks_for(dec: dict[str, Any]) -> list[dict[str, int]]:
        key = json.dumps(dec["vad"], sort_keys=True)
        if key not in vad_cache:
            vad_cache[key] = clip_chunks(w._vad_chunks(x[start:end], dec["vad"]), 0, end - start)
            vad_cache[key] = [{"start": c["start"] + start, "end": c["end"] + start} for c in vad_cache[key]]
        return vad_cache[key]

    runs: list[dict[str, Any]] = []
    texts: dict[int, list[str]] = {}
    language = str(job.get("language") or "de")
    total_runs = len(job["configs"]) + 3
    loaded: dict[str, Any] = {}

    def model_for(cfg: dict[str, Any]) -> Any:
        key = f"{cfg['lanes']}x{cfg['threads']}"
        if key not in loaded:
            loaded.clear()
            kwargs: dict[str, Any] = {"num_workers": int(cfg["lanes"])}
            if job.get("device", "cpu") == "cpu":
                kwargs["cpu_threads"] = int(cfg["threads"])
            loaded[key] = w.load_model(model_factory, str(job["model"]), str(job.get("device", "cpu")),
                                       w.resolve_compute_type(str(job.get("device", "cpu")), str(job.get("compute_type") or "auto")),
                                       job.get("download_root") or None, **kwargs)
        return loaded[key]

    def one_run(cfg: dict[str, Any], profile: str, batched: bool) -> None:
        dec = dict(profiles[profile])
        dec["batched"] = batched or bool(dec.get("batched"))
        lanes = int(cfg["lanes"])
        model = model_for(cfg)
        if dec["batched"]:
            from faster_whisper import BatchedInferencePipeline

            engines = [BatchedInferencePipeline(model) for _ in range(lanes)]
        else:
            engines = [model] * lanes
        pieces = plan_pieces({track: chunks_for(dec)}, lanes, min_s=5.0, max_s=max(5.0, seconds / (2 * lanes)))
        kwargs = decoding_kwargs(dec, dict(job.get("options") or {}), dec["batched"])
        results: dict[int, list[dict[str, Any]]] = {}
        w.emit_safe(f"BENCHSTART {json.dumps({'label': cfg['label'], 'profile': profile, 'batched': dec['batched']})}")
        t0 = time.monotonic()

        def work(lane: int, piece: Any) -> float:
            results[piece.index] = transcribe_piece(engines[lane], x, piece, language, kwargs, dec["batched"])
            return 0.0

        run_lanes(pieces, lanes, LaneGate(lanes), work)
        wall = time.monotonic() - t0
        words = [wd["text"].strip().lower() for i in sorted(results) for s in results[i] for wd in s["words"]]
        run = {"label": cfg["label"], "lanes": lanes, "threads": int(cfg["threads"]), "budget": int(cfg["budget"]),
               "profile": profile, "batched": dec["batched"], "wall_s": round(wall, 2),
               "rtf": round(wall / max(1e-6, (end - start) / 16000), 3), "words": len(words)}
        texts[len(runs)] = words
        runs.append(run)
        w.emit_safe(f"BENCH {json.dumps(run)}")
        w.emit_safe(f"PROGRESS {len(runs) / total_runs:.4f}")

    w.emit_safe("STAGE transcribe")
    for cfg in job["configs"]:
        one_run(cfg, "ausgewogen", False)
    full = [r for r in runs if r["budget"] == max(c["budget"] for c in job["configs"])]
    best = min(full, key=lambda r: r["rtf"])
    best_cfg = next(c for c in job["configs"] if c["lanes"] == best["lanes"] and c["threads"] == best["threads"])
    one_run(best_cfg, "schnell", True)
    one_run(best_cfg, "ausgewogen", True)
    one_run(best_cfg, "genau", False)
    ref = texts[len(runs) - 1]
    for i, r in enumerate(runs):
        r["agreement"] = word_agreement(texts[i], ref)
    result = {"clip": {"track": track, "start_s": round(start / 16000, 1), "seconds": round((end - start) / 16000, 1),
                       "speech_s": round(speech, 1)}, "language": language, "runs": runs}
    Path(out_path).write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    return 0


# -- parent side -----------------------------------------------------------------------------------
def pick_recording(root: Path) -> Path | None:
    """The newest recording with both finished tracks."""
    from callrec.audio.finalize import find_audio

    if not root.exists():
        return None
    for folder in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True):
        if find_audio(folder) is not None:
            return folder
    return None


def run_benchmark(cfg: Any, folder: Path | None = None, seconds: float = DEFAULT_SECONDS,
                  progress: Callable[[float, str], None] = lambda f, m: None,
                  diarize: Callable[[Path, int], float] | None = None, transcriber: Any = None,
                  save: bool = True) -> dict[str, Any]:
    """Run the measurement (several minutes) and store it; returns the result with the choice.

    ``diarize(clip_wav, threads) -> seconds`` measures the speaker separation (None = skipped)."""
    import soundfile as sf

    from callrec.asr.profiles import PROFILES
    from callrec.asr.transcriber import TranscriptionError, WhisperSubprocessTranscriber, WorkerOutput
    from callrec.audio.finalize import find_audio
    from callrec.power import power_state
    from callrec.speakers.threads import effective_threads, physical_cores

    folder = folder or pick_recording(cfg.recordings_path())
    fa = find_audio(folder) if folder is not None else None
    if fa is None:
        raise FileNotFoundError("Keine Aufnahme mit fertigem Audio gefunden – für die Messung wird eine bestehende "
                                "Aufnahme gebraucht (zuerst ein kurzes Gespräch aufnehmen).")
    tr = transcriber or WhisperSubprocessTranscriber(cfg.transcription, paths.models_dir() / "whisper")
    cores = physical_cores()
    device = "cpu"
    work = paths.data_dir() / "benchmark"
    work.mkdir(parents=True, exist_ok=True)
    lang = cfg.transcription.language if cfg.transcription.language != "auto" else cfg.transcription.language_candidates[0]
    t = cfg.transcription
    job = {"model": tr.plan().model_for(device), "device": device, "compute_type": "auto",
           "download_root": str(tr.download_root), "seconds": seconds, "language": lang,
           "tracks": {"mic": str(fa.mic), "remote": str(fa.remote)}, "configs": thread_configs(cores),
           "profiles": {k: v.to_dict() for k, v in PROFILES.items()},
           "options": {"compression_ratio_threshold": t.compression_ratio_threshold,
                       "log_prob_threshold": t.log_prob_threshold, "no_speech_threshold": t.no_speech_threshold,
                       "repetition_penalty": t.repetition_penalty, "no_repeat_ngram_size": t.no_repeat_ngram_size}}
    job_path, out_path = work / "job.json", work / "result.json"
    job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
    if out_path.exists():
        out_path.unlink()
    lines: list[str] = []

    def on_progress(f: float, msg: str = "") -> None:
        progress(f, msg)

    class _Out(WorkerOutput):
        def feed(self, line: str) -> None:
            if line.startswith("BENCHSTART "):
                try:
                    d = json.loads(line.split(" ", 1)[1])
                    on_progress(-1.0, f"misst {d['profile']} – {d['label']}")
                except (ValueError, KeyError):
                    pass
                return
            if line.startswith("BENCH "):
                lines.append(line)
                return
            super().feed(line)

    aborted: list[str] = []

    def control(proc: Any) -> None:
        """A recording, a call or a processing job that starts meanwhile stops the measurement: it needs
        the CPU (the recording must not lose audio) and the numbers would be wrong anyway."""
        while proc.poll() is None:
            time.sleep(BUSY_POLL_S)
            why = interference(proc)
            if why:
                aborted.append(why)
                try:
                    proc.kill()
                except OSError:
                    pass
                return

    started = time.monotonic()
    try:
        rc = tr._run(tr.command_prefix + ["--benchmark", str(job_path), "--out", str(out_path)], on_progress,
                     work / "benchmark.log", _Out(on_progress), control=control)
    finally:
        job_path.unlink(missing_ok=True)  # names the recording's files
    if aborted:
        out_path.unlink(missing_ok=True)
        raise RuntimeError(f"Messung abgebrochen: {aborted[0]} – nichts gespeichert, bitte später erneut messen.")
    if rc != 0 or not out_path.exists():
        raise TranscriptionError(f"Messung fehlgeschlagen (Exit-Code {rc}), Details: {work / 'benchmark.log'}")
    result = json.loads(out_path.read_text(encoding="utf-8"))
    out_path.unlink()
    result.update(at=datetime.now(UTC).astimezone().isoformat(timespec="seconds"), cores=cores,
                  model=job["model"], device=device, recording=folder.name if folder else "",
                  wall_s=round(time.monotonic() - started, 1))
    pw = power_state()
    result["power"] = pw.to_dict()
    if pw.warning():
        result["power_warning"] = pw.warning()
    if diarize is not None:
        clip = result["clip"]
        src = fa.mic if clip["track"] == "mic" else fa.remote
        info = sf.info(str(src))
        data, rate = sf.read(str(src), start=int(clip["start_s"] * info.samplerate),
                             stop=int((clip["start_s"] + clip["seconds"]) * info.samplerate), dtype="float32")
        wav = work / "clip.wav"
        sf.write(str(wav), data, rate, subtype="PCM_16")
        try:
            on_progress(-1.0, "misst die Sprechertrennung")
            full = effective_threads(cfg.diarization.num_threads, recording=False)
            s_full = diarize(wav, full)
            s_par = diarize(wav, DIAR_PARALLEL_THREADS) if full != DIAR_PARALLEL_THREADS else s_full
            result["diarization"] = {"threads_full": full, "rtf_full": round(s_full / clip["seconds"], 3),
                                     "threads_parallel": DIAR_PARALLEL_THREADS,
                                     "rtf_parallel": round(s_par / clip["seconds"], 3)}
        except Exception as exc:  # noqa: BLE001 - the transcription figures are still valid
            log.warning("Messung der Sprechertrennung fehlgeschlagen: %s", exc)
        finally:
            wav.unlink(missing_ok=True)
            # the speaker separation's result holds voice embeddings of the clip: nothing may stay
            import shutil

            shutil.rmtree(work / "diarize", ignore_errors=True)
    choice = choose(result, cores)
    if pw.slow or interference(None):
        # measured on battery / in energy-saver mode or while the PC got busy: shown, but not used
        # for the automatic layout (it would hold until the next measurement)
        result["not_applied"] = {**choice, "why": pw.warning() or interference(None)}
    else:
        result.update(choice)
    if save:
        prev = load_result() or {}
        if isinstance(prev.get("engines"), dict):  # 0.5: the last engine comparison stays
            result["engines"] = prev["engines"]
        tmp = result_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(result_file())
    return result


# -- app entry points (settings pages, CLI) ---------------------------------------------------------
BUSY_POLL_S = 2.0


def interference(own: Any) -> str:
    """What started during the measurement ("" = nothing): recording, call or another worker."""
    from callrec.asr.transcriber import _ACTIVE, _ACTIVE_LOCK
    from callrec.speakers.threads import busy_reason as call_reason

    reason = call_reason()
    if reason:
        return reason
    with _ACTIVE_LOCK:
        others = [p for p in _ACTIVE if p is not own]
    return "eine Verarbeitung hat begonnen" if own is not None and others else ""


def busy_reason() -> str:
    """Why measuring now would give wrong numbers ("" = fine)."""
    from callrec.asr.transcriber import _ACTIVE, _ACTIVE_LOCK
    from callrec.speakers.threads import busy_reason as call_reason

    reason = call_reason()
    if reason:
        return f"{reason} – bitte danach messen."
    with _ACTIVE_LOCK:
        running = bool(_ACTIVE)
    return "Gerade läuft eine Verarbeitung – bitte danach messen." if running else ""


def measure_now(cfg: Any, progress: Callable[[float, str], None] = lambda f, m: None) -> dict[str, Any]:
    reason = busy_reason()
    if reason:
        raise RuntimeError(reason)
    from callrec.factory import diarize_timer

    return run_benchmark(cfg, progress=progress, diarize=diarize_timer(cfg) if cfg.diarization.enabled else None)


def speed_overview(cfg: Any) -> dict[str, Any]:
    """What the settings pages show next to "Geschwindigkeit messen"."""
    from callrec.power import power_state
    from callrec.speakers.threads import asr_threads

    last = load_result()
    plan = asr_threads(cfg.transcription.cpu_threads, cfg.transcription.parallel_lanes, busy=False,
                       tuned=load_tuned())
    measured = bool(last and set(last) - {"engines"})  # an engine comparison alone is no speed measurement
    lines = report_lines(last) if last and measured else [
        "Noch nicht gemessen. Die Messung dauert einige Minuten und nutzt einen Ausschnitt der neuesten Aufnahme "
        "(es wird nichts davon gespeichert)."]
    engines = (last or {}).get("engines")
    from callrec.asr import nano

    return {"plan": f"Whisper rechnet mit {plan.describe()}.", "lines": lines, "power": power_state().warning(),
            "measured": measured, "nano_ready": nano.is_ready(),
            "engine_lines": engine_report_lines(engines) if isinstance(engines, dict) else []}


# -- 0.5: engine comparison Whisper / Transcribe 2 Nano ----------------------------------------------------
# Excerpts of the user's own recordings (several, both tracks; German and - if a recent recording was
# English - English) run through both engines, each in its own worker process (peak memory per engine).
# Whisper first: it also decides the language of every excerpt (the app's rule, German prior), which Nano
# then gets forced - as in real use. Only counts and timings are kept (benchmark.json "engines"); the words
# travel through a temporary file that the app reads and deletes at once, and the side-by-side differences
# live only in memory (settings page / console) - nothing of the content goes to a log or a stored file.
ENGINE_SECONDS = 60.0
ENGINE_MAX_SOURCES = 3
_FILLERS = {"äh", "ähm", "öh", "öhm", "hm", "hmm", "mhm", "äm", "eh", "ehm", "uh", "um", "uhm", "mm", "ah", "oh"}


def engines_file() -> Path:
    return paths.data_dir() / "benchmark" / "engine_words.json"


def peak_memory_mb() -> float | None:
    """Peak working set of this process (Windows ``peak_wset``; elsewhere ``ru_maxrss``)."""
    try:
        import psutil

        mi = psutil.Process().memory_info()
        peak = getattr(mi, "peak_wset", None)
        if peak:
            return round(peak / 1e6, 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        import resource

        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e3, 1)  # KiB on Linux
    except Exception:  # noqa: BLE001
        return None


def norm_words(words: list[str]) -> list[str]:
    import re

    out = []
    for w in words:
        n = re.sub(r"[^\w]+", "", w.lower())
        if n:
            out.append(n)
    return out


def classify(word: str) -> str:
    """Category of a differing word (for the verdict)."""
    w = word.strip()
    n = w.lower().strip(".,;:!?\"'()…-")
    if any(ch.isdigit() for ch in w) or n in {"eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun",
                                              "zehn", "hundert", "tausend", "prozent", "one", "two", "three"}:
        return "numbers"
    if n in _FILLERS:
        return "fillers"
    if w[:1].isupper():
        return "names"
    if len(n) <= 3:
        return "short"
    return "other"


CATEGORY_TEXT = {"numbers": "Zahlen", "fillers": "Füllwörtern (äh, hm)", "names": "Namen und großgeschriebenen Wörtern",
                 "short": "kurzen Wörtern", "other": "sonstigen Wörtern"}


def differences(a: list[str], b: list[str], context: int = 3, limit: int = 40) -> tuple[list[dict[str, str]], dict[str, int]]:
    """Side by side where the two word lists differ (``a`` = Whisper, ``b`` = Nano), normalised for case and
    punctuation, with ``context`` words around; and the categories of the differing words."""
    na, nb = norm_words(a), norm_words(b)
    # keep the original spelling aligned with the normalised list
    oa = [w for w in a if norm_words([w])]
    ob = [w for w in b if norm_words([w])]
    sm = difflib.SequenceMatcher(None, na, nb, autojunk=False)
    rows: list[dict[str, str]] = []
    cats: dict[str, int] = {}
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        for w in oa[i1:i2] + ob[j1:j2]:
            c = classify(w)
            cats[c] = cats.get(c, 0) + 1
        if len(rows) < limit:
            rows.append({"before": " ".join(oa[max(0, i1 - context):i1]), "whisper": " ".join(oa[i1:i2]),
                         "nano": " ".join(ob[j1:j2]), "after": " ".join(oa[i2:i2 + context])})
    return rows, cats


def fmt_factor(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def engine_verdict(cmp: dict[str, Any]) -> str:
    """One plain German sentence, e.g. „Nano ist auf diesem PC 6,2-mal schneller; 93 % gleiche Wörter;
    Abweichungen vor allem bei Namen und großgeschriebenen Wörtern“."""
    w, n = cmp.get("whisper") or {}, cmp.get("nano") or {}
    if not w.get("rtf") or not n.get("rtf"):
        return "Vergleich unvollständig – " + (cmp.get("error") or "eine Engine lieferte kein Ergebnis") + "."
    ratio = float(w["rtf"]) / float(n["rtf"])
    speed = (f"Nano ist auf diesem PC {fmt_factor(ratio)}-mal schneller" if ratio >= 1.05 else
             f"Nano ist auf diesem PC {fmt_factor(1 / ratio)}-mal langsamer" if ratio <= 0.95 else
             "Nano ist auf diesem PC etwa gleich schnell")
    parts = [speed, f"{cmp.get('agreement', 0) * 100:.0f} % gleiche Wörter"]
    cats = dict(cmp.get("categories") or {})
    if cats and sum(cats.values()) > 0:
        top = max(cats, key=lambda c: cats[c])
        parts.append(f"Abweichungen vor allem bei {CATEGORY_TEXT.get(top, top)}")
    flags = []
    if n.get("repetitions"):
        flags.append(f"Nano: {n['repetitions']} Wiederholungsschleife(n)")
    if n.get("empty"):
        flags.append(f"Nano: {n['empty']} Ausschnitt(e) ohne Text")
    if w.get("repetitions"):
        flags.append(f"Whisper: {w['repetitions']} Wiederholungsschleife(n)")
    if flags:
        parts.append(", ".join(flags))
    return "; ".join(parts) + "."


def pick_sources(root: Path, limit: int = ENGINE_MAX_SOURCES, scan: int = 30) -> list[Path]:
    """The newest recordings with audio: up to ``limit - 1`` German (or undetermined) ones and the newest one
    that was transcribed in English (from its earlier language decision), if any among the last ``scan``."""
    import json as _json

    from callrec.audio.finalize import find_audio

    if not root.exists():
        return []
    folders = [p for p in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)][:scan]
    other: list[Path] = []
    english: Path | None = None
    for f in folders:
        if find_audio(f) is None:
            continue
        lang = ""
        try:
            meta = _json.loads((f / "meta.json").read_text(encoding="utf-8"))
            t = (meta.get("processing") or {}).get("transcription") or {}
            lang = str((t.get("language_detection") or {}).get("language") or (t.get("mic") or {}).get("language") or "")
        except (OSError, ValueError):
            pass
        if lang.startswith("en") and english is None:
            english = f
        elif len(other) < max(1, limit - 1):
            other.append(f)
    return other + ([english] if english is not None else [])


def engines_worker_main(job_path: str, out_path: str, model_factory: Any = None, engine_factory: Any = None) -> int:
    """``python -m callrec.asr.worker --benchmark-engines JOB --out RESULT`` - one engine per process."""
    from callrec.asr import language as lang
    from callrec.asr import quality
    from callrec.asr import worker as w
    from callrec.asr.engines import NANO, WhisperEngine
    from callrec.asr.session import LaneGate, Piece, decoding_kwargs, detect_windows, plan_pieces, run_lanes
    from callrec.models import AsrSegment, Word

    w.lower_priority()
    job = json.loads(Path(job_path).read_text(encoding="utf-8"))
    engine_name = str(job.get("engine") or "whisper")
    if engine_name == NANO and engine_factory is None:
        from callrec.asr.nano_engine import preload_runtime

        preload_runtime()  # PyTorch's OpenMP runtime before CTranslate2's (see there)
    seconds = float(job.get("seconds", ENGINE_SECONDS))
    vad = dict(job["vad"])
    samples: dict[str, Any] = {}

    def track_samples(src: int, track: str) -> Any:
        key = f"{src}:{track}"
        if key not in samples:
            samples[key] = w._decode_track(str(job["sources"][src][track]))
        return samples[key]

    excerpts: list[dict[str, Any]] = list(job.get("excerpts") or [])
    w.emit_safe("STAGE prepare")
    if not excerpts:
        for src in range(len(job["sources"])):
            for track in ("mic", "remote"):
                x = track_samples(src, track)
                start, speech = densest_window(w._vad_chunks(x, vad), seconds)
                if speech < 10.0:
                    continue
                end = min(len(x), start + int(seconds * 16000))
                excerpts.append({"id": f"{src}-{track}", "source": src, "track": track, "start": start, "end": end,
                                 "speech_s": round(speech, 1)})
    for ex in excerpts:
        x = track_samples(int(ex["source"]), str(ex["track"]))
        ex["chunks"] = [{"start": c["start"] + ex["start"], "end": c["end"] + ex["start"]}
                        for c in clip_chunks(w._vad_chunks(x[ex["start"]:ex["end"]], vad), 0, ex["end"] - ex["start"])]
    t_load = time.monotonic()
    threads = int(job.get("threads") or 0)
    lanes = max(1, int(job.get("lanes") or 1))
    if engine_name == NANO:
        lanes = 1
        if engine_factory is not None:
            engine = engine_factory(job, threads)
        else:
            from callrec.asr.nano_engine import NanoEngine

            engine = NanoEngine(str(job["model_dir"]), threads)
        detector = None
    else:
        if model_factory is None:
            from faster_whisper import WhisperModel

            model_factory = WhisperModel
        model = w.load_model(model_factory, str(job["model"]), "cpu", "int8", job.get("download_root") or None,
                             num_workers=lanes, cpu_threads=threads)
        dec = dict(job.get("decoding") or {})
        engine = WhisperEngine(model, str(job["model"]), "int8", decoding_kwargs(dec, {}, False), False, lanes)
        detector = model
    load_s = time.monotonic() - t_load
    spec = dict(job.get("language") or {})
    candidates = list(spec.get("candidates") or ["de", "en"])

    def run_one(ex: dict[str, Any]) -> dict[str, Any]:
        x = track_samples(int(ex["source"]), str(ex["track"]))
        if detector is not None and not ex.get("language"):
            measured = detect_windows(detector, x, ex["chunks"], 2, candidates)
            d = lang.decide({"t": list(measured.get("windows") or [])}, candidates,
                            float(spec.get("threshold", 0.75)), float(spec.get("min_speech_s", 20.0)))
            ex["language"] = str(d.get("language") or candidates[0])
        pieces = plan_pieces({ex["track"]: ex["chunks"]}, lanes, min_s=5.0, max_s=max(5.0, seconds / (2 * lanes)))
        results: dict[int, list[dict[str, Any]]] = {}
        t0 = time.monotonic()

        def work(lane: int, piece: Piece) -> float:
            results[piece.index] = engine.transcribe_piece(lane, x, piece, ex.get("language"), lambda f: None,
                                                           lambda: None)
            return 0.0

        run_lanes(pieces, lanes, LaneGate(lanes), work)
        wall = time.monotonic() - t0
        segs = [s for i in sorted(results) for s in results[i]]
        words = [wd["text"].strip() for s in segs for wd in s["words"]]
        asr = [AsrSegment(s["start"], s["end"], s["text"], [Word(**wd) for wd in s["words"]]) for s in segs]
        reps = quality.find_repetitions(asr, 4)
        return {"id": ex["id"], "wall_s": round(wall, 2), "seconds": round((ex["end"] - ex["start"]) / 16000, 1),
                "rtf": round(wall / max(1e-6, (ex["end"] - ex["start"]) / 16000), 3), "words": words,
                "repetitions": len(reps), "empty": not words and float(ex.get("speech_s") or 0) >= 10}

    thread_runs: list[dict[str, Any]] = []
    if engine_name == NANO and excerpts and len(job.get("thread_candidates") or []) > 1:
        import importlib

        torch = importlib.import_module("torch")  # the engine is loaded: PyTorch is there

        first = excerpts[0]
        for t in job["thread_candidates"]:
            torch.set_num_threads(int(t))
            w.emit_safe(f"BENCHSTART {json.dumps({'label': f'{t} Threads', 'profile': 'Nano', 'batched': False})}")
            r = run_one(first)
            thread_runs.append({"threads": int(t), "rtf": r["rtf"]})
        best_t = min(thread_runs, key=lambda r: r["rtf"])["threads"]
        torch.set_num_threads(best_t)
        threads = best_t
    out_ex = []
    for i, ex in enumerate(excerpts):
        w.emit_safe(f"BENCHSTART {json.dumps({'label': ex['id'], 'profile': engine_name, 'batched': False})}")
        r = run_one(ex)
        r["language"] = ex.get("language")
        out_ex.append(r)
        w.emit_safe(f"PROGRESS {(i + 1) / max(1, len(excerpts)):.4f}")
    for ex in excerpts:
        ex.pop("chunks", None)
    res = {"engine": engine_name, "load_s": round(load_s, 1), "threads": threads, "lanes": lanes,
           "peak_mb": peak_memory_mb(), "thread_runs": thread_runs, "excerpts": excerpts, "results": out_ex}
    Path(out_path).write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    return 0


def compare_engines(wres: dict[str, Any], nres: dict[str, Any]) -> dict[str, Any]:
    """Counts, agreement and the side-by-side differences (``differences`` = text: keep in memory only)."""
    wr = {r["id"]: r for r in wres.get("results") or []}
    nr = {r["id"]: r for r in nres.get("results") or []}
    per: list[dict[str, Any]] = []
    diffs: list[dict[str, Any]] = []
    cats: dict[str, int] = {}
    same = 0.0
    total = 0
    for ex in wres.get("excerpts") or []:
        a, b = wr.get(ex["id"]), nr.get(ex["id"])
        if a is None or b is None:
            continue
        agree = word_agreement(norm_words(a["words"]), norm_words(b["words"]))
        n = max(len(a["words"]), len(b["words"]))
        same += agree * n
        total += n
        rows, c = differences(a["words"], b["words"])
        for k, v in c.items():
            cats[k] = cats.get(k, 0) + v
        per.append({"id": ex["id"], "track": ex["track"], "seconds": a["seconds"], "speech_s": ex.get("speech_s"),
                    "language": a.get("language"), "whisper_rtf": a["rtf"], "nano_rtf": b["rtf"],
                    "whisper_words": len(a["words"]), "nano_words": len(b["words"]), "agreement": agree,
                    "whisper_repetitions": a["repetitions"], "nano_repetitions": b["repetitions"],
                    "nano_empty": bool(b["empty"])})
        diffs.append({"id": ex["id"], "track": ex["track"], "language": a.get("language"), "rows": rows})

    def tot(res: dict[str, Any], key: str) -> float:
        return sum(float(r[key]) for r in res.get("results") or [] if r["id"] in wr and r["id"] in nr)

    secs = tot(wres, "seconds") or 1.0

    def side(res: dict[str, Any]) -> dict[str, Any]:
        rs = [r for r in res.get("results") or [] if r["id"] in wr and r["id"] in nr]
        return {"rtf": round(tot(res, "wall_s") / secs, 3) if rs else None, "peak_mb": res.get("peak_mb"),
                "load_s": res.get("load_s"), "threads": res.get("threads"), "lanes": res.get("lanes"),
                "repetitions": sum(int(r["repetitions"]) for r in rs), "empty": sum(1 for r in rs if r["empty"]),
                "thread_runs": res.get("thread_runs") or []}

    out = {"excerpts": per, "whisper": side(wres), "nano": side(nres),
           "agreement": round(same / total, 4) if total else 0.0, "categories": cats, "differences": diffs}
    out["verdict"] = engine_verdict(out)
    return out


def engine_report_lines(cmp: dict[str, Any]) -> list[str]:
    from callrec.asr.language import language_name

    lines = [f"Vergleich Whisper / Transcribe 2 Nano vom {str(cmp.get('at', ''))[:16].replace('T', ' ')}: "
             f"{len(cmp.get('excerpts') or [])} Ausschnitte eigener Aufnahmen"]
    if cmp.get("power_warning"):
        lines.append(f"Achtung: {cmp['power_warning']}")
    lines.append(cmp.get("verdict") or engine_verdict(cmp))
    w, n = cmp.get("whisper") or {}, cmp.get("nano") or {}
    lines.append(f"  Whisper: Echtzeitfaktor {fmt_rtf(w.get('rtf'))} ({w.get('lanes')}×{w.get('threads')} Threads), "
                 f"höchster Speicherbedarf {w.get('peak_mb') or '?'} MB, Laden {w.get('load_s')} s")
    lines.append(f"  Nano: Echtzeitfaktor {fmt_rtf(n.get('rtf'))} ({n.get('threads')} Threads"
                 + (", gemessen: " + ", ".join(f"{t['threads']} → {fmt_rtf(t['rtf'])}" for t in n.get("thread_runs") or [])
                    if n.get("thread_runs") else "") + f"), höchster Speicherbedarf {n.get('peak_mb') or '?'} MB, "
                 f"Laden {n.get('load_s')} s")
    for e in cmp.get("excerpts") or []:
        lines.append(f"  {e['id']} ({'Ich' if e['track'] == 'mic' else 'Gegenseite'}, "
                     f"{language_name(str(e.get('language') or ''))}, {e['seconds']:.0f} s): "
                     f"Whisper {fmt_rtf(e['whisper_rtf'])} / Nano {fmt_rtf(e['nano_rtf'])}, "
                     f"{e['agreement'] * 100:.0f} % gleiche Wörter ({e['whisper_words']} / {e['nano_words']} Wörter)"
                     + (", Nano ohne Text" if e.get("nano_empty") else "")
                     + (f", Wiederholungen W {e['whisper_repetitions']} / N {e['nano_repetitions']}"
                        if e.get("whisper_repetitions") or e.get("nano_repetitions") else ""))
    lines.append("Übernommen wird nichts automatisch: Nano lässt sich unter Einstellungen → Transkription wählen oder "
                 "für eine einzelne Aufnahme ausprobieren („Mit Nano neu transkribieren“).")
    return lines


def difference_lines(cmp: dict[str, Any], limit: int = 15) -> list[str]:
    """The side-by-side differences as text (console; shown locally only)."""
    out: list[str] = []
    for d in cmp.get("differences") or []:
        out.append(f"— {d['id']} ({d.get('language') or '?'}):")
        for r in (d.get("rows") or [])[:limit]:
            out.append(f"   … {r['before']} [Whisper: {r['whisper'] or '–'} | Nano: {r['nano'] or '–'}] {r['after']} …")
    return out


class CallWatch:
    """Ends the running engine comparison worker as soon as a recording or a Teams call starts (0.5 review)."""

    def __init__(self, poll_s: float = 2.0, reason: Callable[[], str] | None = None) -> None:
        import threading

        from callrec.speakers.threads import busy_reason as call_reason

        self.why = ""
        self._reason = reason or call_reason
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(poll_s,), name="compare-call-watch", daemon=True)
        self._thread.start()

    def _run(self, poll_s: float) -> None:
        from callrec.asr.transcriber import _ACTIVE, _ACTIVE_LOCK

        while not self._stop.wait(poll_s):
            why = self._reason()
            if not why:
                continue
            self.why = why
            with _ACTIVE_LOCK:
                procs = [p for p in _ACTIVE if "--benchmark-engines" in list(getattr(p, "args", None) or [])]
            for p in procs:
                try:
                    p.kill()
                except OSError:
                    pass
            if procs:
                log.info("Vergleich Whisper/Nano beendet: %s", why)
                return

    def stop(self) -> None:
        self._stop.set()


def cleanup_engine_words() -> None:
    """Words of a comparison that was ended hard (app killed between writing and reading them): never kept."""
    for engine in ("whisper", "nano"):
        try:
            engines_file().with_name(f"engine_words_{engine}.json").unlink(missing_ok=True)
        except OSError:
            pass


def run_engine_comparison(cfg: Any, folders: list[Path] | None = None, seconds: float = ENGINE_SECONDS,
                          progress: Callable[[float, str], None] = lambda f, m: None, transcriber: Any = None,
                          runner: Callable[[list[str], Callable[[str], None]], int] | None = None,
                          save: bool = True) -> dict[str, Any]:
    """Both engines on excerpts of the user's recordings; stores only counts (benchmark.json "engines")."""
    from callrec.asr import nano
    from callrec.asr.profiles import decoding_for
    from callrec.asr.transcriber import TranscriptionError, WhisperSubprocessTranscriber, WorkerOutput
    from callrec.audio.finalize import find_audio
    from callrec.power import power_state
    from callrec.speakers.threads import asr_threads, physical_cores

    cleanup_engine_words()
    st = nano.status()
    if not st.ready:
        raise RuntimeError(f"Transcribe 2 Nano ist nicht nutzbar: {st.text}")
    reason = busy_reason()
    if reason and runner is None:
        raise RuntimeError(reason)
    sources = folders or pick_sources(cfg.recordings_path())
    found = [(f, fa) for f in sources if (fa := find_audio(f)) is not None]
    if not found:
        raise FileNotFoundError("Keine Aufnahme mit fertigem Audio gefunden – für den Vergleich werden eigene "
                                "Aufnahmen gebraucht.")
    tr = transcriber or WhisperSubprocessTranscriber(cfg.transcription, paths.models_dir() / "whisper")
    cores = physical_cores()
    plan = asr_threads(cfg.transcription.cpu_threads, cfg.transcription.parallel_lanes, busy=False, tuned=load_tuned())
    work = paths.data_dir() / "benchmark"
    work.mkdir(parents=True, exist_ok=True)
    t = cfg.transcription
    dec = decoding_for(t, None)
    base = {"seconds": seconds, "vad": dec.vad(), "sources": [{"mic": str(fa.mic), "remote": str(fa.remote)}
                                                              for _f, fa in found],
            "language": {"candidates": list(t.language_candidates), "threshold": t.language_switch_threshold,
                         "min_speech_s": t.language_min_speech_s}}
    candidates = sorted({max(1, cores // 2), cores, max(1, cores - 2)})

    def run(engine: str, extra: dict[str, Any]) -> dict[str, Any]:
        job_path, out_path = work / f"engines_{engine}.json", engines_file().with_name(f"engine_words_{engine}.json")
        job_path.write_text(json.dumps({**base, "engine": engine, **extra}, ensure_ascii=False), encoding="utf-8")
        out_path.unlink(missing_ok=True)

        class _Out(WorkerOutput):
            def feed(self, line: str) -> None:
                if line.startswith("BENCHSTART "):
                    try:
                        d = json.loads(line.split(" ", 1)[1])
                        progress(-1.0, f"{'Nano' if engine == 'nano' else 'Whisper'}: {d['label']}")
                    except (ValueError, KeyError):
                        pass
                    return
                super().feed(line)

        out = _Out(lambda f, m="": progress(f, m))
        cmd = tr.command_prefix + ["--benchmark-engines", str(job_path), "--out", str(out_path)]
        try:
            rc = runner(cmd, out.feed) if runner is not None else tr._run(cmd, lambda f, m="": None,
                                                                          work / "benchmark.log", out)
        finally:
            job_path.unlink(missing_ok=True)  # names the recordings' files
        try:
            if rc != 0 or not out_path.exists():
                raise TranscriptionError(f"Vergleich ({engine}) fehlgeschlagen (Exit-Code {rc}), Details: "
                                         f"{work / 'benchmark.log'}")
            return dict(json.loads(out_path.read_text(encoding="utf-8")))
        finally:
            out_path.unlink(missing_ok=True)  # the words: read once, never kept on disk

    started = time.monotonic()
    # 0.5 review: a call or recording that starts during the comparison ends it at once (it runs at full power)
    watch = CallWatch() if runner is None else None
    try:
        progress(-1.0, "Whisper: Ausschnitte wählen und Sprache erkennen")
        wres = run("whisper", {"model": tr.plan().model_for("cpu"), "download_root": str(tr.download_root),
                               "lanes": plan.lanes, "threads": plan.threads, "decoding": dec.to_dict()})
        excerpts = [{k: v for k, v in e.items() if k != "chunks"} for e in wres.get("excerpts") or []]
        langs = {r["id"]: r.get("language") for r in wres.get("results") or []}
        for e in excerpts:
            e["language"] = langs.get(e["id"])
        progress(-1.0, "Nano: Threads messen")
        nres = run("nano", {"model_dir": st.model_dir, "threads": cores, "thread_candidates": candidates,
                            "excerpts": excerpts})
    except TranscriptionError as exc:
        if watch is not None and watch.why:
            raise RuntimeError(f"Vergleich abgebrochen: {watch.why} – bitte danach noch einmal.") from exc
        raise
    finally:
        if watch is not None:
            watch.stop()
    cmp = compare_engines(wres, nres)
    cmp.update(at=datetime.now(UTC).astimezone().isoformat(timespec="seconds"), cores=cores,
               wall_s=round(time.monotonic() - started, 1), recordings=len(found))
    pw = power_state()
    if pw.warning():
        cmp["power_warning"] = pw.warning()
    if save:
        stored = {k: v for k, v in cmp.items() if k != "differences"}  # counts only, no words
        data = load_result() or {}
        data["engines"] = stored
        tmp = result_file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(result_file())
    return cmp

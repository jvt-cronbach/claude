"""Cohere Transcribe 2 Nano as an ASR engine (0.5, experiment) - worker side.

Inference route (see README "Versuch: Transcribe 2 Nano"): Hugging Face Transformers 5.27.1, model
class ``cohere_asr_v2`` (Conformer encoder, Transformer decoder, two alignment heads), PyTorch 2.15
on the CPU, torchaudio 2.11.1 for the word timestamps (``torchaudio.functional.forced_align``).
What this module relies on is taken from the Transformers source of that version
(``models/cohere_asr_v2/processing_cohere_asr_v2.py`` and ``modeling_cohere_asr_v2.py``) and its
model documentation:

* ``processor.apply_transcription_request(audio_list, language=..., transcript_mode="verbatim")``
  builds the decoder prompt; ``language`` is one of 14 codes or ``None`` (the model detects it but
  does not report which); audio of up to 30 s is one row, longer audio is cut at a quiet point
  into chunks of at most 35 s (``inputs["audio_chunk_index"]``);
* ``model.generate(**inputs, return_alignment_logits=True)`` (greedy, one sequence per row) returns
  ``sequences`` and ``alignment_logits``; ``processor.decode(sequences, skip_special_tokens=True)``
  the text of each row;
* ``processor.align_word_timestamps(texts, alignment_logits, attention_mask, language,
  audio_chunk_index)`` returns per audio ``{"text", "chunks": [{"text", "timestamp": (start, end)}],
  "unaligned_words": [{"text", "index"}], "alignment_error"}`` - seconds relative to that audio,
  10-ms resolution (CTC head plus word-boundary head); punctuation-only words are left out.

None of this could be executed while writing it (no model download possible); every assumption is
checked by the self-test (:func:`selftest`) before the engine can be chosen, and at runtime by
:func:`callrec.asr.engines.check_track` - a wrong assumption fails visibly and the recording is
transcribed with Whisper.

No glossary/hotwords and no initial prompt: the model has no documented mechanism for them.
"""

from __future__ import annotations

import time
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from callrec.asr.engines import NANO, EngineFailed

SR = 16000
CLIP_MAX_S = 30.0  # the processor's fast path: up to 30 s is one row (35 s chunk - 5 s search window)
BATCH_CLIPS = 2  # rows per generate call: a pause during a call takes effect after at most ~60 s of audio
TOKENS_BASE, TOKENS_PER_S = 48, 12  # max_new_tokens per row: a loop ends here instead of running on
SEGMENT_GAP_S = 1.0
SEGMENT_MAX_WORDS = 40
LANGUAGES = ("ar", "de", "el", "en", "es", "fr", "it", "ja", "ko", "nl", "pl", "pt", "vi", "zh")
REPO = "CohereLabs/cohere-transcribe-2.0-nano"


def compression_ratio(text: str) -> float:
    """As faster-whisper's ``get_compression_ratio`` (repetition indicator for the quality check)."""
    b = text.encode("utf-8")
    return len(b) / len(zlib.compress(b)) if b else 0.0


def model_language(language: str | None) -> str | None:
    """The app's decision as the model's language code; ``None`` (the model detects) for anything else."""
    code = (language or "").strip().lower()
    return code if code in LANGUAGES else None


def plan_clips(chunks: list[dict[str, int]], max_s: float = CLIP_MAX_S) -> list[tuple[int, int]]:
    """Rows on the *concatenated* speech timeline of ``chunks`` (sample ranges): whole VAD chunks are
    grouped up to ``max_s``; a chunk longer than that is a row of its own, which the processor cuts at
    quiet points (never a hard cut inside a word as a fixed 30-s window would make)."""
    clips: list[tuple[int, int]] = []
    limit = int(max_s * SR)
    pos = start = 0
    for c in chunks:
        n = int(c["end"]) - int(c["start"])
        if n <= 0:
            continue
        if pos > start and pos + n - start > limit:
            clips.append((start, pos))
            start = pos
        pos += n
        if pos - start > limit:  # one long chunk: alone
            clips.append((start, pos))
            start = pos
    if pos > start:
        clips.append((start, pos))
    return clips


def timed_words(aligned: dict[str, Any], offset_s: float, duration_s: float) -> tuple[list[dict[str, Any]], int]:
    """Words of one row's alignment, shifted to the piece timeline; words the aligner could not time get
    times interpolated between their neighbours (probability 0). Returns (words, number interpolated)."""
    timed = [{"text": str(c["text"]), "start": float(c["timestamp"][0]), "end": float(c["timestamp"][1])}
             for c in aligned.get("chunks") or []]
    missing = sorted(aligned.get("unaligned_words") or [], key=lambda u: int(u.get("index", 0)))
    words: list[dict[str, Any]] = [dict(w, probability=1.0) for w in timed]
    for u in missing:
        i = max(0, min(len(words), int(u.get("index", len(words)))))
        prev_end = words[i - 1]["end"] if i > 0 else 0.0
        nxt = words[i]["start"] if i < len(words) else max(prev_end, duration_s)
        words.insert(i, {"text": str(u.get("text", "")), "start": prev_end, "end": max(prev_end, nxt),
                         "probability": 0.0})
    for w in words:
        w["start"] = max(0.0, min(duration_s, w["start"])) + offset_s
        w["end"] = max(0.0, min(duration_s, w["end"])) + offset_s
        w["text"] = " " + w["text"].strip()
    return words, len(missing)


def words_to_segments(words: list[dict[str, Any]], avg_logprob: float | None = None) -> list[SimpleNamespace]:
    """Whisper-like segments (objects, see :func:`callrec.asr.session.restore_segments`): split at a pause
    of more than :data:`SEGMENT_GAP_S`, at a sentence end, or after :data:`SEGMENT_MAX_WORDS` words."""
    segs: list[SimpleNamespace] = []
    cur: list[SimpleNamespace] = []

    def flush() -> None:
        if cur:
            text = "".join(w.word for w in cur).strip()
            segs.append(SimpleNamespace(start=cur[0].start, end=cur[-1].end, text=text, words=list(cur),
                                        avg_logprob=avg_logprob, compression_ratio=round(compression_ratio(text), 3),
                                        temperature=0.0))
            cur.clear()

    for w in words:
        nw = SimpleNamespace(start=float(w["start"]), end=float(w["end"]), word=str(w["text"]),
                             probability=float(w.get("probability", 1.0)))
        if cur and (nw.start - cur[-1].end > SEGMENT_GAP_S or len(cur) >= SEGMENT_MAX_WORDS):
            flush()
        cur.append(nw)
        if len(cur) >= 3 and nw.word.rstrip().endswith((".", "?", "!")):
            flush()
    flush()
    return segs


def preload_runtime() -> None:
    """Import PyTorch BEFORE faster-whisper/CTranslate2 in a Nano process (0.5). Both wheels ship Intel's OpenMP
    runtime (``libiomp5md.dll``) and load it by full path; Windows resolves a later dependency on that name to
    the copy loaded first - so with PyTorch first there is one active OpenMP runtime in the process. (Two
    initialised copies abort the process with "OMP: Error #15"; the Whisper language detection therefore runs
    in a process of its own.)"""
    import importlib

    try:
        importlib.import_module("torch")
    except Exception as exc:  # noqa: BLE001 - ImportError, DLL load failure (OSError) ...
        raise EngineFailed(f"PyTorch nicht ladbar ({exc.__class__.__name__}: {exc})") from exc


def load(model_dir: str, threads: int) -> tuple[Any, Any]:
    """(processor, model) from the local folder - never the network. float32: the published weights are
    bfloat16, which is slow on CPUs without AVX-512 BF16 (e.g. the Ryzen 7 7735U)."""
    import importlib

    try:
        torch = importlib.import_module("torch")
        transformers = importlib.import_module("transformers")
        AutoModelForSpeechSeq2Seq, AutoProcessor = transformers.AutoModelForSpeechSeq2Seq, transformers.AutoProcessor  # noqa: N806
    except Exception as exc:  # noqa: BLE001 - ImportError, DLL load failure (OSError) ...
        raise EngineFailed(f"Pakete für Transcribe 2 Nano nicht ladbar ({exc.__class__.__name__}: {exc})") from exc
    if not Path(model_dir, "model.safetensors").is_file():
        raise EngineFailed(f"Modell nicht gefunden ({model_dir})")
    if threads > 0:
        torch.set_num_threads(int(threads))
    try:
        torch.set_num_interop_threads(1)
    except RuntimeError:  # only possible before the first parallel work; harmless
        pass
    try:
        # never code from the model folder (trust_remote_code), only the safetensors weights (no pickle)
        processor = AutoProcessor.from_pretrained(model_dir, local_files_only=True, trust_remote_code=False)
        model = AutoModelForSpeechSeq2Seq.from_pretrained(model_dir, dtype=torch.float32, local_files_only=True,
                                                          trust_remote_code=False, use_safetensors=True)
        model.eval()
    except Exception as exc:  # noqa: BLE001
        raise EngineFailed(f"Modell nicht ladbar ({exc.__class__.__name__}: {exc})") from exc
    return processor, model


class NanoEngine:
    """One model, one lane (PyTorch parallelises inside the model with ``threads``)."""

    name = NANO
    max_lanes = 1
    compute_type = "float32"

    def __init__(self, model_dir: str, threads: int, batch_clips: int = BATCH_CLIPS,
                 loader: Callable[[str, int], tuple[Any, Any]] = load,
                 inference_mode: Callable[[], Any] | None = None) -> None:
        self.model_dir = model_dir
        self.model = f"{REPO} (Versuch)"
        self.threads = threads
        self.batch_clips = max(1, int(batch_clips))
        self.processor, self.net = loader(model_dir, threads)
        self._inference_mode = inference_mode  # None = torch.inference_mode (tests: a stand-in)
        self.unaligned: dict[str, int] = {}
        self.truncated = 0  # rows that hit max_new_tokens (probably a loop)
        self.rows = 0

    def detector(self) -> None:
        return None

    def info(self) -> dict[str, Any]:
        return {"engine": NANO, "model": self.model, "transcript_mode": "verbatim", "threads": self.threads,
                "rows": self.rows, "truncated_rows": self.truncated,
                "notes": ["Glossar und Zusatzkontext wirken bei diesem Modell nicht (kein solcher Mechanismus)."]}

    def _run_rows(self, audios: list[Any], language: str | None) -> list[dict[str, Any]]:
        """Alignment output per audio (see module doc)."""
        lang = model_language(language)
        ctx = self._inference_mode
        if ctx is None:
            import importlib

            ctx = importlib.import_module("torch").inference_mode
        inputs = self.processor.apply_transcription_request(audios, language=lang, transcript_mode="verbatim")
        longest = max(len(a) for a in audios) / SR
        max_new = int(TOKENS_BASE + TOKENS_PER_S * min(longest, 35.0))
        with ctx():
            out = self.net.generate(**inputs, return_alignment_logits=True, max_new_tokens=max_new,
                                    do_sample=False, num_beams=1)
        seqs = out.sequences
        texts = self.processor.decode(seqs, skip_special_tokens=True)
        texts = [texts] if isinstance(texts, str) else list(texts)
        self.rows += len(texts)
        try:  # a row without its end token ran into max_new_tokens
            eos = getattr(self.processor.tokenizer, "eos_token_id", None)
            if eos is not None:
                self.truncated += sum(1 for row in seqs.tolist() if eos not in row)
        except Exception:  # noqa: BLE001 - only a statistic
            pass
        aligned = self.processor.align_word_timestamps(texts, out.alignment_logits, inputs["attention_mask"],
                                                       language=lang,
                                                       audio_chunk_index=inputs.get("audio_chunk_index"))
        aligned = [aligned] if isinstance(aligned, dict) else list(aligned)
        if len(aligned) != len(audios):
            raise EngineFailed(f"Ausrichtung lieferte {len(aligned)} Ergebnisse für {len(audios)} Abschnitte")
        return aligned

    def transcribe_piece(self, lane: int, samples: Any, piece: Any, language: str | None,
                         on_segment: Callable[[float], None], between: Callable[[], None]) -> list[dict[str, Any]]:
        from callrec.asr.session import piece_audio, restore_segments

        audio = piece_audio(samples, piece)
        clips = plan_clips(piece.chunks)
        segments: list[SimpleNamespace] = []
        unaligned = 0
        for i in range(0, len(clips), self.batch_clips):
            between()  # a pause during a call stops here (between two generate calls)
            batch = clips[i:i + self.batch_clips]
            try:
                aligned = self._run_rows([audio[s:e] for s, e in batch], language)
            except EngineFailed:
                raise
            except Exception as exc:  # noqa: BLE001 - every failure of the model is a fallback to Whisper
                raise EngineFailed(f"Fehler im Modell ({exc.__class__.__name__}: {exc})") from exc
            for (s, e), row in zip(batch, aligned, strict=True):
                words, missing = timed_words(row, s / SR, (e - s) / SR)
                unaligned += missing
                segments.extend(words_to_segments(words))
            # progress after every batch: the parent's stall watchdog sees a live worker (a piece is up to 10 min)
            on_segment(min(1.0, batch[-1][1] / max(1, len(audio))))
        self.unaligned[piece.track] = self.unaligned.get(piece.track, 0) + unaligned
        return restore_segments(iter(segments), piece)  # progress was reported per batch above


# -- self-test (worker ``--nano-selftest``) ------------------------------------------------------------
def read_clip(path: str) -> Any:
    """A reference clip as 16-kHz mono float32."""
    import numpy as np
    import soundfile as sf

    data, rate = sf.read(str(path), dtype="float32", always_2d=False)
    if getattr(data, "ndim", 1) > 1:
        data = data.mean(axis=1)
    if rate != SR:
        import soxr

        data = soxr.resample(data, rate, SR)
    return np.asarray(data, dtype=np.float32)


def selftest(job: dict[str, Any], emit: Callable[[str], None] = lambda line: None,
             loader: Callable[[str, int], tuple[Any, Any]] = load,
             references: dict[str, list[str]] | None = None,
             inference_mode: Callable[[], Any] | None = None) -> dict[str, Any]:
    """Load the model and transcribe the reference clips of the model repository (German and English).

    Checks per clip: words at all, every word timed, times ordered and inside the clip, and - when a
    Whisper model was available - agreement with Whisper's words on the same clip (``references`` by
    clip name). Then the whole engine path the app uses (pieces from VAD chunks, rows, timestamps
    mapped back) on the clips joined with pauses. Returns {"ok", "checks": [...], ...}."""
    import numpy as np

    from callrec.asr.benchmark import word_agreement
    from callrec.asr.session import Piece

    checks: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    t0 = time.monotonic()
    try:
        engine = NanoEngine(str(job["model_dir"]), int(job.get("threads") or 0), loader=loader,
                            inference_mode=inference_mode)
    except EngineFailed as exc:
        check("Modell laden", False, str(exc))
        return {"ok": False, "checks": checks}
    load_s = time.monotonic() - t0
    check("Modell laden", True, f"{load_s:.1f} s")
    clips = list(job.get("clips") or [])
    audio_s = compute_s = 0.0
    joined: list[Any] = []
    joined_lang = None
    for clip in clips:
        emit(f"SELFTEST {clip['name']}")
        try:
            data = read_clip(str(clip["path"]))
        except Exception as exc:  # noqa: BLE001
            check(f"{clip['name']}: Beispiel lesen", False, f"{exc.__class__.__name__}: {exc}")
            continue
        dur = len(data) / SR
        lang = str(clip.get("language") or "") or None
        t1 = time.monotonic()
        try:
            row = engine._run_rows([data], lang)[0]
        except Exception as exc:  # noqa: BLE001
            check(f"{clip['name']}: transkribieren", False, f"{exc.__class__.__name__}: {exc}")
            continue
        compute_s += time.monotonic() - t1
        audio_s += dur
        words, missing = timed_words(row, 0.0, dur)
        texts = [w["text"].strip() for w in words]
        check(f"{clip['name']}: Wörter erkannt", len(words) >= 5, f"{len(words)} Wörter")
        check(f"{clip['name']}: jedes Wort mit Zeitstempel", missing == 0 and bool(row.get("chunks")),
              f"{missing} ohne Zeitstempel" + (f" ({row.get('alignment_error')})" if row.get("alignment_error") else ""))
        starts = [w["start"] for w in words]
        ordered = starts == sorted(starts) and all(w["end"] >= w["start"] for w in words)
        inside = all(-0.01 <= w["start"] <= dur + 0.01 and w["end"] <= dur + 0.01 for w in words)
        check(f"{clip['name']}: Zeitstempel geordnet und im Ausschnitt", ordered and inside,
              f"erstes Wort bei {starts[0]:.2f} s, letztes endet bei {words[-1]['end']:.2f} s von {dur:.1f} s"
              if words else "keine Wörter")
        ref = (references or {}).get(str(clip["name"]))
        if ref is not None:
            agree = word_agreement([normalize(t) for t in texts], [normalize(t) for t in ref])
            check(f"{clip['name']}: stimmt mit Whisper überein", agree >= 0.6,
                  f"{agree * 100:.0f} % gleiche Wörter".replace(".", ","))
        else:  # Whisper not available: this check is skipped, not failed
            checks.append({"name": f"{clip['name']}: Vergleich mit Whisper", "ok": True,
                           "detail": "übersprungen (Whisper-Modell nicht geladen)", "skipped": True})
        if joined_lang in (None, lang):
            joined_lang = lang
            joined.append(data)
    # the app's own path: VAD-like chunks with pauses, one long chunk (> 30 s, cut by the processor)
    if joined:
        emit("SELFTEST Ablauf wie in der App")
        gap = np.zeros(int(2.5 * SR), np.float32)
        parts: list[Any] = []
        chunks: list[dict[str, int]] = []
        pos = 0
        for d in joined:
            parts += [gap, d]
            pos += len(gap)
            chunks.append({"start": pos, "end": pos + len(d)})
            pos += len(d)
        samples = np.concatenate(parts)
        long_chunk = [{"start": chunks[0]["start"], "end": chunks[-1]["end"]}]
        for label, ch in (("mehrere Abschnitte", chunks), ("ein langer Abschnitt", long_chunk)):
            try:
                segs = engine.transcribe_piece(0, samples, Piece("mic", ch), joined_lang, lambda f: None,
                                               lambda: None)
                words = [w for s in segs for w in s["words"]]
                starts = [w["start"] for w in words]
                inside = all(any(c["start"] / SR - 0.05 <= w["start"] <= c["end"] / SR + 0.05 for c in ch)
                             for w in words)
                check(f"Ablauf wie in der App ({label})", len(words) >= 5 and starts == sorted(starts) and inside,
                      f"{len(words)} Wörter, Zeiten {'in' if inside else 'NICHT in'} der Sprache")
            except Exception as exc:  # noqa: BLE001
                check(f"Ablauf wie in der App ({label})", False, f"{exc.__class__.__name__}: {exc}")
    ok = bool(checks) and all(c["ok"] for c in checks) and audio_s > 0
    return {"ok": ok, "checks": checks, "load_s": round(load_s, 1),
            "rtf": round(compute_s / audio_s, 3) if audio_s else None, "threads": engine.threads}


def normalize(word: str) -> str:
    import re

    return re.sub(r"[^\w]+", "", word.lower())

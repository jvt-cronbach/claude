"""ASR engines behind one narrow interface (0.5).

The session worker (:func:`callrec.asr.worker.run_session`) does everything around the recognition
itself - decoding the audio, the Silero VAD, the language decision, cutting the speech into pieces,
the lanes and the pause during a call, the checkpoint - and asks an *engine* only to transcribe one
piece: the speech chunks of the piece concatenated, as faster-whisper's own VAD path does. The engine
returns segments on that concatenated timeline; :func:`callrec.asr.session.restore_segments` maps
them back to the recording's clock for every engine alike. Everything downstream (speaker
assignment, fragments, repetition check, timings, versions) reads the same result structure.

Engines:

* ``whisper`` (default): faster-whisper / CTranslate2, unchanged behaviour;
* ``nano`` (experiment, :mod:`callrec.asr.nano_engine`): Cohere Transcribe 2 Nano through Hugging
  Face Transformers on PyTorch (CPU). Installed only on request (:mod:`callrec.asr.nano`).

An engine that cannot produce a usable result raises :class:`EngineFailed`; the parent then
transcribes the recording with Whisper and says so (:class:`callrec.asr.transcriber.EngineFailedError`).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

WHISPER, NANO = "whisper", "nano"
ENGINES = (WHISPER, NANO)
LABELS = {WHISPER: "Whisper (Standard)", NANO: "Transcribe 2 Nano (Versuch)"}
SHORT_LABELS = {WHISPER: "Whisper", NANO: "Transcribe 2 Nano"}
ENGINE_HELP = {WHISPER: "faster-whisper, wie bisher.",
               NANO: "Versuch: neue Transkript-Version mit Cohere Transcribe 2 Nano; die bisherige bleibt. Glossar "
                     "und Zusatzkontext wirken hier nicht (die Korrekturliste schon). Versagt Nano, übernimmt Whisper."}
# plausibility of a finished track (see check_track): normal conversational speech has 100-180 words per
# minute of VAD speech; far fewer means the engine lost most of it (wrong language token, broken alignment)
MIN_WORDS_PER_SPEECH_MIN = 25.0
CHECK_MIN_SPEECH_S = 30.0  # below this the word rate says little (a few short answers)
MAX_UNALIGNED_SHARE = 0.05  # words without a timestamp (interpolated): more than this = unusable


def label(engine: str) -> str:
    return LABELS.get(engine, engine)


class EngineFailed(RuntimeError):  # noqa: N818 - the name is the protocol ("ENGINEFAILED")
    """The engine cannot produce a usable result (import error, model missing, exception, implausible
    output). The parent transcribes the recording with Whisper instead."""


class AsrEngine(Protocol):
    name: str  # "whisper" | "nano"
    model: str  # what the result files record as "model"
    compute_type: str
    max_lanes: int  # parallel lanes the engine can serve (Nano: 1)

    def detector(self) -> Any | None:
        """A faster-whisper model for the language detection (``detect_windows``), or None."""

    def transcribe_piece(self, lane: int, samples: Any, piece: Any, language: str | None,
                         on_segment: Callable[[float], None], between: Callable[[], None]) -> list[dict[str, Any]]:
        """Segment dicts of one piece on the recording's clock (see :func:`callrec.asr.session.restore_segments`)."""

    def info(self) -> dict[str, Any]:
        """What the result records about the engine (name, model, notes)."""


class WhisperEngine:
    """faster-whisper 1.2.1: the behaviour up to 0.4.4, unchanged."""

    name = WHISPER
    max_lanes = 64

    def __init__(self, model: Any, model_name: str, compute_type: str, kwargs: dict[str, Any], batched: bool,
                 lanes: int) -> None:
        self.whisper = model
        self.model = model_name
        self.compute_type = compute_type
        self.kwargs = kwargs
        self.batched = batched
        if batched:
            from faster_whisper import BatchedInferencePipeline

            self._engines: list[Any] = [BatchedInferencePipeline(model) for _ in range(lanes)]
        else:
            self._engines = [model] * lanes

    def detector(self) -> Any:
        return self.whisper

    def transcribe_piece(self, lane: int, samples: Any, piece: Any, language: str | None,
                         on_segment: Callable[[float], None], between: Callable[[], None]) -> list[dict[str, Any]]:
        from callrec.asr.session import transcribe_piece

        return transcribe_piece(self._engines[lane], samples, piece, language, self.kwargs, self.batched,
                                on_segment, between)

    def info(self) -> dict[str, Any]:
        return {"engine": WHISPER, "model": self.model}


# -- plausibility (every engine; only Nano's results are checked, Whisper keeps its behaviour) ---------
def check_track(track: str, speech_s: float, segments: list[dict[str, Any]], unaligned: int = 0) -> str:
    """Why a finished track looks unusable ("" = plausible).

    No words for a track with speech, far too few words, a word without times or a large share of words
    that could not be timed - each is raised as :class:`EngineFailed` by the Nano engine so that the
    recording is transcribed with Whisper instead of keeping a silently broken transcript."""
    words = [w for s in segments for w in s.get("words") or []]
    for w in words:
        try:
            start, end = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            return f"Spur {track}: Wort ohne Zeitstempel"
        if not (start == start and end == end) or end < start:  # NaN or reversed
            return f"Spur {track}: ungültiger Zeitstempel ({start}–{end})"
    if speech_s >= CHECK_MIN_SPEECH_S:
        if not words:
            return f"Spur {track}: kein einziges Wort bei {speech_s:.0f} s Sprache"
        rate = len(words) / (speech_s / 60.0)
        if rate < MIN_WORDS_PER_SPEECH_MIN:
            return (f"Spur {track}: nur {len(words)} Wörter bei {speech_s:.0f} s Sprache "
                    f"({rate:.0f} je Minute) – unplausibel wenig")
    if words and unaligned / max(1, len(words)) > MAX_UNALIGNED_SHARE:
        return f"Spur {track}: {unaligned} von {len(words)} Wörtern ohne Zeitstempel"
    if any(s.get("text") and not s.get("words") for s in segments):
        return f"Spur {track}: Text ohne Wort-Zeitstempel"
    return ""

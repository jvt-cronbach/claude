"""Which way does a voice leak between the two tracks? (0.5.2)

Up to 0.5.1 the "is this remote cluster really you?" check (:mod:`callrec.speakers.trackcheck`) looked
only at *whether* the same words / a similar voice appear on both tracks, never at the *direction*.
Both directions produce that:

* **sidetone** - your own voice on the remote track ("Abhören", monitoring): the microphone is the
  source; the copy on the remote track is later. During that cluster the microphone carries your
  voice at your normal level.
* **echo** - the other side's voice on the microphone (laptop speakers, speakerphone, open-ear /
  bone-conduction headsets whose microphone picks up their own playback, no echo cancellation on
  the raw capture): the remote track is the source; the copy on the microphone is later and much
  quieter than your own speech (and band-limited).

In the echo case the old check flagged the *remote person* as "probably you": the mic transcript
contained their words at the same times, and the "own voice" embedding was computed over all mic
speech - including the leaked remote voice. The speaker was then neither offered for naming nor
named automatically.

This module decides the direction per remote speaker from the cached 20 ms loudness envelopes of
both tracks (no audio needed at identification time):

* **level**: the median mic level during the speaker's turns relative to your own speaking level
  (mic active while the remote track is silent). Your own voice ~0 dB; a leaked copy -10..-35 dB.
* **timing**: the lag of the best envelope correlation within those turns (mic later = echo).

It also yields the spans where only the microphone is active (for an uncontaminated embedding of
your own voice) and the mic words that are leaked copies of remote words (removed from the mic
transcript, so the other side's words appear once, under their name).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from callrec.models import AsrResult, AsrSegment, SpeakerTurn

FRAME_S = 0.02
MAX_LAG_S = 0.4
MIN_FRAMES = 100  # 2 s of the speaker with the remote track active
MIN_CORR = 0.45  # below this the mic does not follow the remote speaker at all (independent talkers)
MIN_CORR_ECHO = 0.3  # ... unless level AND lag both say "a quieter, later copy" (double talk lowers the correlation)
NOISE_MARGIN_DB = 10.0
SELF_REL_DB = -5.0  # mic during the cluster at least this loud relative to your own speech: your voice
ECHO_REL_DB = -9.0  # at most this loud: a leaked copy of the other side
LAG_DECISIVE_S = 0.03  # a lag beyond this decides on its own when the level does not
MIC_ONLY_PAD_S = 0.3
MIN_OWN_S = 3.0
MIN_STD_DB = 2.0  # speech swings by tens of dB between syllables and pauses
KIND_SELF, KIND_ECHO, KIND_UNCLEAR, KIND_NONE = "self", "echo", "unclear", "none"


def to_db(env: np.ndarray) -> np.ndarray:
    return (20.0 * np.log10(np.asarray(env, dtype=np.float32) + 1e-5)).astype(np.float32)


def _active(db: np.ndarray) -> np.ndarray:
    """Speech-active frames: within 30 dB of the loud part of the track, above -55 dBFS and clearly above the
    track's own noise floor (a remote track with comfort noise or hiss is not "active" all the time)."""
    if db.size == 0:
        return np.zeros(0, bool)
    top = float(np.percentile(db, 95))
    floor = float(np.percentile(db, 10))
    return db > max(-55.0, top - 30.0, min(floor + NOISE_MARGIN_DB, top - 6.0))


def _dilate(mask: np.ndarray, n: int) -> np.ndarray:
    if n <= 0 or not mask.any():
        return mask
    k = np.ones(2 * n + 1, dtype=np.int32)
    return np.convolve(mask.astype(np.int32), k, mode="same") > 0


@dataclass
class SpeakerLeak:
    kind: str  # self | echo | unclear | none
    corr: float
    lag_s: float
    mic_rel_db: float | None  # mic level during this speaker relative to your own speech
    frames: int

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "corr": round(self.corr, 3), "lag_s": round(self.lag_s, 3),
                "mic_rel_db": None if self.mic_rel_db is None else round(self.mic_rel_db, 1), "frames": self.frames}


@dataclass
class LeakReport:
    speakers: dict[str, SpeakerLeak] = field(default_factory=dict)
    own_level_db: float | None = None
    own_s: float = 0.0

    @property
    def echo_into_mic(self) -> bool:
        """The other side reached the microphone (at least one remote speaker leaks into it)."""
        return any(s.kind == KIND_ECHO and s.frames >= MIN_FRAMES for s in self.speakers.values())

    def kind(self, sid: str) -> str:
        s = self.speakers.get(sid)
        return s.kind if s is not None else ""

    def to_dict(self) -> dict[str, Any]:
        return {"speakers": {k: v.to_dict() for k, v in self.speakers.items()},
                "own_level_db": None if self.own_level_db is None else round(self.own_level_db, 1),
                "own_s": round(self.own_s, 1), "echo_into_mic": self.echo_into_mic}

    @staticmethod
    def from_dict(d: dict[str, Any] | None) -> LeakReport | None:
        if not isinstance(d, dict) or "speakers" not in d:
            return None
        sp = {str(k): SpeakerLeak(str(v.get("kind", "")), float(v.get("corr") or 0.0), float(v.get("lag_s") or 0.0),
                                  None if v.get("mic_rel_db") is None else float(v["mic_rel_db"]), int(v.get("frames") or 0))
              for k, v in (d.get("speakers") or {}).items() if isinstance(v, dict)}
        own = d.get("own_level_db")
        return LeakReport(sp, None if own is None else float(own), float(d.get("own_s") or 0.0))


def _turn_mask(turns: list[SpeakerTurn], sid: str, n: int) -> np.ndarray:
    m = np.zeros(n, bool)
    for t in turns:
        if t.speaker == sid:
            a, b = max(0, int(t.start / FRAME_S)), min(n, int(np.ceil(t.end / FRAME_S)))
            if b > a:
                m[a:b] = True
    return m


def _best_lag(mic_db: np.ndarray, rem_db: np.ndarray, frames: np.ndarray) -> tuple[float, float]:
    """(correlation, lag in s; > 0 = the mic is later) of the envelopes on ``frames``."""
    n = mic_db.size
    max_lag = int(MAX_LAG_S / FRAME_S)
    vals: dict[int, float] = {}
    for k in range(-max_lag, max_lag + 1):
        f = frames[(frames + k >= 0) & (frames + k < n)]
        if f.size < MIN_FRAMES // 2:
            continue
        x, y = mic_db[f + k], rem_db[f]
        if float(np.std(x)) < MIN_STD_DB or float(np.std(y)) < MIN_STD_DB:
            continue  # no speech-like loudness changes (a steady tone or hum correlates by accident)
        vals[k] = float(np.corrcoef(x, y)[0, 1])
    if not vals:
        return 0.0, 0.0
    best = max(vals, key=lambda k: vals[k])
    c = vals[best]
    lag = float(best)
    lo, hi = vals.get(best - 1), vals.get(best + 1)
    if lo is not None and hi is not None:  # parabolic interpolation: sub-frame lag
        den = lo - 2 * c + hi
        if abs(den) > 1e-9:
            lag += max(-0.5, min(0.5, 0.5 * (lo - hi) / den))
    return c, lag * FRAME_S


def classify(corr: float, lag_s: float, rel_db: float | None) -> str:
    """The direction for one remote speaker. "self" needs both: your speaking level on the mic AND the mic
    leading (the copy on the remote track is later) - blocking a voice from naming must rest on a
    measurement, never on a lag of 0 (an offset between the tracks) or the level alone."""
    if corr < MIN_CORR:
        if corr >= MIN_CORR_ECHO and rel_db is not None and rel_db <= ECHO_REL_DB and lag_s >= LAG_DECISIVE_S:
            return KIND_ECHO
        return KIND_NONE
    by_level = ""
    if rel_db is not None:
        by_level = KIND_SELF if rel_db >= SELF_REL_DB else KIND_ECHO if rel_db <= ECHO_REL_DB else ""
    by_lag = KIND_ECHO if lag_s >= LAG_DECISIVE_S else KIND_SELF if lag_s <= -LAG_DECISIVE_S else ""
    if KIND_ECHO in (by_level, by_lag):
        if KIND_SELF in (by_level, by_lag) and abs(lag_s) >= 2 * LAG_DECISIVE_S:
            return KIND_UNCLEAR  # level and a clear lag disagree
        return KIND_ECHO
    if by_level == KIND_SELF and lag_s <= -LAG_DECISIVE_S / 2:
        return KIND_SELF
    return KIND_UNCLEAR  # without your own speaking level (you never spoke alone) never "self"


def analyse(mic_env: np.ndarray, remote_env: np.ndarray, turns: list[SpeakerTurn]) -> LeakReport:
    """``mic_env``/``remote_env``: linear RMS per 20 ms frame (:func:`callrec.speakers.trackcheck.envelope`)."""
    n = int(min(np.asarray(mic_env).size, np.asarray(remote_env).size))
    rep = LeakReport()
    if n < MIN_FRAMES:
        return rep
    mdb, rdb = to_db(np.asarray(mic_env)[:n]), to_db(np.asarray(remote_env)[:n])
    mic_act, rem_act = _active(mdb), _active(rdb)
    mic_only = mic_act & ~_dilate(rem_act, int(MIC_ONLY_PAD_S / FRAME_S))
    rep.own_s = float(mic_only.sum()) * FRAME_S
    if rep.own_s >= MIN_OWN_S:
        rep.own_level_db = float(np.median(mdb[mic_only]))
    elif float(mic_act.sum()) * FRAME_S >= MIN_OWN_S:
        # never silent on the remote track while you speak - exactly what sidetone does: your level is then the
        # typical level of the active microphone (a leaked copy of the other side is far quieter than that)
        rep.own_level_db = float(np.median(mdb[mic_act]))
    for sid in dict.fromkeys(t.speaker for t in turns):
        mask = _turn_mask(turns, sid, n) & rem_act
        frames = np.flatnonzero(mask)
        if frames.size < MIN_FRAMES:
            rep.speakers[sid] = SpeakerLeak(KIND_NONE if frames.size else "", 0.0, 0.0, None, int(frames.size))
            continue
        corr, lag = _best_lag(mdb, rdb, frames)
        rel = float(np.median(mdb[frames])) - rep.own_level_db if rep.own_level_db is not None else None
        rep.speakers[sid] = SpeakerLeak(classify(corr, lag, rel), corr, lag, rel, int(frames.size))
    return rep


def mic_only_spans(mic_spans: list[tuple[float, float]], remote_env: np.ndarray,
                   min_len: float = 0.5) -> list[tuple[float, float]]:
    """Parts of the mic speech spans where the remote track is silent (your voice only)."""
    rdb = to_db(np.asarray(remote_env))
    busy = _dilate(_active(rdb), int(MIC_ONLY_PAD_S / FRAME_S))
    out: list[tuple[float, float]] = []
    for s, e in mic_spans:
        a, b = max(0, int(s / FRAME_S)), min(busy.size, int(np.ceil(e / FRAME_S)))
        start: int | None = None
        for i in range(a, b + 1):
            free = i < b and not busy[i]
            if free and start is None:
                start = i
            elif not free and start is not None:
                if (i - start) * FRAME_S >= min_len:
                    out.append((start * FRAME_S, i * FRAME_S))
                start = None
    return out


# -- leaked words on the mic transcript ---------------------------------------------------------------
LEAK_WORD_MAX_REL_DB = -6.0  # a mic word this loud relative to your own speech is yours, never a leaked copy


def word_rel_db(mic_db: np.ndarray, own_level_db: float, start: float, end: float) -> float | None:
    """Median mic level of [start, end) relative to your own speaking level (None: outside the envelope)."""
    a, b = max(0, int(start / FRAME_S)), min(mic_db.size, int(np.ceil(end / FRAME_S)))
    if b <= a:
        return None
    return float(np.median(mic_db[a:b])) - own_level_db


def leaked_mic_words(mic: AsrResult | None, remote: AsrResult | None, turns: list[SpeakerTurn],
                     source_ok: Any, mic_db: np.ndarray | None = None,
                     own_level_db: float | None = None) -> set[tuple[int, int]]:
    """(segment index, word index) of mic words that are copies of remote words: the same word on the
    remote track at about the same time (the remote one not later than the mic one + 0.3 s), spoken by a
    remote speaker for which ``source_ok(sid)`` is true (the echo direction), AND quiet on the microphone
    (``mic_db``: the mic envelope in dB, at most ``LEAK_WORD_MAX_REL_DB`` relative to ``own_level_db``).
    Short words between two leaked words of the same segment go with them (same level test).

    The level test is what keeps your own words: both saying "genau", talking at the same time, repeating a
    phrase of the other side - your word is at your speaking level, a leaked copy 10-35 dB below it. Without
    the envelope or your speaking level nothing is removed."""
    from callrec.speakers import trackcheck

    if mic is None or remote is None or mic_db is None or own_level_db is None or source_ok is None:
        return set()
    mic_db = np.asarray(mic_db, dtype=np.float32)

    def quiet(w: Any) -> bool:
        rel = word_rel_db(mic_db, float(own_level_db), w.start, w.end)
        return rel is not None and rel <= LEAK_WORD_MAX_REL_DB
    rem: dict[str, list[tuple[float, str]]] = {}
    index = None
    if turns:
        from callrec.speakers.assign import TurnIndex

        index = TurnIndex(turns)
    for seg in remote.segments:
        for w in seg.words or []:
            tok = trackcheck._TOKEN.sub("", w.text.casefold())
            if len(tok) < trackcheck.MIN_WORD_LEN:
                continue
            t = (w.start + w.end) / 2
            sid = (index.speaker_for(t - 0.01, t + 0.01, max_distance=0.5) if index is not None else "") or "?"
            if source_ok(sid):
                rem.setdefault(tok, []).append((t, sid))
    out: set[tuple[int, int]] = set()
    for si, seg in enumerate(mic.segments):
        words = seg.words or []
        flags: list[bool | None] = []
        for w in words:
            tok = trackcheck._TOKEN.sub("", w.text.casefold())
            if len(tok) < trackcheck.MIN_WORD_LEN:
                flags.append(None)  # decided by its neighbours
                continue
            t = (w.start + w.end) / 2
            flags.append(any(-trackcheck.WORD_TOLERANCE_S <= t - rt <= trackcheck.WORD_TOLERANCE_S and rt <= t + 0.3
                             for rt, _sid in rem.get(tok, [])))
        flags = [f if f is not True or quiet(w) else False for f, w in zip(flags, words, strict=True)]
        for wi, f in enumerate(flags):
            if f is True:
                out.add((si, wi))
            elif f is None:
                prev = next((flags[j] for j in range(wi - 1, -1, -1) if flags[j] is not None), None)
                nxt = next((flags[j] for j in range(wi + 1, len(flags)) if flags[j] is not None), None)
                if prev is True and nxt is True and quiet(words[wi]):
                    out.add((si, wi))
    return out


def without_words(asr: AsrResult, drop: set[tuple[int, int]]) -> AsrResult:
    """A copy of ``asr`` without the given words (segments left empty are dropped)."""
    import dataclasses

    segs: list[AsrSegment] = []
    for si, seg in enumerate(asr.segments):
        if not any(k[0] == si for k in drop):
            segs.append(seg)
            continue
        keep = [w for wi, w in enumerate(seg.words or []) if (si, wi) not in drop]
        if not keep:
            continue
        text = "".join(w.text for w in keep).strip()
        segs.append(dataclasses.replace(seg, start=keep[0].start, end=keep[-1].end, text=text, words=keep))
    return dataclasses.replace(asr, segments=segs)


def echo_source(tc: dict[str, Any] | None) -> Any:
    """From the stored track check of a recording: a predicate "the words of this remote speaker may
    have leaked into the microphone" - or None when nothing is to be removed from the mic transcript.

    Never for a cluster that may be your own voice (then the mic words are the originals), never for a
    speaker the microphone does not follow at all."""
    if not isinstance(tc, dict) or not tc.get("mic_echo"):
        return None
    suspects = set((tc.get("self_suspects") or {}).keys())
    rep = LeakReport.from_dict(tc.get("leak"))
    if rep is None:
        lag = (tc.get("metrics") or {}).get("lag_s")
        if suspects or (isinstance(lag, (int, float)) and lag < 0):
            return None  # direction unknown and possibly your voice on the remote track: leave the mic as it is
        return lambda sid: True
    echo = rep.echo_into_mic

    def ok(sid: str) -> bool:
        if sid in suspects:
            return False
        k = rep.kind(sid)
        return k == KIND_ECHO or (echo and k in ("", KIND_UNCLEAR))

    return ok

"""Differential driver (0.5 review, used by tests/test_review_050.py; not a test itself).

Runs ``callrec.asr.worker.run_session`` of ONE source tree (argv[1], e.g. the 0.4.4 tree from git or the current
one) on a deterministic fake faster-whisper for random case ``argv[2]`` (profile, lanes, VAD on/off, forced or
detected language, decoding options, padded windows with words past the last speech, empty and text-only
segments, silent tracks) and writes everything observable as JSON to argv[3]: the result, the per-track files,
every call to faster-whisper with its keyword arguments, the model constructor arguments, the worker's stdout
protocol lines and the checkpoint files. argv[4] = "stop:K": the process "dies" (BaseException) at the K-th
transcribe call; argv[5]: checkpoint folder.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import random
import sys
from pathlib import Path
from types import SimpleNamespace

src, seed, out = sys.argv[1], int(sys.argv[2]), Path(sys.argv[3])
mode = sys.argv[4] if len(sys.argv) > 4 else ""
ckdir = sys.argv[5] if len(sys.argv) > 5 else ""
sys.path.insert(0, src)

import numpy as np  # noqa: E402

SR = 16000


class Killed(BaseException):
    pass


CALLS: list[dict] = []
STOP = int(mode.split(":")[1]) if mode.startswith("stop:") else -1


def make_track(rng, duration_s, first_id, lang_of, en_share):
    n = int(duration_s * SR)
    samples = np.zeros(n, np.float32)
    utter = []
    pos = int(rng.uniform(0, 3) * SR) if rng.random() < 0.7 else 0
    wid = first_id
    while pos < n:
        u0 = pos
        lang = "en" if rng.random() < en_share else "de"
        for _ in range(rng.randint(1, 40)):
            wl = int(rng.uniform(0.12, 0.7) * SR)
            if pos + wl > n:
                break
            samples[pos:pos + wl] = wid
            lang_of[wid] = lang
            wid += 1
            pos += wl + int(rng.uniform(0.0, 0.3) * SR)
        utter.append((u0, min(pos, n)))
        pos += int(rng.uniform(0.1, rng.choice([2.0, 9.0, 40.0])) * SR)
    chunks = []
    pad = int(rng.choice([0.0, 0.2, 0.4]) * SR)
    for s, e in utter:
        if chunks and s - chunks[-1]["end"] < 2 * SR:
            chunks[-1]["end"] = e
        else:
            chunks.append({"start": s, "end": e})
    res = []
    for i, c in enumerate(chunks):
        lo = max(0, c["start"] - pad, res[-1]["end"] if res else 0)
        hi = min(n, c["end"] + pad)
        if i + 1 < len(chunks):
            hi = min(hi, (c["end"] + chunks[i + 1]["start"]) // 2)
        # split chunks longer than 30 s (Silero max_speech_duration_s)
        while hi - lo > 30 * SR:
            res.append({"start": lo, "end": lo + 30 * SR})
            lo += 30 * SR
        res.append({"start": lo, "end": hi})
    return samples, res


def runs(a):
    a = np.asarray(a)
    if not a.size:
        return []
    ch = np.flatnonzero(np.diff(a) != 0) + 1
    b = np.concatenate([[0], ch, [a.size]])
    return [(int(a[s]), int(s), int(e)) for s, e in zip(b[:-1], b[1:], strict=True) if a[s] != 0]


def h(x) -> int:
    return int(hashlib.sha256(np.asarray(x).tobytes()).hexdigest()[:8], 16)


def segs_for(audio, offset_s=0.0):
    rr = runs(audio)
    hv = h(audio)
    segs, cur = [], []
    dur = len(audio) / SR

    def flush(extra_text=""):
        if cur:
            k = (cur[0].start * 1000 + hv) % 97
            segs.append(SimpleNamespace(start=cur[0].start, end=cur[-1].end + (0.37 if k % 5 == 0 else 0.0),
                                        text=" ".join(w.word for w in cur) + extra_text, words=list(cur),
                                        avg_logprob=-0.1 - k / 300.0, compression_ratio=1.0 + k / 50.0,
                                        temperature=None if k % 7 == 0 else (k % 3) * 0.2))
            cur.clear()

    for wid, s, e in rr:
        # word times jittered a little (as a real model): sometimes before the speech or past the end
        js = ((wid * 7919 + hv) % 41 - 20) / 1000.0
        je = ((wid * 104729 + hv) % 61 - 10) / 1000.0
        w = SimpleNamespace(start=max(0.0, offset_s + s / SR + js), end=offset_s + e / SR + je, word=f" w{wid}",
                            probability=((wid + hv) % 100) / 100.0)
        if cur and (w.start - cur[-1].end > 1.0 or len(cur) >= 12):
            flush()
        cur.append(w)
    flush()
    if hv % 3 == 0:  # padded window: a hallucinated word past the last speech
        segs.append(SimpleNamespace(start=offset_s + dur, end=offset_s + dur + 1.2, text=" Danke.",
                                    words=[SimpleNamespace(start=offset_s + dur + 0.1, end=offset_s + dur + 1.1,
                                                           word=" Danke.", probability=0.3)],
                                    avg_logprob=-0.9, compression_ratio=0.8, temperature=0.0))
    if hv % 4 == 1:  # an empty segment, and a text-only segment
        segs.insert(0, SimpleNamespace(start=offset_s, end=offset_s + 0.5, text="  ", words=[], avg_logprob=-1.0,
                                       compression_ratio=0.5, temperature=0.0))
    return segs


class FE:
    n_samples, nb_max_frames, sampling_rate = 30 * SR, 3000, SR

    def __call__(self, seg):
        return np.tile(np.asarray(seg, np.float32)[::160], (2, 1))


LANG_OF: dict[int, str] = {}
MULTI = True


def record(kind, audio, language, kw):
    rec = {"kind": kind, "n": int(len(audio)), "h": h(audio), "language": language}
    for k, v in sorted(kw.items()):
        rec[k] = v if not isinstance(v, np.ndarray) else ["arr", int(v.size)]
    CALLS.append(rec)
    if 0 <= STOP <= len(CALLS) - 1:
        raise Killed()


class FakeWhisper:
    ctor: list[dict] = []

    def __init__(self, model, device, compute_type, download_root, local_files_only=False, **kw):
        FakeWhisper.ctor.append({"model": model, "device": device, "compute_type": compute_type,
                                 "local_files_only": local_files_only, **kw})

        class Inner:
            is_multilingual = MULTI

            def detect_language(self, enc):
                ids = [int(x) for x in np.asarray(enc)[0] if x > 0]
                en = sum(1 for i in ids if LANG_OF.get(i) == "en")
                p = (en + 0.5) / (len(ids) + 1.0)
                return [sorted([("<|en|>", p), ("<|de|>", 1 - p)], key=lambda x: -x[1])]

        self.model = Inner()
        self.feature_extractor = FE()

    def encode(self, f):
        return f

    def transcribe(self, audio, language=None, vad_filter=False, **kw):
        record("seq", audio, language, {"vad_filter": vad_filter, **kw})
        return iter(segs_for(audio)), SimpleNamespace(language=language)


class FakeBatched:
    def __init__(self, model):
        self.model = model

    def transcribe(self, audio, language=None, vad_filter=False, clip_timestamps=None, **kw):
        record("batched", audio, language, {"vad_filter": vad_filter, "clip_timestamps": clip_timestamps, **kw})
        o = []
        for c in clip_timestamps:
            s, e = int(round(c["start"] * SR)), int(round(c["end"] * SR))
            o.extend(segs_for(audio[s:e], s / SR))
        return iter(o), SimpleNamespace(language=language)


def main():  # noqa: C901 - a driver
    global MULTI
    import faster_whisper

    from callrec.asr import language as lang
    from callrec.asr import profiles as prof
    from callrec.asr import worker

    rng = random.Random(seed)
    tracks = {}
    tracks["mic"] = make_track(rng, rng.uniform(5, 1500), 1, LANG_OF, rng.choice([0.0, 0.05, 0.6]))
    tracks["remote"] = make_track(rng, rng.uniform(5, 1500), 100_000, LANG_OF, rng.choice([0.0, 0.05, 0.9]))
    if rng.random() < 0.1:  # a silent track
        tracks["remote"] = (np.zeros(int(rng.uniform(5, 100) * SR), np.float32), [])
    audio = {n: t[0] for n, t in tracks.items()}
    by_id = {id(a): n for n, a in audio.items()}
    worker._decode_track = lambda p: audio[p]
    vad_filter = rng.random() > 0.15
    worker._vad_chunks = (lambda x, vad: [dict(c) for c in tracks[by_id[id(x)]][1]]) if vad_filter else worker._vad_chunks
    faster_whisper.BatchedInferencePipeline = FakeBatched
    profile = rng.choice(prof.PROFILE_NAMES)
    MULTI = rng.random() > 0.1
    lanes = rng.choice([1, 1, 2, 3, 4])
    if rng.random() < 0.5:
        lspec = {"mode": "forced", "decision": lang.forced(rng.choice(["de", "en"]), list(tracks))}
    else:
        lspec = {"mode": "auto", "candidates": rng.choice([["de", "en"], ["de"], ["en", "de"]]),
                 "threshold": rng.choice([0.6, 0.75]), "min_speech_s": rng.choice([5.0, 20.0]),
                 "windows": rng.choice([3, 6]), "early_stop": rng.random() < 0.5}
    opts = {"condition_on_previous_text": rng.random() < 0.3, "initial_prompt": rng.choice(["", "Glossar: Foo, Bar"]),
            "hotwords": rng.choice(["", "Foo Bar"]), "hallucination_silence_threshold": rng.choice([0.0, 2.0]),
            "compression_ratio_threshold": rng.choice([2.4, 0.0]), "log_prob_threshold": rng.choice([-1.0, 0.0]),
            "no_speech_threshold": rng.choice([0.6, 0.0]), "repetition_penalty": rng.choice([1.0, 1.1]),
            "no_repeat_ngram_size": rng.choice([0, 3]), "multilingual": rng.random() < 0.2}
    dec = prof.PROFILES[profile].to_dict()
    job = {"model": "large-v3-turbo", "device": "cpu", "compute_type": rng.choice(["auto", "int8"]), "lanes": lanes,
           "threads": rng.choice([0, 2, 4]), "active_lanes": lanes,
           "tracks": {n: {"audio": n, "out": str(out.parent / f"{out.stem}_asr_{n}.json")} for n in tracks},
           "language": lspec, "decoding": dec, "options": opts, "vad_filter": vad_filter}
    if ckdir:
        job["checkpoint"] = ckdir
    buf = io.StringIO()
    err = io.StringIO()
    result = None
    killed = False
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
        try:
            result = worker.run_session(job, model_factory=FakeWhisper)
        except Killed:
            killed = True

    def strip(d):
        if isinstance(d, dict):
            return {k: strip(v) for k, v in d.items()
                    if k not in ("timing", "detect_s", "wall_s", "rtf", "decode_s", "vad_s", "lane_s", "total_s")}
        if isinstance(d, list):
            return [strip(x) for x in d]
        return d

    files = {}
    for n in tracks:
        p = Path(job["tracks"][n]["out"])
        if p.exists():
            files[n] = strip(json.loads(p.read_text(encoding="utf-8")))
            p.unlink()
    ck = {}
    if ckdir and Path(ckdir).exists():
        for p in sorted(Path(ckdir).iterdir()):
            ck[p.name] = json.loads(p.read_text(encoding="utf-8")) if p.suffix == ".json" else p.read_text()
    lines = []
    for ln in buf.getvalue().splitlines():
        parts = ln.split()
        if parts and parts[0] in ("TIMING",):
            ln = parts[0]
        if parts[:2] == ["STAGE", "transcribe"]:
            ln = "STAGE transcribe"
        lines.append(ln)
    calls = sorted(CALLS, key=lambda c: json.dumps(c, sort_keys=True, default=str))
    out.write_text(json.dumps({"killed": killed, "result": strip(result), "files": files, "ckpt": ck,
                               "calls": calls, "ctor": FakeWhisper.ctor, "lines": sorted(lines),
                               "lines_ordered_progress": [ln for ln in buf.getvalue().splitlines() if ln.startswith("STAGE")],
                               "profile": profile, "lanes": lanes}, sort_keys=True, default=str, indent=0))


main()

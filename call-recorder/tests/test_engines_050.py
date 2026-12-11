"""0.5: the ASR engine interface and the Transcribe 2 Nano experiment.

The real Nano model cannot run here. Its integration (:class:`callrec.asr.nano_engine.NanoEngine`: rows
from VAD chunks, the processor/model calls, alignment output -> words -> segments -> recording clock) runs
against a deterministic stand-in for the Transformers processor and model that behaves as the
``cohere_asr_v2`` source documents it: one text and one alignment result per audio, word times relative to
that audio, long audio cut into chunks inside the processor. On top of that the same ground-truth checks
as for Whisper (:mod:`tests.test_session_truth`): every word exactly once, on the recording's clock, for
random pause layouts, both profiles, forced and detected language, and resumed from a checkpoint.
"""

from __future__ import annotations

import contextlib
import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from callrec.asr import engines
from callrec.asr import nano_engine as ne
from callrec.asr import profiles as prof
from tests import test_session_truth as tt

SR = 16000


# -- stand-in for the Transformers processor/model of cohere_asr_v2 ------------------------------------------
class FakeSeqs(list):
    def tolist(self) -> list:
        return [list(r) for r in self]


class FakeProcessor:
    EOS = 3

    def __init__(self, drop_timestamps: bool = False, silent: bool = False) -> None:
        self.tokenizer = SimpleNamespace(eos_token_id=self.EOS)
        self.calls: list[dict[str, Any]] = []
        self.drop_timestamps = drop_timestamps
        self.silent = silent

    def apply_transcription_request(self, audios: list, language: str | None = None,
                                    transcript_mode: str = "verbatim") -> dict[str, Any]:
        assert transcript_mode == "verbatim"
        assert all(len(a) <= 600 * SR for a in audios)
        self.calls.append({"n": len(audios), "language": language, "seconds": [len(a) / SR for a in audios]})
        rows, index = [], []
        for i, a in enumerate(audios):
            if len(a) <= 30 * SR:  # the processor's fast path
                rows.append((i, 0, len(a)))
                index.append((i, None))
            else:  # chunks of at most 35 s, cut at a quiet point between 30 and 35 s (as the real one)
                for k, (s, e) in enumerate(_quiet_cuts(a)):
                    rows.append((i, s, e))
                    index.append((i, k))
        self._audios, self._rows = audios, rows
        return {"input_features": None, "attention_mask": np.ones((len(rows), 1)), "audio_chunk_index": index}

    def decode(self, seqs: Any, skip_special_tokens: bool = True) -> list[str]:
        return [" ".join(f"w{wid}" for wid, _s, _e in self._row_runs(r)) for r in range(len(self._rows))]

    def _row_runs(self, r: int) -> list[tuple[int, int, int]]:
        i, s, e = self._rows[r]
        return [] if self.silent else tt._runs(self._audios[i][s:e])

    def align_word_timestamps(self, texts: list[str], logits: Any, attention_mask: Any, language: str | None = None,
                              audio_chunk_index: list | None = None) -> list[dict[str, Any]]:
        assert len(texts) == len(self._rows) == len(audio_chunk_index or [])
        out: dict[int, dict[str, Any]] = {}
        for r, (i, s, _e) in enumerate(self._rows):
            d = out.setdefault(i, {"text": "", "chunks": [], "unaligned_words": [], "alignment_error": None})
            for wid, a, b in self._row_runs(r):
                if self.drop_timestamps:
                    d["unaligned_words"].append({"text": f"w{wid}", "index": len(d["chunks"]) +
                                                 len(d["unaligned_words"])})
                else:
                    d["chunks"].append({"text": f"w{wid}", "timestamp": ((s + a) / SR, (s + b) / SR)})
            d["text"] = (d["text"] + " " + texts[r]).strip()
        return [out[i] for i in sorted(out)]


def _quiet_cuts(a: Any) -> list[tuple[int, int]]:
    """The stand-in's chunking: a pause (silence) or, without one, the border between two words."""
    out, s = [], 0
    while len(a) - s > 35 * SR:
        win = np.asarray(a[s + 30 * SR:s + 35 * SR])
        quiet = np.flatnonzero(win == 0)
        if quiet.size:
            cut = s + 30 * SR + int(quiet[len(quiet) // 2])
        else:
            change = np.flatnonzero(np.diff(win) != 0)
            cut = s + 30 * SR + int(change[0]) + 1 if change.size else s + 35 * SR
        out.append((s, cut))
        s = cut
    out.append((s, len(a)))
    return out


class FakeNet:
    def __init__(self, processor: FakeProcessor, fail: BaseException | None = None) -> None:
        self.processor = processor
        self.fail = fail
        self.kwargs: list[dict[str, Any]] = []

    def generate(self, **kw: Any) -> Any:
        self.kwargs.append({k: v for k, v in kw.items() if k not in ("input_features", "attention_mask")})
        if self.fail is not None:
            raise self.fail
        assert kw["return_alignment_logits"] is True and kw["num_beams"] == 1
        n = len(self.processor._rows)
        return SimpleNamespace(sequences=FakeSeqs([[1, 2, FakeProcessor.EOS]] * n), alignment_logits=object())


def fake_loader(**opts: Any):
    def load(model_dir: str, threads: int):
        p = FakeProcessor(**{k: v for k, v in opts.items() if k in ("drop_timestamps", "silent")})
        return p, FakeNet(p, opts.get("fail"))

    return load


def nano_factory(**opts: Any):
    made: list[ne.NanoEngine] = []

    def factory(job: dict, threads: int) -> ne.NanoEngine:
        e = ne.NanoEngine("model", threads, loader=fake_loader(**opts), inference_mode=contextlib.nullcontext)
        made.append(e)
        return e

    factory.made = made  # type: ignore[attr-defined]
    return factory


def run_nano_session(tmp_path: Path, monkeypatch, tracks: dict[str, tuple], lanes: int, profile: str,
                     language: dict | None = None, factory: Any = None, checkpoint: Path | None = None) -> dict:
    from callrec.asr import language as lang
    from callrec.asr import worker

    audio = {name: t[0] for name, t in tracks.items()}
    chunks = {name: t[2] for name, t in tracks.items()}
    monkeypatch.setattr(worker, "_decode_track", lambda p: audio[p])
    monkeypatch.setattr(worker, "_vad_chunks", lambda x, vad: [dict(c) for c in chunks[tt._name_of(audio, x)]])
    job = {"model": "large-v3-turbo", "device": "cpu", "compute_type": "auto", "lanes": lanes, "threads": 2,
           "engine": "nano", "engine_spec": {"model_dir": "model"},
           "tracks": {n: {"audio": n, "out": str(tmp_path / f"asr_{n}.json")} for n in tracks},
           "language": language or {"mode": "forced", "decision": lang.forced("de", list(tracks))},
           "decoding": prof.PROFILES[profile].to_dict(), "options": {}, "vad_filter": True}
    if checkpoint is not None:
        job["checkpoint"] = str(checkpoint)
    res = worker.run_session(job, model_factory=tt.TruthWhisper, engine_factory=factory or nano_factory())
    res["asr"] = {n: json.loads((tmp_path / f"asr_{n}.json").read_text(encoding="utf-8")) for n in tracks}
    return res


# -- the ground truth, now through the Nano path -----------------------------------------------------------------
@pytest.mark.parametrize("seed", range(8))
def test_nano_path_every_word_once_on_the_recording_clock(tmp_path: Path, monkeypatch, seed: int):
    pytest.importorskip("faster_whisper")
    rng = random.Random(500 + seed)
    profile = prof.PROFILE_NAMES[seed % 3]
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    mic = tt.make_track(rng, rng.uniform(200, 800), 1, lang_of, pauses=(0.1, rng.choice([3.0, 9.0, 30.0])))
    remote = tt.make_track(rng, rng.uniform(200, 800), 100_000, lang_of, monologue=seed % 3 == 0)
    factory = nano_factory()
    res = run_nano_session(tmp_path, monkeypatch, {"mic": mic, "remote": remote}, 1 + seed % 3, profile,
                           factory=factory)
    for name, (samples, truth, chunks) in {"mic": mic, "remote": remote}.items():
        out = tt._words(res["asr"][name])
        tt.assert_exact(out, truth)
        assert res["asr"][name]["engine"] == "nano"
        assert res["asr"][name]["duration"] == pytest.approx(len(samples) / SR)
        # the same words and times as the Whisper path of 0.4 on the same chunks (the stand-ins agree)
        old = tt._old_path(samples, chunks)
        assert [w[0] for w in out] == [w[0] for w in old]
    assert res["lanes"] == 1 and res["engine"]["engine"] == "nano"
    proc = factory.made[0].processor
    assert all(c["language"] == "de" for c in proc.calls)
    assert all(n <= ne.BATCH_CLIPS for n in (c["n"] for c in proc.calls))
    # the job's lanes become the engine's threads (one model, one lane)
    assert res["threads"] == 2 * (1 + seed % 3)


def test_nano_long_chunks_are_cut_by_the_processor_and_lose_nothing(tmp_path: Path, monkeypatch):
    """VAD chunks longer than 30 s (a monologue without pauses) go to the processor whole."""
    pytest.importorskip("faster_whisper")
    rng = random.Random(3)
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    mic = tt.make_track(rng, 300, 1, lang_of, pauses=(0.1, 1.0))
    remote = tt.make_track(rng, 240, 100_000, lang_of, monologue=True)
    assert any(c["end"] - c["start"] > 35 * SR for c in mic[2] + remote[2])
    factory = nano_factory()
    res = run_nano_session(tmp_path, monkeypatch, {"mic": mic, "remote": remote}, 2, "ausgewogen", factory=factory)
    for name, (_s, truth, _c) in {"mic": mic, "remote": remote}.items():
        tt.assert_exact(tt._words(res["asr"][name]), truth)
    assert any(s > 30 for c in factory.made[0].processor.calls for s in c["seconds"])


def test_nano_worker_gets_the_language_forced_and_never_loads_whisper(tmp_path: Path, monkeypatch):
    """The decision comes from the parent (Whisper's detection in its own process): the Nano worker gets it
    forced. Should "auto" arrive anyway, the prior language is used - never a Whisper model next to PyTorch."""
    pytest.importorskip("faster_whisper")
    from callrec.asr import language as lang

    rng = random.Random(4)
    lang_of: dict[int, str] = {}
    tracks = {"mic": tt.make_track(rng, 200, 1, lang_of), "remote": tt.make_track(rng, 200, 100_000, lang_of)}
    tt.TruthWhisper.instances = []
    factory = nano_factory()
    decision = lang.forced("en", ["mic", "remote"], "erkannt")
    res = run_nano_session(tmp_path, monkeypatch, tracks, 1, "ausgewogen",
                           language={"mode": "forced", "decision": decision}, factory=factory)
    assert {c["language"] for c in factory.made[0].processor.calls} == {"en"}
    assert res["asr"]["mic"]["language"] == "en"
    res = run_nano_session(tmp_path, monkeypatch, tracks, 1, "ausgewogen",
                           language={"mode": "auto", "candidates": ["de", "en"]})
    assert res["language_detection"]["mode"] == "prior" and res["asr"]["mic"]["language"] == "de"
    assert tt.TruthWhisper.instances == []


# -- checkpoint and resume (the worker ended during a long call) ----------------------------------------------
class Killed(BaseException):  # a process kill is not an exception the engine could catch
    pass


@pytest.mark.parametrize("seed", range(4))
def test_nano_resumes_from_the_checkpoint_word_for_word(tmp_path: Path, monkeypatch, seed: int):
    pytest.importorskip("faster_whisper")
    rng = random.Random(900 + seed)
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    tracks = {"mic": tt.make_track(rng, rng.uniform(300, 600), 1, lang_of),
              "remote": tt.make_track(rng, rng.uniform(300, 600), 100_000, lang_of)}
    (tmp_path / "ref").mkdir()
    ref = run_nano_session(tmp_path / "ref", monkeypatch, tracks, 1, "ausgewogen")
    budget = [rng.randint(1, 6)]
    orig = ne.NanoEngine._run_rows
    kills = 0

    def rows(self: ne.NanoEngine, audios: list, language: str | None) -> Any:
        budget[0] -= 1
        if budget[0] < 0:
            raise Killed()
        return orig(self, audios, language)

    monkeypatch.setattr(ne.NanoEngine, "_run_rows", rows)
    ck = tmp_path / "ckpt"
    while True:
        try:
            res = run_nano_session(tmp_path, monkeypatch, tracks, 1, "ausgewogen", checkpoint=ck)
            break
        except Killed:
            kills += 1
            budget[0] = rng.randint(1, 6) if kills < 3 else 10 ** 9
    assert kills >= 1
    for name, (_s, truth, _c) in tracks.items():
        tt.assert_exact(tt._words(res["asr"][name]), truth)
        assert tt._words(res["asr"][name]) == tt._words(ref["asr"][name])
    assert not ck.exists()


def test_checkpoint_of_another_engine_is_never_mixed_in():
    from callrec.asr import session as ses

    base = {"tracks": {}, "model": "m", "decoding": {}, "options": {}, "language": {}}
    assert ses.signature(base) == ses.signature({**base, "engine": "whisper"})  # unchanged for 0.4.4 checkpoints
    assert ses.signature(base) != ses.signature({**base, "engine": "nano", "engine_spec": {"model_dir": "x"}})


# -- implausible output and failures: EngineFailed (-> Whisper in the parent) ---------------------------------
@pytest.mark.parametrize("opts, why", [({"silent": True}, "kein einziges Wort"),
                                       ({"drop_timestamps": True}, "ohne Zeitstempel"),
                                       ({"fail": RuntimeError("bad allocation")}, "Fehler im Modell")])
def test_implausible_or_failing_nano_raises_engine_failed(tmp_path: Path, monkeypatch, opts: dict, why: str):
    pytest.importorskip("faster_whisper")
    rng = random.Random(5)
    lang_of: dict[int, str] = {}
    tracks = {"mic": tt.make_track(rng, 200, 1, lang_of), "remote": tt.make_track(rng, 200, 100_000, lang_of)}
    with pytest.raises(engines.EngineFailed, match=why):
        run_nano_session(tmp_path, monkeypatch, tracks, 1, "ausgewogen", factory=nano_factory(**opts))
    assert not (tmp_path / "asr_mic.json").exists()


def test_session_main_reports_engine_failed_and_exits_5(tmp_path: Path, monkeypatch, capsys):
    from callrec.asr import worker

    def boom(job: dict, gate: Any = None) -> dict:
        raise engines.EngineFailed("Spur mic: kein einziges Wort bei 120 s Sprache")

    monkeypatch.setattr(worker, "run_session", boom)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"lanes": 1, "no_control": True, "engine": "nano"}), encoding="utf-8")
    assert worker.session_main(str(job), str(tmp_path / "out.json")) == worker.ENGINE_FAILED_EXIT
    assert "ENGINEFAILED Spur mic: kein einziges Wort" in capsys.readouterr().out


def test_load_failure_is_engine_failed(tmp_path: Path):
    with pytest.raises(engines.EngineFailed, match="Modell nicht gefunden|nicht ladbar"):
        ne.load(str(tmp_path), 2)


def test_check_track_rules():
    w = [{"start": 0.0, "end": 0.5, "text": " a"}]
    assert engines.check_track("mic", 10.0, []) == ""  # too little speech to judge
    assert "kein einziges Wort" in engines.check_track("mic", 60.0, [])
    assert "unplausibel" in engines.check_track("mic", 120.0, [{"text": "a", "words": w * 10}])
    assert engines.check_track("mic", 60.0, [{"text": "a", "words": w * 100}]) == ""
    assert "ohne Zeitstempel" in engines.check_track("mic", 0, [{"text": "a", "words": [{"text": "a"}]}])
    assert "ungültig" in engines.check_track("mic", 0, [{"text": "a", "words": [{"start": 2, "end": 1}]}])
    assert "ohne Zeitstempel" in engines.check_track("mic", 60.0, [{"text": "a", "words": w * 100}], unaligned=10)
    assert "ohne Wort-Zeitstempel" in engines.check_track("mic", 0, [{"text": "x", "words": []}])


# -- the pure parts of the Nano engine --------------------------------------------------------------------------
def test_plan_clips_groups_whole_chunks_and_keeps_long_chunks_alone():
    c = [{"start": 0, "end": 10 * SR}, {"start": 20 * SR, "end": 35 * SR}, {"start": 40 * SR, "end": 50 * SR},
         {"start": 60 * SR, "end": 110 * SR}, {"start": 120 * SR, "end": 121 * SR}]
    clips = ne.plan_clips(c)
    lengths = [(e - s) / SR for s, e in clips]
    assert clips[0] == (0, 25 * SR)  # 10 s + 15 s; the next 10 s would pass 30 s
    assert lengths == [25.0, 10.0, 50.0, 1.0]
    assert sum(lengths) == sum((x["end"] - x["start"]) / SR for x in c)  # nothing lost, nothing twice
    assert all(a[1] == b[0] for a, b in zip(clips, clips[1:], strict=False))
    assert ne.plan_clips([]) == []


def test_timed_words_interpolates_what_could_not_be_aligned():
    aligned = {"chunks": [{"text": "Hallo,", "timestamp": (0.5, 0.9)}, {"text": "Welt", "timestamp": (1.5, 2.0)}],
               "unaligned_words": [{"text": "liebe", "index": 1}]}
    words, missing = ne.timed_words(aligned, 10.0, 3.0)
    assert missing == 1
    assert [w["text"] for w in words] == [" Hallo,", " liebe", " Welt"]
    assert words[1]["start"] == pytest.approx(10.9) and words[1]["end"] == pytest.approx(11.5)
    assert words[1]["probability"] == 0.0 and words[0]["start"] == pytest.approx(10.5)


def test_words_to_segments_splits_at_pauses_and_sentence_ends():
    ws = [{"text": f" w{i}" + ("." if i == 4 else ""), "start": i * 0.4, "end": i * 0.4 + 0.3} for i in range(8)]
    ws += [{"text": " later", "start": 10.0, "end": 10.4}]
    segs = ne.words_to_segments(ws)
    assert [len(s.words) for s in segs] == [5, 3, 1]
    assert segs[0].text == "w0 w1 w2 w3 w4." and segs[0].compression_ratio > 0
    assert segs[-1].start == 10.0


def test_model_language_mapping():
    assert ne.model_language("de") == "de" and ne.model_language("EN") == "en"
    assert ne.model_language("tr") is None and ne.model_language(None) is None and ne.model_language("") is None


def test_whisper_result_keeps_its_engine_and_old_results_read():
    from callrec.models import AsrResult

    assert AsrResult.from_dict({"language": "de", "duration": 1, "segments": []}).engine == ""
    r = AsrResult.from_dict({"language": "de", "duration": 1, "segments": [
        {"start": 0, "end": 1, "text": "a", "words": [], "avg_logprob": None, "compression_ratio": None}],
        "engine": "nano"})
    assert r.engine == "nano" and r.segments[0].avg_logprob is None


# -- self-test ---------------------------------------------------------------------------------------------------
def _clip(path: Path, first_id: int, seconds: float = 8.0) -> Path:
    import soundfile as sf

    rng = random.Random(first_id)
    samples, _words, _chunks = tt.make_track(rng, seconds, first_id, {}, pauses=(0.1, 0.5))
    # the stand-in reads word ids from the samples: keep them exactly (float WAV)
    sf.write(str(path), samples, SR, subtype="FLOAT")
    return path


def test_selftest_passes_with_a_working_engine(tmp_path: Path):
    clips = [{"name": "de_de-1", "path": str(_clip(tmp_path / "de.wav", 1)), "language": "de"},
             {"name": "en_us-1", "path": str(_clip(tmp_path / "en.wav", 500)), "language": "en"}]
    ref = [f"w{wid}" for wid, _s, _e in tt._runs(ne.read_clip(clips[0]["path"]))]
    res = ne.selftest({"model_dir": "m", "threads": 2, "clips": clips}, loader=fake_loader(),
                      inference_mode=contextlib.nullcontext, references={"de_de-1": ref})
    assert res["ok"], res["checks"]
    names = [c["name"] for c in res["checks"]]
    assert "de_de-1: stimmt mit Whisper überein" in names and "en_us-1: Vergleich mit Whisper" in names
    assert any(n.startswith("Ablauf wie in der App") for n in names) and res["rtf"] is not None


@pytest.mark.parametrize("opts, failing", [({"drop_timestamps": True}, "jedes Wort mit Zeitstempel"),
                                           ({"silent": True}, "Wörter erkannt")])
def test_selftest_fails_visibly_on_a_wrong_assumption(tmp_path: Path, opts: dict, failing: str):
    clips = [{"name": "de_de-1", "path": str(_clip(tmp_path / "de.wav", 1)), "language": "de"}]
    res = ne.selftest({"model_dir": "m", "clips": clips}, loader=fake_loader(**opts),
                      inference_mode=contextlib.nullcontext)
    assert not res["ok"]
    assert any(c["name"].endswith(failing) and not c["ok"] for c in res["checks"])


def test_selftest_with_whisper_that_disagrees_fails(tmp_path: Path):
    clips = [{"name": "de_de-1", "path": str(_clip(tmp_path / "de.wav", 1)), "language": "de"}]
    res = ne.selftest({"model_dir": "m", "clips": clips}, loader=fake_loader(), inference_mode=contextlib.nullcontext,
                      references={"de_de-1": ["ganz", "andere", "wörter"] * 10})
    assert not res["ok"] and any("Whisper" in c["name"] and not c["ok"] for c in res["checks"])


def test_selftest_worker_writes_its_result(tmp_path: Path):
    from callrec.asr import worker

    clip = _clip(tmp_path / "de.wav", 1)
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"model_dir": "m", "clips": [{"name": "de_de-1", "path": str(clip),
                                                             "language": "de"}],
                               "whisper": {"model": "large-v3-turbo"}}), encoding="utf-8")

    class W:
        def __init__(self, *a: Any, **k: Any) -> None:
            assert k["local_files_only"] is True  # never a download for the comparison

        def transcribe(self, audio: Any, **k: Any) -> Any:
            words = [f"w{wid}" for wid, _s, _e in tt._runs(audio)]
            return iter([SimpleNamespace(text=" ".join(words))]), None

    # Whisper's words in a process of their own, then Nano with them in the job
    assert worker.nano_references_main(str(job), str(tmp_path / "refs.json"), model_factory=W) == 0
    refs = json.loads((tmp_path / "refs.json").read_text(encoding="utf-8"))
    assert refs["de_de-1"]
    job.write_text(json.dumps({**json.loads(job.read_text(encoding="utf-8")), "references": refs}), encoding="utf-8")
    rc = worker.nano_selftest_main(str(job), str(tmp_path / "out.json"), loader=fake_loader(),
                                   inference_mode=contextlib.nullcontext)
    res = json.loads((tmp_path / "out.json").read_text(encoding="utf-8"))
    assert rc == 0 and res["ok"]
    assert any(c["name"] == "de_de-1: stimmt mit Whisper überein" and c["ok"] for c in res["checks"])

    def missing(*a: Any, **k: Any) -> Any:
        raise FileNotFoundError("not downloaded")

    assert worker.nano_references_main(str(job), str(tmp_path / "r2.json"), model_factory=missing) == 7

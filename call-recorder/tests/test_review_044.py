"""Review of 0.4.4 (load during calls): regression tests for the defects found.

* a Teams that keeps the microphone open must not hold back the processing for good;
* "Trotzdem jetzt verarbeiten" outside a call must not carry over into the next call;
* a failed call-detection probe must not drop the "call active" signal at once;
* the route guard: a call that moves between two endpoints that are both already there is followed in
  about the time of 0.4.3 (silence tightens the interval at once; a move being confirmed is read fast);
* worker priority / efficiency mode reaches the real interpreter behind the venv launcher;
* cheap steps (render, summary) are not held back during a call;
* a transcription ended at random points and resumed from its checkpoint is word for word the same.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from callrec import throttle as th
from callrec.power import PowerState
from callrec.speakers import threads

NOTEBOOK = PowerState(on_battery=False, saver=False, percent=90)


@pytest.fixture(autouse=True)
def _clean_flags():
    threads.set_recording_active(False)
    threads.set_call_active(False)
    th.set_override(False)
    yield
    threads._clock = __import__("time").monotonic
    threads.set_recording_active(False)
    threads.set_call_active(False)
    th.set_override(False)


# -- priority 1: nothing waits for good ------------------------------------------------------------------------
def test_a_call_signal_that_never_ends_pauses_at_most_two_hours_then_gentle():
    t = [1000.0]
    threads._clock = lambda: t[0]
    threads.set_call_active(True)  # Teams keeps an active microphone session (meeting window left open)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    t[0] += th.CALL_PAUSE_MAX_S - 1
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    t[0] += 2
    cur = th.current("auto", NOTEBOOK)
    assert cur.action == th.GENTLE and not cur.paused and cur.reason == th.LONG_CALL_REASON
    # a recording (a real call) pauses again, and its end starts the count anew
    threads.set_recording_active(True)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    t[0] += 5 * 3600
    assert th.current("auto", NOTEBOOK).action == th.PAUSE  # a recording is never capped
    threads.set_recording_active(False)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE
    # an explicit "pause" is a choice: capped as well (the queue must never wait forever), "gentle" stays
    t[0] += th.CALL_PAUSE_MAX_S
    assert th.current("pause", NOTEBOOK).action == th.GENTLE


def test_the_override_outside_a_call_does_not_carry_over_into_the_next_call():
    th.set_override(True)  # a stale button / tray entry right after the call ended
    assert not th.override_active()
    threads.set_call_active(True)
    assert th.current("auto", NOTEBOOK).action == th.PAUSE


def test_a_failed_detection_probe_keeps_the_call_signal_for_a_few_rounds():
    from callrec import detection as det

    flags: list[bool] = []
    cfg = SimpleNamespace(detection=SimpleNamespace(
        mode="audio", poll_interval_s=3.0, idle_interval_s=30.0, calendar_reminder=False, cooldown_minutes=10,
        teams_processes=["ms-teams.exe"], enabled=True))
    svc = det.DetectionService(cfg, SimpleNamespace(is_recording=False), lambda p: None,
                               family=lambda names: {1: "ms-teams.exe"}, set_call_active=flags.append,
                               thread_context=lambda: __import__("contextlib").nullcontext())
    results = iter([True, None, None, None, None, False])
    svc._probe = lambda family: next(results)  # type: ignore[method-assign]
    svc.sleep_clock = SimpleNamespace(slept=lambda: 0.0)  # type: ignore[assignment]
    import callrec.detection as d2

    orig = d2.effective_mode
    d2.effective_mode = lambda c: "audio"  # type: ignore[assignment]
    try:
        for _ in range(6):
            svc.step()
    finally:
        d2.effective_mode = orig  # type: ignore[assignment]
    # active, three unknown rounds keep it (no call), the fourth unknown drops it, then a real "no"
    assert flags == [True, False, False]


# -- priority 3: the route guard -----------------------------------------------------------------------------
def test_a_call_moving_between_two_present_endpoints_is_followed_within_15_s():
    from tests import routesim as rs

    for seed in range(12):
        for kind in ("render", "both", "restart_move", "helper"):
            r = rs.moved(seed, kind, duration_s=1200)
            assert r.first_switch_after_move is not None and r.first_switch_after_move <= 15, (seed, kind, r)
            r = rs.moved(seed, kind, follow=False, duration_s=1200)
            assert r.first_alert_after_move is not None and r.first_alert_after_move <= 15, (seed, kind, r)
        r = rs.moved(seed, "restart", duration_s=1200)
        assert r.false_switches == 0 and not r.alerts


def test_silence_tightens_the_probe_interval_without_waiting_for_the_next_read():
    from callrec.config import AudioConfig
    from tests import routesim as rs

    world = rs.World(random.Random(1), [rs.SHOKZ], [rs.SHOKZ, rs.SPK], rs.SHOKZ, rs.SHOKZ)
    rs._base_sessions(world)
    ctl = rs.Ctl(rs.SHOKZ, rs.SHOKZ)
    clock = [0.0]
    runner = rs._runner(ctl, world, AudioConfig(), clock)
    reads: list[float] = []
    topology = world.topology
    world.topology = lambda: reads.append(clock[0]) or topology()  # type: ignore[method-assign]
    runner.probe = world.topology
    for sec in range(200):  # both tracks talk: the interval backs off to the stable 10 s
        clock[0] = ctl.t = float(sec)
        ctl.last_loud = {"mic": float(sec), "remote": float(sec)}
        runner.step()
    assert runner.interval_s == 10.0
    last = reads[-1]
    # the remote side goes silent right after a read: the next full read follows within about 7 s, not 10
    for sec in range(int(last) + 1, int(last) + 12):
        clock[0] = ctl.t = float(sec)
        ctl.last_loud["mic"] = float(sec)
        runner.step()
    after = [t for t in reads if t > last]
    # remote loud last at 199: read at most 5 s (onset) + 2 s later - before the stable read at last + 10
    assert after and after[0] <= 199 + 7 and after[0] < last + 10, (last, after)


# -- priority 4: efficiency mode on the real interpreter --------------------------------------------------------
def test_efficiency_mode_is_applied_to_the_worker_and_its_child_processes(monkeypatch):
    seen: list[tuple[int, bool]] = []
    monkeypatch.setattr(th, "_set_one", lambda pid, on: seen.append((pid, on)) or True)
    monkeypatch.setattr(th, "_descendants", lambda pid: [pid + 1])  # venv launcher -> real python.exe
    assert th.set_efficiency(100, True)
    assert seen == [(100, True), (101, True)]
    seen.clear()
    assert th.set_efficiency(100, False)
    assert seen == [(100, False), (101, False)]


def test_power_throttling_struct_values():
    assert th.power_throttling_struct(True) == (1, 1, 1)
    assert th.power_throttling_struct(False) == (1, 1, 0)  # explicitly NOT throttled (HighQoS)


# -- the cheap steps are not held back ---------------------------------------------------------------------------
def test_render_and_a_cloud_summary_do_not_wait_for_the_call_to_end():
    from callrec import pipeline

    def steps(provider: str) -> tuple[str, ...]:
        p = pipeline.Pipeline.__new__(pipeline.Pipeline)
        p.cfg = SimpleNamespace(summary=SimpleNamespace(provider=provider))
        return p.paused_steps()

    assert "render" not in steps("anthropic") and "summarize" not in steps("anthropic")
    assert "summarize" in steps("ollama") and "summarize" in steps("openai")  # a local model computes here
    assert {"transcribe", "diarize"} <= set(steps("anthropic"))


# -- priority 2: ended at random points, resumed from the checkpoint, word for word ------------------------------
class Killed(Exception):
    pass


def _run_with_kills(tmp_path: Path, monkeypatch, tracks: dict[str, tuple], lanes: int, profile: str,
                    rng: random.Random, language: dict | None = None, max_kills: int = 4) -> tuple[dict, int]:
    """Run the session; end it at random points (after a random number of decoded segments, anywhere: in
    the language detection, between pieces, mid-piece, mid-window) and start it again until it finishes."""
    from callrec.asr import session as ses
    from tests import test_session_truth as tt

    orig_piece = ses.transcribe_piece
    orig_detect = ses.detect_windows
    kills = 0
    budget = [rng.randint(0, 40)]

    def tick() -> None:
        budget[0] -= 1
        if budget[0] < 0:
            raise Killed()

    def piece(*a: Any, **k: Any) -> Any:
        between = a[7] if len(a) > 7 else k.pop("between", lambda: None)
        a = a[:7]

        def b() -> None:
            tick()
            between()

        return orig_piece(*a, between=b, **k)

    def detect(*a: Any, **k: Any) -> Any:
        tick()
        return orig_detect(*a, **k)

    monkeypatch.setattr(ses, "transcribe_piece", piece)
    monkeypatch.setattr(ses, "detect_windows", detect)
    from callrec.asr import worker

    real_run = worker.run_session

    def run_session(job: dict, **kw: Any) -> dict:
        job["checkpoint"] = str(tmp_path / "ckpt")
        return real_run(job, **kw)

    monkeypatch.setattr(worker, "run_session", run_session)
    while True:
        try:
            res = tt.run_truth_session(tmp_path, monkeypatch, tracks, lanes, profile, language=language)
            return res, kills
        except Killed:
            kills += 1
            budget[0] = rng.randint(0, 60) if kills < max_kills else 10 ** 9


@pytest.mark.parametrize("seed", range(10))
def test_resumed_transcription_is_word_for_word_the_uninterrupted_one(tmp_path: Path, monkeypatch, seed: int):
    pytest.importorskip("faster_whisper")
    from callrec.asr import profiles as prof
    from tests import test_session_truth as tt

    rng = random.Random(1000 + seed)
    lanes = 1 + seed % 3
    profile = prof.PROFILE_NAMES[seed % 3]
    batched = prof.PROFILES[profile].batched
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    mic = tt.make_track(rng, rng.uniform(200, 700), 1, lang_of, max_chunk_s=30.0 if batched else None)
    remote = tt.make_track(rng, rng.uniform(200, 700), 100_000, lang_of, monologue=seed % 4 == 0,
                           max_chunk_s=30.0 if batched else None)
    tracks = {"mic": mic, "remote": remote}
    language = {"mode": "auto", "candidates": ["de", "en"], "windows": 4} if seed % 2 else None
    (tmp_path / "ref").mkdir()
    ref = tt.run_truth_session(tmp_path / "ref", monkeypatch, tracks, lanes, profile, language=language)
    with monkeypatch.context() as m:
        res, kills = _run_with_kills(tmp_path, m, tracks, lanes, profile, rng, language)
    assert kills >= 1
    for name, (_samples, truth, _chunks) in tracks.items():
        out = tt._words(res["asr"][name])
        tt.assert_exact(out, truth)
        assert out == tt._words(ref["asr"][name])
        assert res["asr"][name]["duration"] == ref["asr"][name]["duration"]
    assert res["language_detection"].get("tracks") == ref["language_detection"].get("tracks")
    assert not (tmp_path / "ckpt").exists()


def test_a_damaged_or_foreign_checkpoint_is_never_used(tmp_path: Path, monkeypatch):
    pytest.importorskip("faster_whisper")
    from callrec.asr import session as ses
    from tests import test_session_truth as tt

    rng = random.Random(7)
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    tracks = {"mic": tt.make_track(rng, 400, 1, lang_of), "remote": tt.make_track(rng, 400, 100_000, lang_of)}
    (tmp_path / "ref").mkdir()
    ref = tt.run_truth_session(tmp_path / "ref", monkeypatch, tracks, 2, "ausgewogen")
    # a checkpoint of other settings (another model): discarded, the result is the fresh one
    ck = tmp_path / "ckpt"
    ck.mkdir()
    (ck / "plan.json").write_text(json.dumps({"signature": "other", "chunks": {}, "durations": {}, "decision": {},
                                              "pieces": [["mic", 0, [{"start": 0, "end": 16000}]]]}), encoding="utf-8")
    (ck / "piece_mic_0.json").write_text(json.dumps([{"start": 0, "end": 1, "text": "FREMD", "words": []}]),
                                         encoding="utf-8")
    from callrec.asr import worker

    real_run = worker.run_session
    monkeypatch.setattr(worker, "run_session", lambda job, **kw: real_run({**job, "checkpoint": str(ck)}, **kw))
    res = tt.run_truth_session(tmp_path, monkeypatch, tracks, 2, "ausgewogen")
    for name in tracks:
        assert tt._words(res["asr"][name]) == tt._words(ref["asr"][name])
    assert not ck.exists()
    # a half-written piece file (power loss) is transcribed again; a damaged plan starts afresh
    c = ses.Checkpoint(tmp_path / "c2", "s")
    c.save_plan({"mic": []}, {"mic": 1.0}, {}, [ses.Piece("mic", [{"start": 0, "end": 10}], 0)])
    (tmp_path / "c2" / "piece_mic_0.json").write_text("[{\"start\": 0, ", encoding="utf-8")
    plan = c.load()
    assert plan is not None and plan.remaining("mic")
    (tmp_path / "c2" / "plan.json").write_text("{", encoding="utf-8")
    assert c.load() is None


# -- the week: nothing stays unprocessed ---------------------------------------------------------------------------
def test_a_week_of_back_to_back_calls_leaves_nothing_unprocessed_even_with_a_stuck_call_signal():
    from tests import weeksim as ws

    for seed in range(3):
        r = ws.week(seed)
        assert not r["never"] and r["worst_delay_h"] < 72, r  # Friday's last calls: Monday morning
        r = ws.week(seed, lid_after_last_call=True)
        assert not r["never"] and not r["retention_risk"], r
        # Teams keeps the microphone open from Wednesday 14:00 to the end: up to 0.4.4 nothing after that
        # was ever processed (the queue waited for the end of a "call" that never came)
        r = ws.week(seed, stuck_from=2 * ws.DAY + 14 * 3600)
        assert not r["never"], r


# -- priority 5: a reloaded page is never left "hidden" ------------------------------------------------------------
def test_a_reloaded_main_page_gets_the_live_state_again(monkeypatch, tmp_path: Path):
    import threading

    from callrec.ui import webapp
    from callrec.ui.bridge import Bridge

    monkeypatch.setattr(webapp, "clear_start_marker", lambda: None)
    core = SimpleNamespace(events=SimpleNamespace(set_ready=lambda which: None), page_ready=threading.Event(),
                           page_hidden=False)
    b = Bridge(core)  # type: ignore[arg-type]
    b.page_visible(False)  # minimised, then the page watchdog reloads it
    assert core.page_hidden
    b.ready("main")  # the rest of ready() needs a full core: the error is returned, the flag is reset first
    assert core.page_hidden is False and core.page_ready.is_set()

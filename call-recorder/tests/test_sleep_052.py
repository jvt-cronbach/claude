"""0.5.2: a recording interrupted by a suspend of the PC ends at the suspend point (fake clocks).

0.5.1 log: the mic stopped delivering at 46 min, the PC slept 13357 s, on wake the recording was ended by
the maximum duration with 16166 s and the transcript said "Gegenseite fehlt von 00:46:16 bis 04:29:04"."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from callrec.audio.finalize import finalize_recording, truncate_wav
from callrec.controller import SLEEP, clip_route
from callrec.pipeline import missing_notes
from tests.test_controller import FakeUi, _controller, _decision


class Clocks:
    def __init__(self, ctl: Any) -> None:
        self.wall = ctl.clock()
        self.slept = 100.0  # cumulative seconds asleep since boot (GetTickCount64 - unbiased interrupt time)
        ctl.clock = lambda: self.wall
        ctl.sleep_reader = lambda: self.slept

    def run(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.slept += seconds


def _fake_result(ctl: Any, duration: float) -> None:
    rec = ctl.recorder
    real = rec.stop

    def stop() -> Any:
        res = real()
        res.duration_s = duration
        res.remote.inserted_silence_s = duration - 2776.0
        return res

    rec.stop = stop


def _start(tmp_path: Path) -> tuple[Any, Clocks]:
    ctl, _q = _controller(FakeUi(decision_factory=_decision), tmp_path)
    clocks = Clocks(ctl)
    assert ctl.start()
    return ctl, clocks


def test_tick_after_wake_ends_the_recording_at_the_suspend(tmp_path: Path):
    ctl, c = _start(tmp_path)
    rec = ctl.current
    for _ in range(3):
        c.run(2.0)
        ctl.tick()
    assert ctl.is_recording
    c.run(2770.0)  # 46 min of call ...
    ctl.tick()
    c.run(1.0)
    c.sleep(13357.0)  # ... then the lid closes
    _fake_result(ctl, 2777.0 + 13357.0)
    ctl.route_info = lambda session: {"missing": {"remote": [{"from_s": 2774.0, "to_s": 16134.0, "why": ""}],
                                                  "mic": [{"from_s": 100.0, "to_s": 110.0, "why": "Gerät"}]}}
    ctl.tick()
    assert not ctl.is_recording
    meta = rec.load_meta()["recording"]
    assert meta["stop"]["reason"] == SLEEP and meta["stop"]["by"] == "automatic"
    assert "Ruhezustand" in meta["stop"]["reason_text"]
    assert 2776.0 <= meta["cut_at_s"] <= 2778.5 and meta["duration_s"] == meta["cut_at_s"]
    assert meta["slept_s"] == 13357.0 and meta["recorded_s"] == 2777.0 + 13357.0
    assert meta["inserted_silence_s"]["remote"] < 5.0
    # the gap of the suspend is no "Gegenseite fehlt"; an earlier real gap stays
    notes = missing_notes(rec.load_meta())
    assert notes == ["Mikrofon fehlt von 00:01:40 bis 00:01:50 (Gerät)"]
    assert any("Ruhezustand" in m for _t, m in ctl.ui.notes)


def test_max_duration_firing_on_wake_is_recorded_as_sleep(tmp_path: Path):
    ctl, c = _start(tmp_path)
    rec = ctl.current
    c.run(600.0)
    ctl.tick()
    c.run(3.0)
    c.sleep(20000.0)
    c.run(1.0)  # awake again, the auto-stop thread is faster than the next health check
    _fake_result(ctl, 20604.0)
    ctl.stop("max_duration", session=ctl._session, by="automatic")
    meta = rec.load_meta()["recording"]
    assert meta["stop"]["reason"] == SLEEP and "Höchstdauer" in meta["stop"]["detail"]
    assert 600.0 <= meta["cut_at_s"] <= 605.0


def test_short_hiccup_and_normal_stop_change_nothing(tmp_path: Path):
    ctl, c = _start(tmp_path)
    rec = ctl.current
    c.run(30.0)
    ctl.tick()
    c.sleep(5.0)  # below the threshold: no suspend
    ctl.tick()
    assert ctl.is_recording
    c.run(30.0)
    ctl.stop()
    meta = rec.load_meta()["recording"]
    assert meta["stop"]["reason"] == "manual" and "cut_at_s" not in meta


def test_clip_route_drops_gaps_after_and_into_the_suspend():
    route = {"missing": {"remote": [{"from_s": 10.0, "to_s": 20.0}, {"from_s": 2760.0, "to_s": 16000.0},
                                    {"from_s": 3000.0, "to_s": 3100.0}],
                         "mic": [{"from_s": 1000.0, "to_s": 9000.0}]}}
    out = clip_route(route, 2776.0)
    assert out["missing"]["remote"] == [{"from_s": 10.0, "to_s": 20.0}]
    assert out["missing"]["mic"] == [{"from_s": 1000.0, "to_s": 2776.0}]  # a long real gap stays, cut at the end
    assert clip_route(route, None) is route


def _wav(path: Path, seconds: float, rate: int = 16000, channels: int = 1) -> None:
    data = (np.random.default_rng(1).standard_normal((int(seconds * rate), channels)) * 0.1).astype(np.float32)
    sf.write(str(path), data, rate, subtype="PCM_16")


def test_finalize_cuts_both_tracks_at_the_end_of_the_recording(tmp_path: Path):
    from callrec.audio.capture import MIC_PART, REMOTE_PART

    d = tmp_path / "rec" / "audio"
    d.mkdir(parents=True)
    _wav(d / MIC_PART, 12.0)
    _wav(d / REMOTE_PART, 12.0, 48000, 2)
    fa = finalize_recording(tmp_path / "rec", "flac", write_mix=False, max_duration_s=4.5)
    assert abs(sf.info(str(fa.mic)).duration - 4.5) < 0.01
    assert abs(sf.info(str(fa.remote)).duration - 4.5) < 0.01
    p = tmp_path / "x.wav"
    _wav(p, 2.0)
    assert truncate_wav(p, 5.0) is False and abs(sf.info(str(p)).duration - 2.0) < 0.01


def test_processing_times_use_a_clock_that_stops_while_asleep(monkeypatch):
    from callrec import proctimes

    t = [50.0]
    monkeypatch.setattr(proctimes, "_AWAKE", lambda: t[0])
    a = proctimes.awake_time()
    t[0] += 3.0
    assert proctimes.awake_time() - a == 3.0

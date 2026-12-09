"""Regression tests for the defects found in the review of 0.4.3 (device follower)."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest

from callrec.audio.capture import DeviceSpec, DualTrackRecorder
from callrec.audio.endpoints import SessionInfo, read_topology
from callrec.audio.routing import E_CAPTURE, E_RENDER
from tests import routesim as rs
from tests.test_audio import FakeBackend, _consent
from tests.test_routing_043 import (
    HPUSB,
    SHOKZ,
    SPK,
    WEBCAM,
    cid,
    guard_for,
    make_controller,
    obs,
    office,
    rid,
)


# ---------------------------------------------------------------------------
# 1. a failed or half-way read never moves the recording
# ---------------------------------------------------------------------------
class Api:
    """Core Audio shaped like the user's PC: Teams in a call on the headset, its screen share (loopback
    session) active on the speakers; ``fail`` makes one part of the read fail."""

    def __init__(self) -> None:
        self.fail: str = ""
        self.skipped: dict[int, int] = {}

    def list_endpoints(self, flow: int) -> list[Any]:
        if self.fail == f"list{flow}":
            raise OSError("EnumAudioEndpoints")
        names = [WEBCAM, SHOKZ] if flow == E_CAPTURE else [SHOKZ, SPK]
        self.skipped[flow] = 0
        if self.fail == f"skip{flow}":  # a device vanished while listed: skipped silently by CoreAudio
            names = [n for n in names if n != SHOKZ]
            self.skipped[flow] = 1
        return [rs.Ep(cid(n) if flow == E_CAPTURE else rid(n), n) for n in names]

    def default_id(self, flow: int, role: int) -> str:
        return cid(SHOKZ) if flow == E_CAPTURE else rid(SHOKZ)

    def sessions(self, endpoint_id: str, peaks: bool = False) -> list[SessionInfo]:
        if self.fail == endpoint_id:
            raise OSError("IAudioSessionManager2")
        if endpoint_id in (cid(SHOKZ), rid(SHOKZ)):
            return [SessionInfo(4711, 1, 0.0)]
        if endpoint_id == rid(SPK):
            return [SessionInfo(4711, 1, 0.0), SessionInfo(4711, 0)]
        return []

    def forget(self, endpoint_id: str) -> None:
        pass


@pytest.mark.parametrize("fail", ["list0", "list1", "skip0", "skip1", "{r-shokz}", "{c-shokz}"])
def test_failed_or_partial_reads_never_switch(fail: str) -> None:
    api = Api()
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    assert g.update(obs(2, read_topology(api, [], family={4711: "ms-teams.exe"}))) == []
    api.fail = fail
    for t in range(4, 40, 2):  # the same part fails in every round (before 0.4.3 review: switched after 4 s)
        topo = read_topology(api, [], family={4711: "ms-teams.exe"})
        assert not topo.complete
        assert g.update(obs(t, topo, remote_silent=t, mic_silent=t)) == [], (fail, t)
    assert g.alerts == {} and not g.info()["missing"]


def test_endpoint_missing_from_the_list_while_our_stream_runs_is_a_glitch() -> None:
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    w.teams(E_CAPTURE, WEBCAM, True)  # a second Teams window's pre-join preview
    w.teams(E_RENDER, SPK, True, 0.0)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    w.capture.remove(SHOKZ)
    w.render.remove(SHOKZ)
    for t in range(2, 30, 2):
        assert g.update(obs(t, w.topology())) == []  # streams alive (dead_s 0): nothing moves


# ---------------------------------------------------------------------------
# 2. the normal case: a Teams stream restart, ringtone/screen share elsewhere, presenting, pre-join
# ---------------------------------------------------------------------------
def test_teams_render_restart_with_a_screen_share_elsewhere_does_not_switch() -> None:
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SPK, True, 0.0)  # screen share with computer sound: loopback session on the speakers
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    # Teams' own render session on the headset is restarting (inactive) for two probes in a row
    w.teams(E_RENDER, SHOKZ, False)
    assert g.update(obs(2, w.topology())) == [] and g.update(obs(4, w.topology())) == []
    w.sessions = [s for s in w.sessions if not (s.endpoint == SHOKZ and s.flow == E_RENDER)]
    w.teams(E_RENDER, SHOKZ, True)
    assert g.update(obs(6, w.topology())) == [] and g.alerts == {}


def test_presenting_for_ten_minutes_is_not_a_missing_remote_side() -> None:
    """Teams renders on the recorded headset, the user talks, the remote side is silent for 10 min."""
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True, 0.0)
    w.teams(E_RENDER, SPK, False)
    w.teams(E_RENDER, SPK, False)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in range(0, 600, 2):
        assert g.update(obs(t, w.topology(), remote_silent=t, talk=25)) == []
    assert g.alerts == {} and not g.info()["missing"]


def test_ringtone_on_the_secondary_ringer_while_the_remote_is_silent_is_no_alarm() -> None:
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True, 0.0)
    w.teams(E_RENDER, SPK, True, 0.5)  # a second call rings on the speakers for 30 s
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in range(0, 60, 2):
        assert g.update(obs(t, w.topology(), remote_silent=30 + t)) == []
    assert g.alerts == {}


def test_second_teams_window_preview_while_muted_is_no_mic_alarm() -> None:
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    w.teams(E_CAPTURE, WEBCAM, True)  # pre-join screen of another meeting tests the webcam mic
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in range(0, 120, 2):
        assert g.update(obs(t, w.topology(), mic_silent=300 + t)) == []
    assert g.alerts == {}


def test_simulated_hour_long_calls_never_switch_or_warn() -> None:
    """The simulation harness (tests/routesim.py): randomised hour-long calls in the user's normal setup."""
    for seed in range(6):
        r = rs.normal_call(seed)
        assert r.false_switches == 0 and r.alerts == [], (seed, r.switches, r.alerts)


def test_simulated_incident_is_followed_within_seconds() -> None:
    for seed in range(5):
        r = rs.incident(seed)
        assert r.first_switch_after_move is not None and r.first_switch_after_move <= 4
        w = rs.incident(seed, follow=False)
        assert w.first_alert_after_move is not None and w.first_alert_after_move <= 4
        f = rs.incident(seed, switch_fails=True)
        assert f.first_alert_after_move is not None and f.first_alert_after_move <= 6


# ---------------------------------------------------------------------------
# 3. the switch must not damage the recording
# ---------------------------------------------------------------------------
class StartFails(FakeBackend):
    def open_stream(self, device, on_data, fpb):  # type: ignore[no-untyped-def]
        s = super().open_stream(device, on_data, fpb)
        if len(self.streams) > 2:
            def boom() -> None:
                raise OSError("AUDCLNT_E_DEVICE_IN_USE")
            s.start = boom  # type: ignore[method-assign]
        return s


def test_replace_stream_whose_start_fails_keeps_the_old_stream_running(tmp_path: Path) -> None:
    be = StartFails()
    mic, loop = be.resolve_devices("auto", "auto")
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: 0.0)
    r.start(_consent())
    with pytest.raises(OSError):
        r.replace_stream("remote", DeviceSpec("7", "X [Loopback]", 48000, 2, "loopback"))
    assert be.streams[1].active and r.loopback == loop and r._streams["remote"] is be.streams[1]
    r.stop()


def test_new_stream_feeds_nothing_until_the_old_one_is_stopped(tmp_path: Path) -> None:
    """Both streams run for a moment during a replacement: never two sources in one track."""
    seen: list[str] = []

    class Be(FakeBackend):
        def open_stream(self, device, on_data, fpb):  # type: ignore[no-untyped-def]
            s = super().open_stream(device, on_data, fpb)
            if len(self.streams) > 2:
                def start() -> None:
                    s.active = True
                    s.push(0.1, 1.0)  # delivers at once - the old stream is still running
                    seen.append("new started")
                s.start = start  # type: ignore[method-assign]
            return s

    be = Be()
    mic, loop = be.resolve_devices("auto", "auto")
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: 1.0)
    r.start(_consent())
    r.replace_stream("remote", DeviceSpec("7", "X [Loopback]", 44100, 2, "loopback"))
    w = r._writers["remote"]
    time.sleep(0.05)
    assert seen == ["new started"] and w.stats.chunks == 0  # the early chunk was dropped
    r.stop()


def test_reopen_after_stop_opens_nothing(tmp_path: Path) -> None:
    be = FakeBackend()
    mic, loop = be.resolve_devices("auto", "auto")
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: 0.0)
    r.start(_consent())
    r.suspend()
    r.stop()  # e.g. the Windows session ends while PortAudio is being re-initialised
    n = len(be.streams)
    assert set(r.reopen(be, {"mic": mic, "remote": loop})) == {"mic", "remote"}
    assert len(be.streams) == n and not any(s.active for s in be.streams)
    with pytest.raises(RuntimeError):
        r.replace_stream("mic", mic)


def test_tracks_without_any_stream_count_as_dead_but_not_while_switching(tmp_path: Path) -> None:
    clock = {"t": 0.0}
    be = FakeBackend()
    mic, loop = be.resolve_devices("auto", "auto")
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: clock["t"])
    r.start(_consent())
    r.suspend()
    clock["t"] = 5.0
    assert r.dead_durations() == {"mic": 0.0, "remote": 0.0}  # a re-initialisation is running
    assert r.reopen(be, {"mic": None, "remote": None}) == {"mic": "kein Gerät", "remote": "kein Gerät"}
    clock["t"] = 9.0
    assert r.dead_durations() == {"mic": 9.0, "remote": 9.0}  # (before: 3600, a fixed value)
    assert r.all_streams_dead_s() == 9.0  # (before: 0 - the device-lost stop never came)
    r.stop()


def test_controller_stop_during_reinit_does_not_leave_portaudio_open(tmp_path: Path, monkeypatch) -> None:
    from callrec.calendar.service import Suggestion

    w = rs_world_incident()
    ctl, log, runner, posted, _notes = make_controller(tmp_path, w, monkeypatch)
    assert ctl.start(Suggestion(None))
    real_factory = ctl.backend_factory

    def factory_with_stop() -> Any:
        # the Windows session ends while the new initialisation runs (stop on another thread)
        t = threading.Thread(target=lambda: ctl.stop("system_shutdown", by="system"))
        t.start()
        t.join()
        return real_factory()

    ctl.backend_factory = factory_with_stop
    ok, msg = ctl.switch_device("remote", rid(SHOKZ), SHOKZ)
    assert not ok and msg == "keine laufende Aufnahme"
    assert ctl.backend is None and not ctl.is_recording
    assert log.inits == log.terms  # every PortAudio initialisation was terminated
    assert not any(s.active for s in log.streams)


def rs_world_incident() -> Any:
    from tests.test_routing_043 import ARRAY, MAGIC_C, World

    w = World([WEBCAM, ARRAY, MAGIC_C], [SPK, HPUSB], MAGIC_C, SPK)
    w.teams(E_CAPTURE, MAGIC_C, True)
    w.teams(E_RENDER, SPK, True)
    w.capture.append(SHOKZ)  # connected after PortAudio's device list was read: needs a re-initialisation
    return w


def test_switch_with_a_closed_backend_reports_back_and_retries(tmp_path: Path, monkeypatch) -> None:
    """A re-initialisation that failed leaves a closed backend; the next switch must not raise (the guard
    would wait for it forever) but initialise again."""
    from callrec.calendar.service import Suggestion

    w = rs_world_incident()
    ctl, log, runner, posted, notes = make_controller(tmp_path, w, monkeypatch)
    assert ctl.start(Suggestion(None))
    w.render.append(SHOKZ)  # connected after the start: not in PortAudio's list
    real = ctl.backend_factory
    ctl.backend_factory = lambda: (_ for _ in ()).throw(OSError("Pa_Initialize failed"))
    ok, _msg = ctl.switch_device("remote", rid(SHOKZ), SHOKZ)
    assert not ok and ctl.recorder._streams == {}
    ctl.backend_factory = real
    ctl.backend.find_device = lambda *a: (_ for _ in ()).throw(OSError("PortAudio not initialized"))
    ok, _msg = ctl.switch_device("remote", rid(SHOKZ), SHOKZ)
    assert ok and set(ctl.recorder._streams) == {"mic", "remote"}
    ctl.stop()
    assert log.inits == log.terms


def test_route_runner_reports_a_raising_switch_so_the_guard_does_not_hang() -> None:
    from callrec.audio.routing import Switch
    from callrec.config import AudioConfig
    from callrec.routeguard import RouteRunner

    ctl = rs.Ctl(SHOKZ, SHOKZ)
    ctl.switch_device = lambda *a, **k: (_ for _ in ()).throw(OSError("boom"))  # type: ignore[method-assign]
    runner = RouteRunner(lambda: AudioConfig(), ctl, lambda fn: fn(), probe=None)
    runner.step()
    g = runner._guard
    assert g is not None
    sw = Switch("remote", rid(HPUSB), HPUSB, "x")
    g._pending["remote"] = sw.endpoint_id
    runner._do_switch(1, sw)
    assert not g.pending("remote") and g.events[-1]["action"] == "switch_failed"


# ---------------------------------------------------------------------------
# 4. writer: a resampled loopback with pauses keeps its clicks in place
# ---------------------------------------------------------------------------
def test_resampled_loopback_pauses_keep_the_timeline(tmp_path: Path) -> None:
    import numpy as np
    import soundfile as sf

    from callrec.audio.capture import TrackWriter

    dev = DeviceSpec("1", "Spk [Loopback]", 48000, 1, "loopback")
    head = DeviceSpec("2", "Headset [Loopback]", 16000, 1, "loopback")
    tw = TrackWriter(tmp_path / "r.wav", dev, 0.0)
    seg = object()
    for burst in range(10):  # a 0.3 s burst every 3 s, nothing in between (loopback during silence)
        start = 3.0 * burst + 1.0
        x = np.zeros(int(0.3 * 16000), dtype=np.int16)
        x[:40] = 20000  # a click at the start of each burst
        for k in range(0, x.size, 1024):
            ch = x[k:k + 1024]
            tw.process_chunk(ch.tobytes(), start + (k + ch.size) / 16000, head, seg)
    tw.finish(31.0)
    data, sr = sf.read(str(tmp_path / "r.wav"), dtype="int16")
    on = np.flatnonzero((data[1:] > 5000) & (data[:-1] <= 5000)) + 1
    assert on.size == 10
    assert np.abs(on / sr - (3.0 * np.arange(10) + 1.0)).max() < 0.003  # (before: up to 37 ms off)


def test_no_new_start_trigger_and_consent_untouched() -> None:
    import subprocess

    root = Path(__file__).resolve().parents[1]
    try:
        out = subprocess.run(["git", "diff", "--stat", "a48c979", "--", "src/callrec/consent.py"], cwd=root,
                             capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("git not available")
    if out.returncode != 0:
        pytest.skip("release commit not available")
    assert out.stdout.strip() == ""




# ---------------------------------------------------------------------------
# 5. "aus der Mikrofonspur rekonstruieren" never marks a finished recording as failed
# ---------------------------------------------------------------------------
def test_failed_reconstruction_keeps_the_recordings_processing_state(tmp_path: Path) -> None:
    from callrec.config import Config
    from callrec.pipeline import STEP_PRESETS, Components, Pipeline
    from callrec.speakers.profiles import PlainFilePersistence, ProfileStore
    from tests.test_pipeline import FakeTranscriber
    from tests.test_routing_043 import _silent_remote_recording

    rec = _silent_remote_recording(tmp_path, 1)
    rec.update_meta(["processing", "status"], "done")
    (rec.folder / "transcript.md").write_text("# Transkript\n", encoding="utf-8")
    comps = Components(transcriber_factory=FakeTranscriber, diarizer_factory=None, embedder_factory=None,
                       profiles=ProfileStore(PlainFilePersistence(tmp_path / "vp.json")), summarizer_factory=None,
                       audio_loader=lambda p, r: (None, 16000))
    with pytest.raises(RuntimeError):  # speaker separation switched off
        Pipeline(Config(), comps).run(rec, STEP_PRESETS["reconstruct"])
    proc = rec.load_meta()["processing"]
    assert proc["status"] == "done" and proc["reconstruction"]["status"] == "failed"  # (before: "error: …")
    assert (rec.folder / "transcript.md").read_text(encoding="utf-8") == "# Transkript\n"

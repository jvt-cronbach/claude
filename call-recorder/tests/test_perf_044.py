"""0.4.4: load during calls - processing pauses, cheaper probes, paced UI, ``callrec perf``.

Each test pins one budget or one rule of the fix (see README "Last während eines Calls")."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from callrec import throttle as th
from callrec.power import PowerState
from callrec.speakers import threads


@pytest.fixture(autouse=True)
def _clean_flags():
    threads.set_recording_active(False)
    threads.set_call_active(False)
    th.set_override(False)
    yield
    threads.set_recording_active(False)
    threads.set_call_active(False)
    th.set_override(False)


# -- the rule: pause on notebooks, gentle on desktops ---------------------------------------------------------
def test_auto_pauses_on_a_notebook_and_is_gentle_on_a_desktop():
    assert th.resolve("auto", PowerState(on_battery=False, saver=False, percent=80))[0] == th.PAUSE  # on AC, battery
    assert th.resolve("auto", PowerState(on_battery=True, saver=False, percent=40))[0] == th.PAUSE
    assert th.resolve("auto", PowerState())[0] == th.GENTLE  # no battery = desktop
    for m in ("pause", "gentle", "reduce"):
        assert th.resolve(m, PowerState())[0] == m


def test_throttle_follows_recording_and_call_signals_and_the_override_ends_with_the_call(monkeypatch):
    monkeypatch.setattr(th, "_power", lambda: PowerState(on_battery=False, percent=90))
    assert th.current("auto").action == th.FULL
    threads.set_recording_active(True)
    t = th.current("auto")
    assert t.action == th.PAUSE and t.reason == "Aufnahme läuft" and t.text() == th.PAUSED_TEXT
    th.set_override(True)  # "Trotzdem jetzt verarbeiten"
    assert th.current("auto").action == th.FULL and th.current("auto").override
    threads.set_recording_active(False)  # call over: the override is gone
    assert not th.override_active()
    threads.set_call_active(True)  # the next call (detected, not recorded) pauses again
    assert th.current("auto").action == th.PAUSE and th.current("auto").reason == "Teams-Anruf läuft"


def test_auto_threads_count_a_call_without_recording_too():
    threads.set_call_active(True)
    assert threads.auto_threads(8) == 3  # up to 0.4.3: 7 threads during an unrecorded call
    threads.set_call_active(False)
    assert threads.auto_threads(8) == 7


def test_controller_stop_that_raises_never_leaves_processing_paused(tmp_path: Path):
    from callrec.controller import Controller

    class Rec:
        is_recording = True
        mic = loopback = type("D", (), {"to_dict": lambda self: {}})()

        def stop(self):
            raise RuntimeError("stream hängt")

    c = Controller.__new__(Controller)
    c._lock = threading.RLock()
    c.recorder, c.current, c.backend = Rec(), object(), None
    c._session, c._stopping, c._event_end, c._stopped_at = 1, 0, None, 0.0
    threads.set_recording_active(True)
    with pytest.raises(RuntimeError):
        c.stop()
    assert not threads.recording_active()


# -- config: "reduce" was the template default -------------------------------------------------------------------
def test_old_template_default_reduce_becomes_auto_but_a_saved_choice_stays(tmp_path: Path, monkeypatch):
    from callrec.config import Config, load_config, save_config

    p = tmp_path / "config.toml"
    p.write_text('[processing]\nduring_call = "reduce"\n', encoding="utf-8")
    assert load_config(p).processing.during_call == "auto"
    cfg = Config()
    cfg.processing.during_call = "reduce"
    save_config(cfg, p)  # saved by 0.4.4: carries unload_after_minutes -> a real choice
    assert load_config(p).processing.during_call == "reduce"
    assert Config().processing.during_call == "auto" and Config().processing.unload_after_minutes == 15.0


# -- workers: pause really stops the computation ---------------------------------------------------------------
def test_lane_gate_holds_a_lane_mid_piece_and_limits_detection_windows():
    from callrec.asr.session import LaneGate

    gate = LaneGate(2, 0)
    passed = []
    t = threading.Thread(target=lambda: (gate.hold(0), passed.append(1)), daemon=True)
    t.start()
    time.sleep(0.15)
    assert not passed  # paused between two decoded windows
    gate.set_active(1)
    t.join(2)
    assert passed
    # slot(): at most `active` detection windows at a time
    gate.set_active(1)
    running, peak = [0], [0]

    def work() -> None:
        with gate.slot():
            running[0] += 1
            peak[0] = max(peak[0], running[0])
            time.sleep(0.05)
            running[0] -= 1

    ts = [threading.Thread(target=work) for _ in range(4)]
    for x in ts:
        x.start()
    for x in ts:
        x.join(3)
    assert peak[0] == 1


def test_transcribe_piece_asks_between_windows():
    from callrec.asr.session import Piece, transcribe_piece

    class Seg:
        def __init__(self, s: float) -> None:
            self.start, self.end, self.text, self.words = s, s + 1, f" w{s}", []
            self.avg_logprob, self.compression_ratio, self.temperature = -0.1, 1.0, 0.0

    asked = []

    class Engine:
        def transcribe(self, audio, **kw):
            def gen():
                for i in range(3):
                    asked.append(f"decode{i}")
                    yield Seg(float(i))
            return gen(), None

    piece = Piece("mic", [{"start": 0, "end": 16000 * 4}])
    pytest.importorskip("faster_whisper")
    transcribe_piece(Engine(), np.zeros(16000 * 4, np.float32), piece, "de", {}, False,
                     between=lambda: asked.append("between"))
    assert asked == ["decode0", "between", "decode1", "between", "decode2", "between"]


def test_worker_throttle_pauses_lowers_priority_and_unloads_after_a_long_pause():
    t = [0.0]
    state = {"t": th.Throttle(th.FULL)}
    eff: list[tuple[int, bool]] = []
    sent: list[str] = []
    killed: list[bool] = []
    w = th.WorkerThrottle(lambda: "auto", lanes=2, busy_lanes=1, unload_after_s=600, set_eff=lambda p, on: eff.append((p, on)) or True,
                          clock=lambda: t[0], current_fn=lambda m: state["t"])
    w.sent = w.initial()
    assert w.sent == "LANES 2"
    assert w.step(7, lambda line: sent.append(line) or True, lambda: killed.append(True))
    state["t"] = th.Throttle(th.GENTLE, "Aufnahme läuft")
    w.step(7, lambda line: sent.append(line) or True, lambda: killed.append(True))
    state["t"] = th.Throttle(th.PAUSE, "Aufnahme läuft")
    for t[0] in (10.0, 300.0, 609.0):
        assert w.step(7, lambda line: sent.append(line) or True, lambda: killed.append(True))
    t[0] = 611.0
    assert not w.step(7, lambda line: sent.append(line) or True, lambda: killed.append(True))
    # (review: each change is applied once more on the next poll - the venv launcher's child starts late)
    assert sent == ["LANES 1", "LANES 0"] and eff == [(7, False), (7, True), (7, True)] and killed == [True] \
        and w.unloaded
    sp = th.WorkerThrottle(lambda: "pause", kind="pause", current_fn=lambda m: th.Throttle(th.PAUSE, "x"),
                           set_eff=lambda p, on: True)
    out: list[str] = []
    sp.step(1, lambda line: out.append(line) or True, lambda: None)
    assert out == ["PAUSE"]


def test_session_resumes_from_its_checkpoint_without_redoing_finished_pieces(tmp_path: Path, monkeypatch):
    pytest.importorskip("faster_whisper")
    from callrec.asr import language as lang
    from callrec.asr import worker
    from tests.test_speed import SR, StubWhisper, _chunks, _session_job

    audio = {"mic.flac": np.zeros(SR * 400, np.float32), "remote.flac": np.zeros(SR * 400, np.float32)}
    for name in audio:
        (tmp_path / name).write_bytes(b"x")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(worker, "_decode_track", lambda p: audio[p])
    vad_calls: list[int] = []
    monkeypatch.setattr(worker, "_vad_chunks", lambda x, vad: vad_calls.append(1) or _chunks((0, 100), (110, 220), (230, 390)))
    job = _session_job(tmp_path, {"mode": "forced", "decision": lang.forced("de", ["mic", "remote"])}, lanes=2)
    job["checkpoint"] = str(tmp_path / "ckpt")

    class Killed(Exception):
        pass

    done = []
    from callrec.asr import session as ses

    orig = ses.transcribe_piece

    lock = threading.Lock()

    def first_run(*a, **k):
        with lock:  # the worker is ended after two pieces (long pause during a call)
            if len(done) >= 2:
                raise Killed()
            done.append(a[2].track)
        return orig(*a, **k)

    monkeypatch.setattr(ses, "transcribe_piece", first_run)
    with pytest.raises(Killed):
        worker.run_session(job, model_factory=StubWhisper)
    saved = len(list((tmp_path / "ckpt").glob("piece_*.json")))
    assert saved == 2
    second: list[str] = []

    def second_run(*a, **k):
        second.append(a[2].track)
        return orig(*a, **k)

    monkeypatch.setattr(ses, "transcribe_piece", second_run)
    vad_calls.clear()
    res = worker.run_session(job, model_factory=StubWhisper)
    assert res["pieces"] == 4 and res["resumed_pieces"] == 2 and len(second) == 2 and not vad_calls
    assert not (tmp_path / "ckpt").exists()  # removed once both tracks are written
    mic = json.loads((tmp_path / "asr_mic.json").read_text(encoding="utf-8"))
    assert [s["start"] for s in mic["segments"]] == sorted(s["start"] for s in mic["segments"]) and mic["segments"]


FAKE_RESUMABLE = r'''
import json, sys, time, os
args = sys.argv[1:]
job = json.load(open(args[args.index("--session") + 1], encoding="utf-8"))
out = args[args.index("--out") + 1]
marker = os.path.join(os.path.dirname(out), "first_run_done")
if not os.path.exists(marker):
    open(marker, "w").close()
    for line in sys.stdin:  # paused for the call: waits until it is ended by the parent
        pass
    time.sleep(30)
for t, spec in job["tracks"].items():
    json.dump({"language": "de", "duration": 6.0, "model": job["model"], "device": job["device"], "compute_type": "int8",
               "segments": []}, open(spec["out"], "w", encoding="utf-8"))
json.dump({"language_detection": {}, "tracks": {}, "timing": {}, "decoding": job["decoding"], "pieces": 4,
           "resumed_pieces": 3, "checkpoint": job.get("checkpoint")}, open(out, "w", encoding="utf-8"))
'''


def test_transcription_paused_for_long_is_ended_and_continues_after_the_call(tmp_path: Path, monkeypatch):
    from callrec.asr import transcriber as trm
    from callrec.config import TranscriptionConfig

    monkeypatch.setattr(trm, "CONTROL_POLL_S", 0.05)
    script = tmp_path / "fake.py"
    script.write_text(FAKE_RESUMABLE, encoding="utf-8")
    t = trm.WhisperSubprocessTranscriber(TranscriptionConfig(device="cpu"), tmp_path / "models", [sys.executable, str(script)])
    started = time.monotonic()
    call_over = [False]

    def throttle_fn(mode: str) -> th.Throttle:
        if not call_over[0] and time.monotonic() - started > 1.5:
            call_over[0] = True
        return th.Throttle(th.FULL) if call_over[0] else th.Throttle(th.PAUSE, "Aufnahme läuft")

    msgs: list[str] = []
    tracks = {"mic": tmp_path / "mic.flac", "remote": tmp_path / "remote.flac"}
    res = t.transcribe_session(tracks, {k: tmp_path / f"asr_{k}.json" for k in tracks}, language={"mode": "forced"},
                               work_dir=tmp_path / "w", during_call="pause", unload_after_s=0.3, throttle_fn=throttle_fn,
                               progress=lambda f, m="": msgs.append(m))
    assert res.stats["unloaded_during_call"] == 1 and res.stats["resumed_pieces"] == 3
    assert any("Arbeitsspeicher freigegeben" in m for m in msgs)
    job = json.loads((tmp_path / "w" / "session_job.json").read_text(encoding="utf-8"))
    assert job["checkpoint"].endswith("asr_checkpoint")
    assert time.monotonic() - started < 20  # never waited for the 30-s sleep: the paused worker was ended


def test_speaker_worker_pauses_inside_the_separation(tmp_path: Path):
    import io

    from callrec.speakers import worker as sw

    sw.RUNNING.set()
    progress: list[str] = []

    class Diar:
        def diarize(self, samples, sr, cb):
            for i in range(5):
                cb(i / 5)
            return []

    audio = tmp_path / "remote.wav"
    import soundfile as sf

    sf.write(str(audio), (np.random.default_rng(0).standard_normal(16000) * 0.1).astype(np.float32), 16000)
    sw.RUNNING.clear()  # PAUSE from the parent
    th_ = threading.Thread(target=lambda: sw.run_job({"audio": str(audio), "out": str(tmp_path / "o.json")},
                                                     emit=progress.append, diarizer=Diar()), daemon=True)
    th_.start()
    time.sleep(0.3)
    assert progress == []  # nothing computed while paused
    sw.RUNNING.set()  # RESUME
    th_.join(5)
    assert progress and progress[-1] == "PROGRESS 1.0"
    # the control lines from the parent
    gone: list[bool] = []
    sw.watch_parent(io.StringIO("PAUSE\n"), on_gone=lambda: gone.append(sw.RUNNING.is_set())).join(2)
    assert gone == [True]  # parent gone: never left paused


def test_sequential_speaker_separation_runs_again_after_being_unloaded(tmp_path: Path, monkeypatch):
    from tests.test_speed import _rec, _session_pipeline

    calls: list[int] = []

    def worker(audio, n, work_dir, progress):
        calls.append(n)
        if len(calls) == 1:
            raise th.WorkerUnloaded("lange pausiert")
        return {"turns": [], "embeddings": {}, "model_id": "", "silent": True, "timing": {}}

    pipeline, _tr = _session_pipeline(tmp_path, worker)
    pipeline.cfg.processing.parallel_diarization = "off"
    rec = _rec(tmp_path)
    pipeline.run(rec, {"finalize", "transcribe", "diarize"}, lambda s, f, m: None)
    assert len(calls) == 2


# -- route guard and auto-stop: budgets per probe and per hour ---------------------------------------------------
def test_route_guard_budget_per_hour_in_a_normal_call():
    """Up to 0.4.3: 1800 full topology reads per hour (every 2 s). Now about a third, plus light reads
    (endpoint ids and defaults only, ~10 COM calls instead of ~270)."""
    from tests import routesim as rs

    for seed in range(3):
        r = rs.normal_call(seed, flaps=False, failures=False)
        assert r.probes <= 800 and r.light_probes <= 1800 and r.false_switches == 0, (seed, r.probes)
    r = rs.normal_call(3)  # with Bluetooth flaps and read failures: more, still well below
    # (review of 0.4.4: a remote side silent for 5 s is read every 2 s - a call that moves between two present
    # endpoints is followed in <= 12 s instead of up to 20 s - which costs some reads)
    assert r.probes <= 1100


def test_a_headset_connected_mid_call_is_still_followed_within_seconds():
    from tests import routesim as rs

    for seed in range(5):
        r = rs.incident(seed)
        assert r.first_switch_after_move is not None and r.first_switch_after_move <= 4, seed


def test_family_cache_lists_processes_rarely_and_again_for_a_new_teams_process():
    from callrec.audio.endpoints import FamilyCache

    t = [0.0]
    rows = [(10, 1, "ms-teams.exe"), (11, 10, "msedgewebview2.exe"), (20, 1, "explorer.exe")]
    fc = FamilyCache(rows=lambda: list(rows), clock=lambda: t[0])
    for sec in range(0, 3600, 2):  # a probe every 2 s for an hour, sessions of known processes
        t[0] = float(sec)
        assert set(fc.get(["ms-teams.exe"], [11, 20])) == {10, 11}
    assert fc.listings == 60  # once a minute (before: 1800 + 1200 listings per hour)
    rows.append((30, 10, "ms-teams.exe"))  # Teams starts a new process with a session
    t[0] += 11
    assert 30 in fc.get(["ms-teams.exe"], [30])


def test_topology_reads_endpoint_names_once():
    from callrec.audio import endpoints as ep
    from callrec.audio.registry import API_COUNTER

    class Dev:
        def __init__(self, i: int) -> None:
            self.i = i

        def GetId(self):  # noqa: N802
            return f"id{self.i}"

        def GetState(self):  # noqa: N802
            return 1

    class Coll:
        def GetCount(self):  # noqa: N802
            return 3

        def Item(self, i):  # noqa: N802
            return Dev(i)

    api = ep.CoreAudio.__new__(ep.CoreAudio)
    api._enum = type("E", (), {"EnumAudioEndpoints": lambda self, f, m: Coll()})()
    api._devices, api._managers, api._names, api.skipped = {}, {}, {}, {}
    names: list[int] = []
    api._name_of = lambda dev: names.append(dev.i) or f"Gerät {dev.i}"  # type: ignore[method-assign]
    API_COUNTER.reset()
    for _ in range(10):
        api.list_endpoints(0)
    assert len(names) == 3 and API_COUNTER.snapshot()["by_op"].get("FriendlyName") == 3


def test_autostop_uses_the_route_guards_topology_instead_of_probing_itself():
    from callrec.audio.routing import CallSession, Endpoint, Topology
    from callrec.autostop import AutoStopRunner
    from callrec.config import AutoStopConfig
    from callrec.routeguard import RouteRunner

    t = [0.0]

    class Ctl:
        is_recording = True
        session_id = 1
        recorder = None

        def elapsed(self):
            return t[0]

        def silence_durations(self):
            return {"mic": 0.0, "remote": 0.0}

        def current_event_end(self):
            return None

        def current_devices(self):
            return {}

        def stop(self, *a, **k):
            return None

    own: list[int] = []
    topo = Topology(endpoints={1: [Endpoint("cap", "Headset (BT)", 1)], 0: [Endpoint("ren", "Kopfhörer (BT)", 0)]},
                    defaults={1: "cap", 0: "ren"},
                    sessions=[CallSession(1, "cap", "Headset (BT)", "ms-teams.exe", 10, True, 0.1)])
    route = RouteRunner(lambda: __import__("callrec.config", fromlist=["AudioConfig"]).AudioConfig(), Ctl(),
                        lambda fn: fn(), probe=lambda: topo, clock=lambda: t[0])
    from callrec.autostop import ProbeResult

    a = AutoStopRunner(lambda: AutoStopConfig(), Ctl(), lambda fn: fn(), probe=lambda: own.append(1) or ProbeResult(None),
                       clock=lambda: t[0])
    a.route = route
    for sec in range(600):
        t[0] = float(sec)
        a.step()
        a.step_route()
    assert len(own) == a.own_probes <= 1 and a.shared_probes >= 190  # only before the first topology
    assert a._monitor.call_app_seen.startswith("ms-teams.exe")


# -- UI pacing -------------------------------------------------------------------------------------------------
def test_live_pacer_budget_events_per_second():
    from callrec.ui.webapp import LivePacer

    p = LivePacer()
    pushes = {"main": 0, "ind": 0}
    now, t_end = 0.0, 60.0
    while now < t_end:  # one minute of recording with the main window visible
        to_main, to_ind = p.due(now, True, True, True)
        pushes["main"] += to_main
        pushes["ind"] += to_ind
        now += p.next_ms(True, True) / 1000
    assert 230 <= pushes["main"] <= 245 and 58 <= pushes["ind"] <= 61  # 4 Hz / 1 Hz (before: 4 Hz to both + 1 Hz poll)
    p2 = LivePacer()
    now, n = 0.0, 0
    while now < 60:  # main window minimised/hidden, indicator shown
        to_main, to_ind = p2.due(now, True, False, True)
        n += to_main
        now += p2.next_ms(True, False) / 1000
    assert n == 0 and p2.next_ms(True, False) == 1000
    assert p2.indicator_changed(True, False) and not p2.indicator_changed(True, False)  # Win32 calls only on change
    assert p2.indicator_changed(True, True)


def test_css_has_no_endless_animation_in_the_recording_state():
    css = (Path(__file__).resolve().parents[1] / "src" / "callrec" / "ui" / "web" / "app.css").read_text(encoding="utf-8")
    rec_dot = next(line for line in css.splitlines() if line.startswith(".rec-dot"))
    meter = next(line for line in css.splitlines() if line.startswith(".meter .lv i"))
    assert "animation" not in rec_dot and "transition" not in meter and "scaleX" in meter
    assert "prefers-reduced-motion" in css and "doc-hidden" in css


# -- capture path ------------------------------------------------------------------------------------------------
def test_capture_path_costs_seconds_per_recorded_hour(tmp_path: Path):
    """Measured: ~10 CPU-s per recorded hour for both tracks at 48 kHz stereo (0.3 % of one core);
    with a 16-kHz Bluetooth source resampled by soxr less. Budget with ample headroom for slow CI."""
    from callrec.audio.capture import DeviceSpec, TrackWriter

    mic = DeviceSpec("1", "Mic", 48000, 2, "mic")
    rem = DeviceSpec("2", "Spk", 48000, 2, "loopback")
    bt = DeviceSpec("3", "BT", 16000, 1, "loopback")
    wm, wr = TrackWriter(tmp_path / "m.wav", mic, 0.0), TrackWriter(tmp_path / "r.wav", rem, 0.0)
    rng = np.random.default_rng(0)
    bm = (rng.standard_normal(2048 * 2) * 3000).astype("<i2").tobytes()
    bb = (rng.standard_normal(2048 // 3) * 3000).astype("<i2").tobytes()
    seg, t, dt, minutes = object(), 0.0, 2048 / 48000, 3
    c0 = time.process_time()
    while t < minutes * 60:
        t += dt
        wm.process_chunk(bm, t)
        wr.process_chunk(bb, t, bt, seg)
    wm.writer.close()
    wr.writer.close()
    per_hour = (time.process_time() - c0) * 60 / minutes
    assert per_hour < 90, per_hour


# -- callrec perf ------------------------------------------------------------------------------------------------
def test_perf_report_names_worker_threads_and_external_load():
    from callrec import perf

    procs_a = {100: perf.Proc(100, 1, "pythonw.exe", [], 10.0, 30), 101: perf.Proc(101, 100, "python.exe", [], 5.0, 14),
               102: perf.Proc(102, 100, "msedgewebview2.exe", [], 2.0, 20), 200: perf.Proc(200, 1, "ms-teams.exe", [], 50.0, 80)}
    cmd = {100: ["pythonw.exe", "-m", "callrec", "tray"], 101: ["python.exe", "-m", "callrec.asr.worker", "--session", "j"],
           102: ["msedgewebview2.exe", "--type=renderer"]}

    def snap_b(worker_s: float, teams_s: float) -> dict[int, Any]:
        b = {k: perf.Proc(v.pid, v.ppid, v.name, [], v.cpu_s, v.threads) for k, v in procs_a.items()}
        b[100].cpu_s += 0.6
        b[101].cpu_s += worker_s
        b[102].cpu_s += 0.3
        b[200].cpu_s += teams_s
        return b

    clock = iter([0.0, 60.0])
    seq = iter([procs_a, snap_b(300.0, 30.0)])
    rep = perf.measure(60, snapshot=lambda: next(seq), cmdline=lambda pid: cmd.get(pid, []), sleep=lambda s: None,
                       clock=lambda: next(clock), status=lambda: {"pid": 100, "throttle": {"action": "reduce", "reason": "Aufnahme läuft"}},
                       power=PowerState(on_battery=True, percent=50))
    assert [p["label"] for p in rep["ours"]][:1] == ["Transkriptions-Arbeitsprozess"]
    assert rep["verdict"].startswith("Hauptlast: Transkriptions-Arbeitsprozess mit 14 Threads (500 %")
    assert "Anhalten" in rep["verdict"]
    text = perf.format_report(rep)
    assert "Oberfläche (WebView2, Seite)" in text and "CallRecorder (App)" in text and "Akkubetrieb" in text
    clock = iter([0.0, 60.0])
    seq = iter([procs_a, snap_b(0.0, 51.0)])
    rep = perf.measure(60, snapshot=lambda: next(seq), cmdline=lambda pid: cmd.get(pid, []), sleep=lambda s: None,
                       clock=lambda: next(clock), status=lambda: {"pid": 100}, power=PowerState())
    assert rep["verdict"].startswith("CallRecorder verursacht wenig Last") and "ms-teams.exe" in rep["verdict"]


def test_perf_measures_a_real_busy_worker_process():
    """Real psutil, real processes: a child of this process whose command line is that of a worker."""
    pytest.importorskip("psutil")
    from callrec import perf

    code = "import sys, time\nend = time.time() + 3\nwhile time.time() < end:\n    pass\n"
    child = subprocess.Popen([sys.executable, "-c", code, "callrec.asr.worker"])  # noqa: S603
    try:
        time.sleep(0.2)
        rep = perf.measure(1.5, app_pid=os.getpid(), power=PowerState(), status=lambda: {})
    finally:
        child.kill()
        child.wait()
    worker = next(p for p in rep["ours"] if p["pid"] == child.pid)
    assert worker["label"] == "Transkriptions-Arbeitsprozess" and worker["cpu_pct"] > 40
    assert rep["self_cpu_s"] < 1.0  # the measurement itself is cheap


def test_cli_has_perf_command():
    from callrec.cli import build_parser

    args = build_parser().parse_args(["perf", "--seconds", "30"])
    assert args.func.__name__ == "cmd_perf" and args.seconds == 30.0

"""Regression tests for defects found in the independent review of 0.4.2 (before its release)."""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path
from typing import Any

import pytest

from callrec.audio.endpoints import SessionInfo
from callrec.config import Config
from tests.test_idle_audio import (  # noqa: F401 - fixtures
    COMM,
    FakeApi,
    clean_registry,
    fake_pyaudio,
    make_controller,
    make_service,
    tripwires,
)


# --- worker guard: a PC that slept must not make a healthy worker end itself ------------------------------
def test_worker_guard_survives_sleep_and_resume():
    from callrec.children import HEARTBEAT_ENV, PARENT_ENV, WorkerGuard

    t = [0.0]
    g = WorkerGuard({PARENT_ENV: "77", HEARTBEAT_ENV: "30"}, parent_alive=lambda pid: True, clock=lambda: t[0])
    g.heartbeats_expected()
    for _ in range(5):  # normal operation, heartbeats arrive
        t[0] += 10
        assert g.check() == ""
    g.beat()
    g.writing(True)  # mid-print when the lid was closed
    t[0] += 3 * 3600  # asleep for 3 h: time.monotonic (GetTickCount64 on 3.12) counts that
    assert g.check() == ""  # first check after waking: timers start over, no exit
    t[0] += 10
    assert g.check() == ""
    g.beat()  # the parent's PING right after waking
    g.writing(False)
    # a real "forgotten" worker is still detected afterwards (checks every 10 s, no beats)
    why = ""
    for _ in range(40):
        t[0] += 10
        why = g.check() or why
    assert "Lebenszeichen" in why


def test_worker_guard_still_ends_when_the_parent_is_gone_after_a_sleep():
    from callrec.children import HEARTBEAT_ENV, PARENT_ENV, WorkerGuard

    t = [0.0]
    g = WorkerGuard({PARENT_ENV: "77", HEARTBEAT_ENV: "30"}, parent_alive=lambda pid: False, clock=lambda: t[0])
    t[0] += 3600
    assert "Elternprozess" in g.check()


# --- the benchmark's speaker workers run outside the queue: never reaped as leftovers ----------------------
def test_benchmark_speaker_worker_is_marked_benchmark(monkeypatch, tmp_path: Path):
    from callrec import factory
    from callrec.speakers import worker

    seen: dict[str, Any] = {}

    def fake_run_in_child(job: Any, work_dir: Path, progress: Any = None, command_prefix: Any = None,
                          role: Any = None) -> dict[str, Any]:
        seen["role"] = role
        return {}

    monkeypatch.setattr(worker, "run_in_child", fake_run_in_child)
    monkeypatch.setattr(factory, "speaker_job", lambda cfg, audio, threads: {})
    factory.diarize_timer(Config())(tmp_path / "clip.wav", 2)
    assert seen["role"] == "benchmark"


def test_run_child_role_override_reaches_the_environment(tmp_path: Path):
    from callrec.asr.transcriber import run_child

    lines: list[str] = []
    code = "import os; print(os.environ.get('CALLREC_CHILD_ROLE'), flush=True)"
    rc = run_child([sys.executable, "-c", code, "callrec.speakers.worker"], tmp_path / "w.log", lines.append,
                   control=lambda proc: None, role="benchmark")
    assert rc == 0 and lines[0].strip() == "benchmark"


def test_reap_idle_spares_a_waited_benchmark_speaker_worker_and_keeps_no_command_line():
    import os

    from callrec import children
    from tests.test_idle_audio import _info

    me, now = os.getpid(), 10_000.0
    bench = _info(301, me, "benchmark", "callrec.speakers.worker", created=now - 600, install=children.install_root())
    stray = _info(302, me, created=now - 600, install=children.install_root())
    stray.cmdline = ["python", "-m", "callrec.asr.worker", "--session", "C:/Aufnahmen/2026-11-30 Vertrauliches Meeting/j.json"]
    reg = children.ChildRegistry()
    reg.add(types.SimpleNamespace(pid=301), "benchmark", ["x"])
    killed: list[int] = []
    out = children.reap_idle(True, registry=reg, now=now, lister=lambda: [bench, stray],
                             kill=lambda i: killed.append(i.pid))
    assert killed == [302]
    assert "Vertrauliches" not in " ".join(out + reg.reaped)  # audio-status.json holds no meeting titles


# --- detection: stopping in the middle of a call does not ask "Call erkannt" again -------------------------
def test_no_new_reminder_after_stopping_a_recording_mid_call(tripwires):  # noqa: F811 - fixture imported above
    from tests.test_idle_audio import Ctl

    ctl = Ctl(is_recording=True)
    api = FakeApi(sessions={COMM: [SessionInfo(4800, 1)]})
    svc, clock, prompts = make_service(Config(), family=lambda names: {4800: "ms-teams.exe"}, api=lambda: api, ctl=ctl)
    clock.t += 3600  # long after any earlier prompt (cooldown over)
    for _ in range(80):  # a 20 min recording started by hand (no reminder before)
        clock.t += svc.step()
    ctl.is_recording = False  # the user stops; the Teams call goes on
    for _ in range(10):
        clock.t += svc.step()
    assert prompts == []
    # the call ends, a new one starts later: asked again
    api._sessions = {COMM: [SessionInfo(4800, 0)]}
    clock.t += svc.step()
    api._sessions = {COMM: [SessionInfo(4800, 1)]}
    clock.t += 3600
    for _ in range(3):
        clock.t += svc.step()
    assert len(prompts) == 1


def test_probe_error_mid_call_does_not_cause_a_second_reminder(tripwires):  # noqa: F811 - fixture imported above
    state = {"fail": False}

    class Flaky(FakeApi):
        def sessions(self, eid: str) -> list[SessionInfo]:
            if state["fail"]:
                raise OSError("AUDCLNT_E_DEVICE_INVALIDATED")
            return super().sessions(eid)

    svc, clock, prompts = make_service(Config(), family=lambda names: {4800: "ms-teams.exe"},
                                       api=lambda: Flaky(sessions={COMM: [SessionInfo(4800, 1)]}))
    for _ in range(3):
        clock.t += svc.step()
    assert len(prompts) == 1
    state["fail"] = True  # Bluetooth profile switch during the call
    clock.t += svc.step()
    state["fail"] = False
    clock.t += 3600  # even after the cooldown
    for _ in range(3):
        clock.t += svc.step()
    assert len(prompts) == 1


# --- recording start: a hanging probe of another thread does not block it --------------------------------
def test_recording_start_does_not_wait_forever_for_a_hanging_probe(monkeypatch, clean_registry):  # noqa: F811 - fixture imported above
    from callrec.audio import wasapi
    from callrec.audio.endpoints import PROBE_LOCK

    fake_pyaudio(monkeypatch)
    b = wasapi.WasapiBackend(["ms-teams.exe"])
    monkeypatch.setattr(b, "PROBE_WAIT_S", 0.2)
    monkeypatch.setattr(wasapi, "call_app_sessions", lambda *a, **k: pytest.fail("no scan without the lock"))
    assert PROBE_LOCK.acquire(timeout=1)
    try:
        t0 = time.monotonic()
        assert b._auto_name(wasapi.E_CAPTURE, "Headset (OpenRun Pro 2 by Shokz)") == "Headset (OpenRun Pro 2 by Shokz)"
        assert time.monotonic() - t0 < 2
    finally:
        PROBE_LOCK.release()
    assert PROBE_LOCK.acquire(timeout=0.5)  # and _auto_name released what it took
    PROBE_LOCK.release()
    b.close()


# --- PortAudio hygiene never closes the streams of a recording -------------------------------------------
def test_new_backend_never_closes_the_streams_of_a_running_recording(monkeypatch, clean_registry):  # noqa: F811 - fixture imported above
    from callrec.audio.capture import DeviceSpec
    from callrec.audio.wasapi import WasapiBackend

    log = fake_pyaudio(monkeypatch)
    rec_backend = WasapiBackend()
    s = rec_backend.open_stream(DeviceSpec("3", "Headset", 16000, 1, "mic"), lambda d, t: None, 1024)
    s.start()
    other = WasapiBackend()  # e.g. "Geräte prüfen" racing with a recording start
    assert s.is_active() and not rec_backend._closed and log.term == 0
    other.close()
    assert s.is_active()
    rec_backend.close()
    assert clean_registry.pa_active == 0 and clean_registry.live() == []


def test_audio_busy_while_a_stop_is_still_closing_the_devices(tmp_path: Path):
    from callrec.audio.registry import AudioRegistry, LeakWatchdog

    ctl, _fb = make_controller(tmp_path)
    assert ctl.start()
    reg = AudioRegistry()
    closed: list[str] = []
    reg.add("stream", "mic: Headset", lambda: closed.append("stream"))
    seen: dict[str, Any] = {}
    real_stop = ctl.recorder.stop

    def slow_stop() -> Any:  # writers draining, streams still open
        seen["busy"] = ctl.audio_busy
        seen["notice"] = LeakWatchdog(reg, grace_s=0).check(ctl.audio_busy, now=time.monotonic() + 999)
        return real_stop()

    ctl.recorder.stop = slow_stop  # type: ignore[union-attr,method-assign]
    ctl.stop()
    assert seen == {"busy": True, "notice": ""} and closed == []
    assert not ctl.audio_busy


def test_stream_stop_from_two_threads_closes_once(monkeypatch, clean_registry):  # noqa: F811 - fixture imported above
    from callrec.audio.capture import DeviceSpec
    from callrec.audio.wasapi import WasapiBackend

    fake_pyaudio(monkeypatch)
    b = WasapiBackend()
    s = b.open_stream(DeviceSpec("3", "Headset", 16000, 1, "mic"), lambda d, t: None, 1024)
    s.start()
    closes = {"n": 0}
    raw = s._stream
    orig = raw.close

    def counting_close() -> None:
        closes["n"] += 1
        time.sleep(0.01)
        orig()

    raw.close = counting_close
    ts = [threading.Thread(target=s.stop) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert closes["n"] == 1
    b.close()


def test_communications_default_falls_back_to_the_041_read(monkeypatch, clean_registry):  # noqa: F811 - fixture imported above
    """If the new slim Core Audio read fails on a real PC, the device is still the communications
    default (as in 0.4.1) - never PortAudio's console default (the internal microphone array)."""
    import contextlib

    from callrec.audio import endpoints, wasapi

    fake_pyaudio(monkeypatch)

    class Broken:
        def __init__(self) -> None:
            raise OSError("CoCreateInstance failed")

    monkeypatch.setattr(endpoints, "CoreAudio", Broken)
    monkeypatch.setattr(wasapi, "com_initialized", contextlib.nullcontext)
    monkeypatch.setattr(wasapi, "_legacy_default_endpoint_name",
                        lambda flow, role: ("Headset (OpenRun Pro 2 by Shokz)", COMM) if flow == wasapi.E_CAPTURE
                        else ("Kopfhörer (OpenRun Pro 2 by Shokz)", "{render}"))
    b = wasapi.WasapiBackend()  # no Teams processes configured: the default decides
    mic, loop = b.resolve_devices("auto", "auto")
    assert (mic.id, mic.endpoint_id, loop.id) == ("3", COMM, "9")
    b.close()

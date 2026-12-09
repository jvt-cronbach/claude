"""0.4.2: the idle app does not touch the audio stack - detection, PortAudio hygiene, workers.

The central proof (counter tests): the detection service reaches the Windows audio APIs only through
its ``api_factory`` (a :class:`callrec.audio.endpoints.CoreAudio` on Windows). Every call of the real
and of the fake API is counted in :data:`callrec.audio.registry.API_COUNTER`; the real libraries
(comtypes, pycaw, pyaudiowpatch) are replaced by trip-wire modules that record any use.
"""

from __future__ import annotations

import sys
import threading
import time
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from callrec.audio.endpoints import E_CAPTURE, E_COMMUNICATIONS, SessionInfo, call_app_family
from callrec.audio.registry import API_COUNTER, REGISTRY, AudioRegistry, LeakWatchdog
from callrec.config import Config, ConfigError, config_from_dict
from callrec.detection import DetectionService, RememberedEndpoints, SleepClock, effective_mode

COMM, INTERNAL, HEADSET2 = "{0.0.1.00000000}.{comm-headset}", "{0.0.1.00000000}.{internal-array}", "{bt-2}"


class Tripwire(types.ModuleType):
    """Stands in for comtypes / pycaw / pyaudiowpatch: any attribute access is recorded and fails."""

    touched: list[str] = []

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        Tripwire.touched.append(f"{self.__name__}.{name}")
        raise AssertionError(f"Audio-Bibliothek benutzt: {self.__name__}.{name}")


@pytest.fixture
def tripwires(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    Tripwire.touched = []
    for name in ("comtypes", "pycaw", "pycaw.pycaw", "pycaw.utils", "pyaudiowpatch"):
        monkeypatch.setitem(sys.modules, name, Tripwire(name))
    API_COUNTER.reset()
    return Tripwire.touched


class FakeApi:
    """Same interface as CoreAudio; counts like it."""

    instances: list[FakeApi] = []

    def __init__(self, default: str | None = COMM, sessions: dict[str, list[SessionInfo]] | None = None,
                 states: dict[str, int] | None = None) -> None:
        self.default = default
        self._sessions = sessions if sessions is not None else {}
        self.states = states or {}
        self.calls: list[tuple[str, str]] = []
        self.released = False
        FakeApi.instances.append(self)
        API_COUNTER.add("CoCreateInstance(MMDeviceEnumerator)")

    def default_id(self, flow: int, role: int) -> str | None:
        assert (flow, role) == (E_CAPTURE, E_COMMUNICATIONS), "only the communications capture default"
        self.calls.append(("default_id", ""))
        API_COUNTER.add("GetDefaultAudioEndpoint")
        return self.default

    def state(self, eid: str) -> int:
        self.calls.append(("state", eid))
        API_COUNTER.add("GetState", eid)
        return self.states.get(eid, 1)

    def friendly_name(self, eid: str) -> str:
        self.calls.append(("friendly_name", eid))
        API_COUNTER.add("FriendlyName", eid)
        return {COMM: "Headset (OpenRun Pro 2 by Shokz)", INTERNAL: "Mikrofonarray (AMD Audio Device)"}.get(eid, eid)

    def sessions(self, eid: str) -> list[SessionInfo]:
        self.calls.append(("sessions", eid))
        API_COUNTER.add("Sessions", eid)
        return list(self._sessions.get(eid, []))

    def list_endpoints(self, *a: Any) -> Any:  # pragma: no cover - must never be called by the detection
        raise AssertionError("the detection must not enumerate all endpoints")

    def forget(self, eid: str) -> None:
        self.calls.append(("forget", eid))

    def release(self) -> None:
        self.released = True


@dataclass
class Ctl:
    is_recording: bool = False
    calendar: Any = None
    prompts: int = 0

    def on_reminder(self, p: Any) -> None:
        self.prompts += 1


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def make_service(cfg: Config, *, family: Any = lambda names: {}, api: Any = None, ctl: Ctl | None = None,
                 remembered: RememberedEndpoints | None = None, sleep_reader: Any = None) -> tuple[DetectionService, Clock, list[Any]]:
    clock = Clock()
    prompts: list[Any] = []
    FakeApi.instances = []
    svc = DetectionService(cfg, ctl or Ctl(), prompts.append, api_factory=api or (lambda: FakeApi()), family=family,
                           thread_context=lambda: _nullctx(), clock=clock,
                           wall=lambda: datetime(2026, 11, 30, 9, 0, tzinfo=UTC) + timedelta(seconds=clock.t),
                           sleep_clock=SleepClock(sleep_reader or (lambda: 0.0)), remembered=remembered,
                           set_call_active=lambda a: None)
    return svc, clock, prompts


def _nullctx() -> Any:
    import contextlib

    return contextlib.nullcontext()


def run_for(svc: DetectionService, clock: Clock, seconds: float) -> list[float]:
    delays = []
    end = clock.t + seconds
    while clock.t < end:
        d = svc.step()
        delays.append(d)
        clock.t += d
    return delays


# ---------------------------------------------------------------------------
# counter tests: what the idle app touches
# ---------------------------------------------------------------------------
def test_idle_audio_mode_without_teams_makes_zero_audio_api_calls(tripwires: list[str]):
    """Mode "audio", no Teams process (the real process listing of this machine): one hour of idle
    rounds - no audio API call, no COM, no PortAudio, the API object is never even created."""
    cfg = Config()
    assert cfg.detection.mode == "audio" and cfg.detection.poll_interval_s == 15.0
    created = []
    svc, clock, _ = make_service(cfg, family=lambda names: call_app_family(["ms-teams.exe", "teams.exe"]),
                                 api=lambda: created.append(1))
    assert call_app_family(cfg.detection.teams_processes) == {}  # no Teams on the test machine
    delays = run_for(svc, clock, 3600)
    assert created == [] and API_COUNTER.total == 0 and tripwires == []
    assert set(delays) == {cfg.detection.idle_interval_s}  # back-off: only a process check every 60 s
    assert svc.stats.probes == 0 and svc.stats.process_checks == len(delays) == 60
    assert REGISTRY.pa_active == 0 and not REGISTRY.live()


@pytest.mark.parametrize("mode, enabled", [("calendar_only", True), ("off", True), ("audio", False)])
def test_calendar_only_and_off_make_zero_audio_api_calls_even_with_teams(tripwires: list[str], mode: str, enabled: bool):
    cfg = config_from_dict({"detection": {"mode": mode, "enabled": enabled}})
    teams = {4711: "ms-teams.exe"}
    checked = []
    svc, clock, _ = make_service(cfg, family=lambda names: checked.append(1) or teams)
    run_for(svc, clock, 3600)
    assert API_COUNTER.total == 0 and tripwires == [] and FakeApi.instances == []
    assert checked == []  # not even the process listing
    assert svc.stats.mode == effective_mode(cfg)


def test_with_teams_only_the_communications_endpoint_is_probed_at_the_interval(tripwires: list[str]):
    """Teams runs, no call: the session list of ONE endpoint (communications default) every 15 s;
    never the internal microphone array (console default), no enumeration of all endpoints, the
    friendly name read once."""
    cfg = Config()
    teams = {4711: "ms-teams.exe", 4800: "msedgewebview2.exe (gestartet von ms-teams.exe)"}
    api = FakeApi(sessions={COMM: [SessionInfo(4711, 0)], INTERNAL: [SessionInfo(4711, 1)]})
    svc, clock, prompts = make_service(cfg, family=lambda names: teams, api=lambda: api)
    delays = run_for(svc, clock, 600)
    sessions = [c for c in api.calls if c[0] == "sessions"]
    assert {c[1] for c in sessions} == {COMM}
    assert len(sessions) == len(delays) == 600 / 15
    assert set(delays) == {15.0}
    assert [c for c in api.calls if c[0] == "friendly_name"] == [("friendly_name", COMM)]
    counted = API_COUNTER.snapshot()
    assert set(counted["by_endpoint"]) == {COMM} and INTERNAL not in counted["by_endpoint"]
    assert counted["by_op"]["CoCreateInstance(MMDeviceEnumerator)"] == 1  # one enumerator, reused
    assert tripwires == [] and prompts == []
    assert svc.stats.probes == 40 and svc.stats.endpoints[0]["name"] == "Headset (OpenRun Pro 2 by Shokz)"


def test_teams_capturing_prompts_after_a_quick_confirmation(tripwires: list[str]):
    cfg = Config()
    api = FakeApi(sessions={COMM: [SessionInfo(4800, 1)]})
    suspected = []
    svc, clock, prompts = make_service(cfg, family=lambda names: {4800: "msedgewebview2.exe (gestartet von ms-teams.exe)"},
                                       api=lambda: api)
    svc.on_call_suspected = lambda: suspected.append(1)
    assert svc.step() == 3.0 and suspected == [1] and prompts == []  # first "active": confirm 3 s later
    clock.t += 3
    assert svc.step() == 15.0 and len(prompts) == 1 and prompts[0].reason == "teams"
    assert "msedgewebview2.exe" in svc.stats.last_result


def test_remembered_teams_endpoint_is_probed_only_while_active(tmp_path: Path, tripwires: list[str]):
    rem = RememberedEndpoints(tmp_path / "ep.json")
    rem.remember(HEADSET2, "Headset 2")
    rem.remember(COMM, "Headset")  # the same as the default: not probed twice
    api = FakeApi(states={HEADSET2: 1})
    svc, clock, _ = make_service(Config(), family=lambda names: {1: "ms-teams.exe"}, api=lambda: api, remembered=rem)
    svc.step()
    assert [c[1] for c in api.calls if c[0] == "sessions"] == [COMM, HEADSET2]
    api.states[HEADSET2] = 8  # unplugged: skipped
    api.calls.clear()
    clock.t += 15
    svc.step()
    assert [c[1] for c in api.calls if c[0] == "sessions"] == [COMM]
    assert rem.ids() == [COMM, HEADSET2]


def test_default_device_change_is_followed(tripwires: list[str]):
    api = FakeApi()
    svc, clock, _ = make_service(Config(), family=lambda names: {1: "ms-teams.exe"}, api=lambda: api)
    svc.step()
    api.default = HEADSET2
    clock.t += 15
    svc.step()
    assert ("forget", COMM) in api.calls and api.calls[-1] == ("sessions", HEADSET2)


def test_no_probe_while_recording_and_none_after_resume(tripwires: list[str]):
    ctl = Ctl(is_recording=True)
    slept = {"v": 0.0}
    svc, clock, _ = make_service(Config(), family=lambda names: {1: "ms-teams.exe"}, ctl=ctl,
                                 sleep_reader=lambda: slept["v"])
    run_for(svc, clock, 120)
    assert API_COUNTER.total == 0  # the auto-stop watches the recording's endpoint meanwhile
    ctl.is_recording = False
    svc.step()  # first probe
    n = API_COUNTER.total
    assert n > 0
    slept["v"] = 3600.0  # the PC slept an hour
    clock.t += 15
    assert svc.step() == pytest.approx(30.0)
    assert "Ruhezustand" in svc.stats.state and svc.stats.last_resume_at
    assert API_COUNTER.total == n  # nothing probed during the pause
    assert FakeApi.instances[0].released  # COM objects from before the sleep dropped
    clock.t += 30
    svc.step()
    assert API_COUNTER.total > n


def test_probe_errors_count_as_unknown_and_recreate_the_api(tripwires: list[str]):
    class Broken(FakeApi):
        def sessions(self, eid: str) -> list[SessionInfo]:
            raise OSError("-2147023728 Element nicht gefunden")

    svc, clock, prompts = make_service(Config(), family=lambda names: {1: "ms-teams.exe"}, api=lambda: Broken())
    svc.step()
    clock.t += 15
    svc.step()
    assert svc.stats.probe_errors == 2 and "Element" in svc.stats.last_error and len(FakeApi.instances) == 2
    assert prompts == []


def test_never_two_probes_at_the_same_time(tripwires: list[str]):
    from callrec.audio.endpoints import PROBE_LOCK

    svc, clock, _ = make_service(Config(), family=lambda names: {1: "ms-teams.exe"})
    with PROBE_LOCK:  # e.g. the diagnostics listing runs
        svc.step()
    assert API_COUNTER.total == 0 and FakeApi.instances == []


def test_detection_starts_and_stops_at_runtime(tripwires: list[str]):
    cfg = Config()
    svc, _clock, _ = make_service(cfg)
    svc.clock = time.monotonic
    try:
        svc.apply_config()
        assert svc.running
        cfg.detection.mode = "off"
        svc.apply_config()
        assert not svc.running and svc.stats.mode == "off"
        cfg.detection.mode = "calendar_only"
        svc.apply_config()
        assert svc.running
        cfg.detection.enabled = False
        svc.apply_config()
        assert not svc.running
    finally:
        svc.stop()
    assert API_COUNTER.total == 0 and tripwires == []


def test_apply_saved_config_restarts_the_detection(monkeypatch: pytest.MonkeyPatch):
    from callrec.ui import actions as actions_mod

    calls = []
    a = actions_mod.AppActions.__new__(actions_mod.AppActions)
    a.cfg, a.ui, a.on_config_changed = Config(), types.SimpleNamespace(notify=lambda *x: None, show_overlay=True), []
    a.controller = types.SimpleNamespace(calendar=types.SimpleNamespace(source=None))
    a.detection = types.SimpleNamespace(apply_config=lambda: calls.append(1))
    monkeypatch.setattr(actions_mod, "reload_config_in_place", lambda cfg: None)
    monkeypatch.setattr(actions_mod, "build_calendar_service", lambda cfg: types.SimpleNamespace(source=None))
    a.apply_saved_config()
    assert calls == [1]


def test_sleep_clock():
    v = {"x": 10.0}
    sc = SleepClock(lambda: v["x"])
    assert sc.slept() == 0.0
    v["x"] = 10.5  # tick jitter
    assert sc.slept() == 0.0
    v["x"] = 400.0
    assert sc.slept() == pytest.approx(389.5)
    assert SleepClock(lambda: 1 / 0).slept() == 0.0


def test_call_app_family_includes_helpers_of_teams_only():
    procs = [(10, 1, "ms-teams.exe"), (11, 10, "msedgewebview2.exe"), (12, 11, "msedgewebview2.exe"),
             (20, 1, "olk.exe"), (21, 20, "msedgewebview2.exe"), (30, 1, "python.exe")]
    fam = call_app_family(["ms-teams.exe"], procs)
    assert set(fam) == {10, 11, 12}
    assert fam[12] == "msedgewebview2.exe (gestartet von ms-teams.exe)"
    assert call_app_family([], procs) == {}


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------
def test_detection_config_mode_interval_and_migration(tmp_path: Path):
    from callrec.config import load_config

    cfg = Config()
    assert (cfg.detection.mode, cfg.detection.poll_interval_s, cfg.detection.idle_interval_s) == ("audio", 15.0, 60.0)
    with pytest.raises(ConfigError):
        config_from_dict({"detection": {"mode": "always"}})
    with pytest.raises(ConfigError):
        config_from_dict({"detection": {"poll_interval_s": 1.0}})
    p = tmp_path / "config.toml"
    p.write_text("[detection]\nenabled = true\npoll_interval_s = 3.0\n", encoding="utf-8")
    assert load_config(p).detection.poll_interval_s == 15.0  # the old template default
    p.write_text('[detection]\nmode = "audio"\npoll_interval_s = 7.0\n', encoding="utf-8")
    assert load_config(p).detection.poll_interval_s == 7.0  # a choice made with 0.4.2


# ---------------------------------------------------------------------------
# PortAudio hygiene
# ---------------------------------------------------------------------------
class FakeStream:
    def __init__(self, parent: Any, fail_close: bool = False) -> None:
        self.parent, self.fail_close, self.active, self.closed = parent, fail_close, False, False

    def start_stream(self) -> None:
        self.active = True

    def is_active(self) -> bool:
        return self.active

    def stop_stream(self) -> None:
        self.active = False

    def close(self) -> None:
        if self.fail_close:
            raise OSError("Unanticipated host error (Gerät entfernt)")
        self.closed = True
        self.parent._streams.discard(self)


def fake_pyaudio(monkeypatch: pytest.MonkeyPatch, fail_close: bool = False) -> types.SimpleNamespace:
    """pyaudiowpatch 0.2.12.9 shaped: PyAudio.terminate() closes its streams WITHOUT try, then pa.terminate()."""
    log = types.SimpleNamespace(init=0, term=0, threads=set(), concurrent=0, inside=0)

    class PyAudio:
        def __init__(self) -> None:
            log.inside += 1
            log.concurrent = max(log.concurrent, log.inside)
            time.sleep(0.01)
            log.init += 1
            log.inside -= 1
            self._streams: set[FakeStream] = set()

        def open(self, **kw: Any) -> FakeStream:
            s = FakeStream(self, fail_close)
            self._streams.add(s)
            return s

        def terminate(self) -> None:
            for s in self._streams.copy():
                s.close()  # raises -> pa.terminate() never reached (the library bug)
            self._streams = set()
            log.term += 1

        def get_device_info_generator_by_host_api(self, host_api_type: int) -> Any:
            return iter([{"index": 3, "name": "Headset (OpenRun Pro 2 by Shokz)", "defaultSampleRate": 16000,
                          "maxInputChannels": 1}])

        def get_loopback_device_info_generator(self) -> Any:
            return iter([{"index": 9, "name": "Kopfhörer (OpenRun Pro 2 by Shokz) [Loopback]",
                          "defaultSampleRate": 48000, "maxInputChannels": 2}])

    mod = types.ModuleType("pyaudiowpatch")
    mod.PyAudio = PyAudio  # type: ignore[attr-defined]
    mod.paWASAPI, mod.paInt16, mod.paContinue = 13, 8, 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", mod)
    from callrec.audio import wasapi

    monkeypatch.setattr(wasapi.sys, "platform", "win32")
    return log


@pytest.fixture
def clean_registry(monkeypatch: pytest.MonkeyPatch) -> AudioRegistry:
    from callrec.audio import registry, wasapi

    reg = AudioRegistry()
    monkeypatch.setattr(registry, "REGISTRY", reg)
    monkeypatch.setattr(wasapi, "REGISTRY", reg)
    return reg


def test_backend_close_reaches_pa_terminate_even_when_a_stream_close_raises(monkeypatch, clean_registry):
    from callrec.audio.capture import DeviceSpec
    from callrec.audio.wasapi import WasapiBackend

    log = fake_pyaudio(monkeypatch, fail_close=True)
    with WasapiBackend() as b:
        dev = DeviceSpec("3", "Headset", 16000, 1, "mic")
        s = b.open_stream(dev, lambda d, t: None, 1024)
        s.start()
        assert [r.kind for r in clean_registry.live()] == ["backend", "stream"]
        assert "test_idle_audio.py" in clean_registry.live()[0].site
    assert log.term == 1 and clean_registry.pa_active == 0 and clean_registry.live() == []
    b.close()  # idempotent
    assert log.term == 1


def test_portaudio_init_is_serialised_and_a_leftover_is_closed_before_a_new_one(monkeypatch, clean_registry):
    from callrec.audio.wasapi import WasapiBackend

    log = fake_pyaudio(monkeypatch)
    leftover = WasapiBackend()  # forgotten (e.g. an old error path)
    assert clean_registry.pa_active == 1
    fresh = WasapiBackend()  # a new start: device list must be current -> the leftover is terminated first
    assert clean_registry.pa_active == 1 and log.term == 1 and leftover._closed
    fresh.close()
    errors = []

    def make() -> None:
        try:
            WasapiBackend().close()
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=make) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and log.concurrent == 1 and clean_registry.pa_active == 0


def test_resolve_devices_maps_endpoint_names_and_records_probe_endpoints(monkeypatch, clean_registry):
    from callrec.audio import wasapi

    fake_pyaudio(monkeypatch)
    b = wasapi.WasapiBackend(["ms-teams.exe"])
    ep = {wasapi.E_CAPTURE: ({"Headset (OpenRun Pro 2 by Shokz)": COMM, "Mikrofonarray (AMD Audio Device)": INTERNAL},
                             "Headset (OpenRun Pro 2 by Shokz)"),
          wasapi.E_RENDER: ({"Kopfhörer (OpenRun Pro 2 by Shokz)": "{render}"}, "Kopfhörer (OpenRun Pro 2 by Shokz)")}
    monkeypatch.setattr(b, "_endpoints", lambda flow: ep[flow])
    monkeypatch.setattr(b, "_auto_name", lambda flow, d: d)
    mic, loop = b.resolve_devices("auto", "auto")
    assert (mic.id, mic.endpoint_id, loop.id, loop.endpoint_id) == ("3", COMM, "9", "{render}")
    assert b.probe_endpoints == [COMM]
    b.close()


def test_map_endpoint_exact_truncated_and_duplicates():
    from callrec.audio.capture import DeviceSpec
    from callrec.audio.devices import map_endpoint

    long = "Kopfhörer (" + "Sehr langer Gerätename eines Bluetooth-Headsets " * 3 + ")"
    trunc = long.encode()[:116].decode("utf-8", "ignore")
    devs = [DeviceSpec("1", "Mikrofon", 48000, 1, "mic"), DeviceSpec("2", "Mikrofon (USB Audio)", 48000, 1, "mic"),
            DeviceSpec("4", trunc + " [Loopback]", 48000, 2, "loopback"),
            DeviceSpec("7", "Headset (USB)", 16000, 1, "mic"), DeviceSpec("8", "Headset (USB)", 16000, 1, "mic")]
    assert map_endpoint(devs, "Mikrofon (USB Audio)")[0].id == "2"  # not the shorter "Mikrofon"
    assert map_endpoint(devs, long)[0].id == "4"
    found, note = map_endpoint(devs, "Headset (USB)", default_id="8")
    assert found.id == "8" and "2 Geräte" in note
    assert map_endpoint(devs, "")[0] is None


def test_leak_watchdog_closes_leftovers_once_and_names_the_creation_site():
    reg = AudioRegistry()
    closed = []
    rid = reg.add("backend", "PortAudio (WASAPI)", lambda: closed.append(1))
    wd = LeakWatchdog(reg, grace_s=120)
    now = time.monotonic()
    assert wd.check(busy=False, now=now + 10) == ""  # young: an explicit device check may run
    assert wd.check(busy=True, now=now + 500) == ""  # recording: legitimate
    text = wd.check(busy=False, now=now + 500)
    assert "geschlossen" in text and closed == [1] and reg.live() == []
    assert "test_idle_audio.py" in reg.forced[0]
    reg.add("stream", "mic", lambda: None)
    assert wd.check(busy=False, now=time.monotonic() + 500) == ""  # notified only once
    assert rid == 1


def make_controller(tmp_path: Path) -> tuple[Any, Any]:
    from tests.test_controller import FakeBackend, FakeUi, _controller, _decision

    ctl, _q = _controller(FakeUi(decision_factory=_decision), tmp_path)
    return ctl, FakeBackend


def test_controller_closes_the_backend_on_every_early_exit(tmp_path: Path, monkeypatch):
    from callrec import controller as controller_mod

    ctl, fb = make_controller(tmp_path)
    monkeypatch.setattr(controller_mod, "create_recording_folder", lambda *a: (_ for _ in ()).throw(OSError("voll")))
    with pytest.raises(OSError):
        ctl.start()
    assert len(fb.instances) == 1 and fb.instances[0].closed and not ctl.is_recording


def test_stop_closes_the_backend_even_when_stopping_raises(tmp_path: Path):
    ctl, fb = make_controller(tmp_path)
    assert ctl.start()

    def broken_stop() -> Any:
        raise RuntimeError("Gerät weg")

    ctl.recorder.stop = broken_stop  # type: ignore[union-attr,method-assign]
    with pytest.raises(RuntimeError):
        ctl.stop()
    assert fb.instances[0].closed


def test_device_lost_stops_cleanly(tmp_path: Path):
    ctl, fb = make_controller(tmp_path)
    assert ctl.start()
    rec = ctl.recorder
    assert rec is not None
    for s in rec._streams.values():
        s.active = False  # both devices gone (sleep, unplugged)
    clock = [rec.clock()]
    rec.clock = lambda: clock[0]
    ctl.tick()
    assert ctl.is_recording  # not at once
    clock[0] += 11
    ctl.tick()
    assert ctl.is_recording  # 0.4.3: time to follow the call app to another device first
    clock[0] += 20
    ctl.tick()
    assert not ctl.is_recording and fb.instances[0].closed
    assert any("automatisch beendet" in t and "Audiogeräte" in m for t, m in ctl.ui.notes)


# ---------------------------------------------------------------------------
# setup checklist without PortAudio
# ---------------------------------------------------------------------------
def test_setup_check_reads_names_only_unless_devices_are_checked(monkeypatch):
    from callrec import setupcheck

    cfg = Config()
    names = {"mic": "Headset (OpenRun Pro 2 by Shokz)", "out": "Kopfhörer (OpenRun Pro 2 by Shokz)",
             "mics": ["Headset (OpenRun Pro 2 by Shokz)", "Mikrofonarray (AMD Audio Device)"],
             "outs": ["Kopfhörer (OpenRun Pro 2 by Shokz)"]}
    item = setupcheck.check_audio_names(cfg, lambda: names)
    assert item.state == setupcheck.OK and "OpenRun" in item.detail and "Geräte prüfen" in item.detail
    assert ("Geräte prüfen", setupcheck.A_CHECK_DEVICES) in item.actions
    cfg.audio.mic_device = "USB-Mikrofon"
    assert setupcheck.check_audio_names(cfg, lambda: names).state == setupcheck.WARN
    resolver_used = []
    monkeypatch.setattr(setupcheck, "real_audio_resolver", lambda c: resolver_used.append(1))
    monkeypatch.setattr(setupcheck, "real_audio_names", lambda cfg=None: (lambda: names))
    items = setupcheck.run_all(Config(), resolve="real", selected=lambda: ("x", ""), find=lambda m: None,
                               key_present=lambda: False, signed_in=lambda: None, preview=None)
    assert items[0].state == setupcheck.OK and resolver_used == []  # no PortAudio at start/settings


# ---------------------------------------------------------------------------
# worker processes
# ---------------------------------------------------------------------------
def _info(pid: int, ppid: int, role: str = "transcription", module: str = "callrec.asr.worker", install: str = "/app",
          created: float = 0.0, exe: str = "/app/.venv/bin/python") -> Any:
    from callrec.children import INSTALL_ENV, PARENT_ENV, ROLE_ENV, ProcInfo

    env = {ROLE_ENV: role, PARENT_ENV: str(ppid), INSTALL_ENV: install} if install else {}
    return ProcInfo(pid, ppid, "python.exe", exe, [exe, "-m", module, "--session", "j.json"], env, created)


def test_reap_idle_ends_stragglers_but_not_legitimate_children(monkeypatch):
    import os

    from callrec import children

    me = os.getpid()
    now = 10_000.0
    kids = [_info(101, me, created=now - 600, install=children.install_root()),  # transcription, queue empty
            _info(102, me, "benchmark", created=now - 600, install=children.install_root()),  # waited for
            _info(103, me, "speakers", "callrec.speakers.worker", created=now - 5, install=children.install_root()),
            _info(104, me, "update", "x", created=now - 600, install=children.install_root()),
            _info(105, me, install="", created=now - 600)]  # not ours (no marker)
    kids[3].cmdline = ["python", "-I", "C:/Temp/callrec_update_x/callrec_update_helper.py", "plan.json"]
    reg = children.ChildRegistry()
    reg.add(types.SimpleNamespace(pid=102), "benchmark", ["x"])
    reg.add(types.SimpleNamespace(pid=101), "transcription", ["x"])
    killed: list[int] = []
    out = children.reap_idle(True, registry=reg, now=now, lister=lambda: kids, kill=lambda i: killed.append(i.pid))
    assert killed == [101] and "Transkription" in out[0]
    killed.clear()
    children.reap_idle(False, registry=reg, now=now, lister=lambda: kids, kill=lambda i: killed.append(i.pid))
    assert killed == []  # processing runs: the waited-for transcription is fine


def test_reap_orphans_only_this_installations_workers_without_parent():
    from callrec import children

    root = children.install_root()
    procs = [_info(201, 50, install=root, created=100, exe="/v/python"),  # parent gone -> orphan
             _info(202, 60, install=root, created=100, exe="/v/python"),  # parent alive (a console `callrec process`)
             _info(203, 50, install="/other/install", created=100, exe="/v/python"),  # another installation
             _info(204, 50, install=root, created=100, exe="/elsewhere/python"),  # another interpreter
             _info(205, 50, "update", install=root, created=100, exe="/v/python")]
    procs[4].cmdline = ["python", "-I", "callrec_update_helper.py"]
    unrelated = children.ProcInfo(206, 50, "python.exe", "/v/python", ["python", "-m", "callrec.asr.worker"], None, 1)
    killed: list[int] = []
    out = children.reap_orphans(lister=lambda: [*procs, unrelated], alive=lambda ppid, created: ppid == 60,
                                kill=lambda i: killed.append(i.pid), root=root, venv_dir="/v")
    assert killed == [201] and len(out) == 1


def test_worker_guard_ends_a_forgotten_worker():
    from callrec.children import HEARTBEAT_ENV, PARENT_ENV, WorkerGuard

    t = [0.0]
    alive = {"v": True}
    g = WorkerGuard({PARENT_ENV: "77", HEARTBEAT_ENV: "30"}, parent_alive=lambda pid: alive["v"], clock=lambda: t[0])
    assert g.reason() == ""
    t[0] = 10_000  # no heartbeats expected yet (the worker does not read stdin)
    assert g.reason() == ""
    g.heartbeats_expected()
    t[0] += 299
    assert g.reason() == ""
    t[0] += 2
    assert "Lebenszeichen" in g.reason()
    g.beat()
    g.expect_heartbeat = False  # e.g. the download worker: no stdin, only its output
    g.writing(True)
    t[0] += 601
    assert "liest" in g.reason()
    g.writing(False)
    g.beat()
    alive["v"] = False
    assert "Elternprozess" in g.reason()


def test_child_env_marks_role_parent_and_installation():
    import os

    from callrec import children

    env = children.child_env("transcription", {"PATH": "x"}, heartbeat=True)
    assert env[children.ROLE_ENV] == "transcription" and env[children.PARENT_ENV] == str(os.getpid())
    assert env[children.INSTALL_ENV] == children.install_root() and env[children.HEARTBEAT_ENV] == "30"
    assert children.role_for(["py", "-m", "callrec.asr.worker", "--benchmark", "j"]) == "benchmark"
    assert children.role_for(["py", "-m", "callrec.speakers.worker"]) == "speakers"


def test_run_child_registers_marks_and_pings(tmp_path: Path):
    from callrec import children
    from callrec.asr.transcriber import run_child

    seen = {}
    code = ("import os, sys, time; print(os.environ.get('CALLREC_CHILD_ROLE'), flush=True); "
            "line = sys.stdin.readline(); print('GOT', line.strip(), flush=True)")
    lines: list[str] = []

    def control(proc: Any) -> None:
        seen["registered"] = proc.pid in children.ACTIVE.pids()

    old = children.HEARTBEAT_S
    children.HEARTBEAT_S = 0.2
    try:
        rc = run_child([sys.executable, "-c", code, "callrec.asr.worker"], tmp_path / "w.log", lines.append, control=control)
    finally:
        children.HEARTBEAT_S = old
    assert rc == 0 and lines[0].strip() == "transcription"
    assert seen["registered"] and children.ACTIVE.pids() == set()


# ---------------------------------------------------------------------------
# housekeeping, diagnostics
# ---------------------------------------------------------------------------
def test_housekeeping_tick_and_status_lines(tmp_path: Path):
    from callrec import audiodiag
    from callrec.housekeeping import Housekeeping

    notes: list[tuple[str, str]] = []
    reaped: list[bool] = []
    queue = types.SimpleNamespace(snapshot=lambda: types.SimpleNamespace(current=None, pending=[]))
    ctl = types.SimpleNamespace(is_recording=False, audio_busy=False)
    svc, _clock, _ = make_service(Config())
    svc.step()
    hk = Housekeeping(ctl, queue, lambda t, m: notes.append((t, m)), svc, reap=lambda idle: reaped.append(idle) or [])
    for _ in range(4):
        hk.tick()
    assert reaped == [False, True]  # the empty queue must be seen twice in a row
    st = hk.status()
    text = "\n".join(audiodiag.status_lines(st))
    assert "nichts – kein PortAudio" in text and "Call-Erkennung: Audio" in text and "Arbeitsprozesse" in text
    from callrec.housekeeping import status_file

    assert status_file().exists()


def test_live_listing_marks_own_processes():
    import os

    from callrec import audiodiag

    class Lister(FakeApi):
        def default_id(self, flow: int, role: int) -> str | None:
            return COMM if flow == 1 and role == 2 else (INTERNAL if flow == 1 else None)

        def list_endpoints(self, flow: int, mask: int = 1) -> Any:
            from callrec.audio.endpoints import EndpointInfo

            if flow != 1:
                return []
            return [EndpointInfo(COMM, "Headset", 1, 1), EndpointInfo(INTERNAL, "Mikrofonarray", 1, 1)]

    api = Lister(sessions={COMM: [SessionInfo(os.getpid(), 1), SessionInfo(4711, 0)]})
    d = audiodiag.live_listing(api_factory=lambda: api)
    lines = "\n".join(audiodiag.listing_lines(d))
    assert "<< CallRecorder" in lines and "communications" in lines and "Mikrofonarray" in lines


def test_cli_audio_status(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    from callrec import cli
    from callrec.housekeeping import Housekeeping

    svc, _c, _ = make_service(Config())
    Housekeeping(types.SimpleNamespace(is_recording=False), None, lambda t, m: None, svc).write_status()
    assert cli.main(["audio-status"]) == 0
    out = capsys.readouterr().out
    assert "Was CallRecorder gerade hält" in out and "Gemerkte Teams-Geräte" in out


# ---------------------------------------------------------------------------
# web UI companion windows
# ---------------------------------------------------------------------------
def test_companion_windows_are_created_lazily_and_disposed():
    from callrec.ui.webui import WebWindows

    made: list[str] = []

    class Win:
        def __init__(self, name: str) -> None:
            self.name, self.destroyed, self.native = name, False, None

        def __getattr__(self, n: str) -> Any:
            return lambda *a, **k: None

        def destroy(self) -> None:
            self.destroyed = True

    t = [0.0]
    emitted: list[Any] = []
    ww = WebWindows(Win("main"), factory=lambda n: made.append(n) or Win(n), emit=lambda *a, **k: emitted.append((a, k)),
                    clock=lambda: t[0])
    assert ww.indicator is None and ww.toast is None and made == []  # nothing at the start
    ww.precreate()  # call suspected
    assert made == ["toast", "indicator"]
    ww.set_indicator(True)
    assert ww.indicator_shown and made == ["toast", "indicator"]
    t[0] = 1000
    assert ww.dispose_idle() == ["toast"]  # the shown indicator stays
    ww.set_indicator(False)
    assert (("visible", {"on": False}), {"target": "indicator"}) in emitted  # the page stops polling
    t[0] = 1000 + ww.DISPOSE_AFTER_S + 1
    assert ww.dispose_idle() == ["indicator"] and ww.indicator is None
    ww.show_toast({})
    assert made[-1] == "toast" and ww.toast_shown


# ---------------------------------------------------------------------------
# Tk event list
# ---------------------------------------------------------------------------
def test_event_lines_and_filter():
    from callrec.models import Person
    from callrec.ui.viewmodel import event_lines, filter_indices
    from tests.conftest import BERLIN
    from tests.web_fixtures import many_events

    now = datetime(2026, 11, 30, 12, 0, tzinfo=BERLIN)
    evs = many_events(now, [Person("Olga Organisatorin", "o@x.de")])
    items = [event_lines(e, now) for e in evs]
    assert len(items) == 25 and all(e.subject in a for e, (a, _b) in zip(evs, items, strict=True))
    assert "abgesagt" in items[3][1] and items[24][0].startswith("ganztägig") and "vorbei" in items[0][1]
    assert max(len(e.subject) for e in evs) == 120
    assert filter_indices(items, "daten") and len(filter_indices(items, "")) == 25


def test_tk_event_list_lists_all_wraps_filters_and_picks():
    tk = pytest.importorskip("tkinter")
    from callrec.models import Person
    from callrec.ui.eventpicker import EventList, open_popup
    from callrec.ui.viewmodel import event_lines
    from tests.conftest import BERLIN
    from tests.web_fixtures import many_events

    try:
        root = tk.Tk()
    except tk.TclError:
        pytest.skip("keine Anzeige")
    try:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=BERLIN)
        items = [event_lines(e, now) for e in many_events(now, [Person("Olga Organisatorin", "o@x.de")])]
        picked: list[int] = []
        lst = EventList(root, items, 2, picked.append, width=520, height=300)
        lst.pack()
        root.update()
        assert len(lst.visible) == 25 and lst.entry is not None  # all events, filter field with many
        assert all(int(l1.cget("wraplength")) > 0 for _f, l1, _l2 in lst.rows.values())  # wrapped, not clipped
        lst.move(100)
        root.update()
        assert lst.active == 24
        top, bottom = lst.canvas.yview()
        assert bottom == pytest.approx(1.0)  # the last one is scrolled into view
        lst.query.set("daten")
        root.update()
        assert 0 < len(lst.visible) < 25
        lst.pick()
        assert picked == [lst.visible[0]]
        anchor = tk.Entry(root)
        anchor.pack()
        root.update()
        got: list[int] = []
        pop = open_popup(anchor, items, 0, got.append)
        root.update()
        assert pop.winfo_width() >= 300 and pop.winfo_rootx() >= 0
        pop.destroy()
    finally:
        root.destroy()


def test_autostop_probes_only_the_recordings_endpoint(monkeypatch: pytest.MonkeyPatch):
    """During a recording: the recording's endpoint every round; a full scan only while Teams was not
    seen there (at most every 30 s); an endpoint found that way is added and remembered."""
    from callrec import autostop
    from callrec.audio import endpoints, wasapi

    api = FakeApi(sessions={COMM: [SessionInfo(4711, 0)]})
    monkeypatch.setattr(endpoints, "CoreAudio", lambda: api)
    monkeypatch.setattr(endpoints, "FAMILY", endpoints.FamilyCache(rows=lambda: [(4711, 1, "ms-teams.exe")]))
    scans: list[int] = []
    other = wasapi.CallAppSession("Headset 2", "ms-teams.exe", 4711, True, HEADSET2)
    monkeypatch.setattr(wasapi, "call_app_sessions", lambda flow, names, errors=None: scans.append(1) or [other])
    t = [0.0]
    targets = [COMM]
    remembered: list[str] = []
    probe = autostop.WindowsProbe(lambda: ["ms-teams.exe"], lambda: list(targets), targets.append,
                                  lambda eid, name: remembered.append(eid), clock=lambda: t[0])
    res = probe()
    assert res.active is True and scans == [1] and targets == [COMM, HEADSET2] and remembered == [HEADSET2]
    api._sessions[HEADSET2] = [SessionInfo(4711, 1)]
    for i in range(10):
        t[0] = 3.0 * (i + 1)
        assert probe().active is True
    assert scans == [1]  # Teams seen on the targets: no more full scans
    assert {c[1] for c in api.calls if c[0] == "sessions"} == {COMM, HEADSET2}
    probe.release()
    assert api.released
    monkeypatch.setattr(endpoints, "FAMILY", endpoints.FamilyCache(rows=lambda: []))
    assert probe().active is False  # no Teams process: no audio API at all

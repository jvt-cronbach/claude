"""0.4.3: record where the call app actually captures and renders - and follow it during the call.

Incident (0.4.2): recording started without the Bluetooth headset (mic "Mikrofon (Magic Sound)", remote =
loopback of the built-in speakers, both correct at that moment); a minute later the headset connected and
Teams moved capture AND render to it. The recorder kept the speakers' loopback for 31 minutes: the remote
side was lost without any warning. These tests use fake endpoint/session topologies shaped like the
user's PC (names from `callrec audio-status --live`).
"""

from __future__ import annotations

import sys
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import soundfile as sf

from callrec.audio.routing import (
    E_CAPTURE,
    E_RENDER,
    CallSession,
    Endpoint,
    Observation,
    RouteGuard,
    Topology,
    device_key,
    missing_text,
    plan,
)

REAL_PLATFORM = sys.platform
SHOKZ = "Kopfhörer (OpenRun Pro 2 by Shokz)"  # same friendly name for capture and render (user's PC)
WEBCAM = "Mikrofon (HD Pro Webcam C920)"
ARRAY = "Microphone Array (AMD Audio Device)"
MAGIC_C = "Mikrofon (Magic Sound)"
MAGIC_R = "Kopfhörer (Magic Sound)"
SPK = "Lautsprecher (Realtek(R) Audio)"
HPUSB = "Lautsprecher (HP USB Media Audio)"
TEAMS = 4711
ID = {("c", SHOKZ): "{c-shokz}", ("c", WEBCAM): "{c-webcam}", ("c", ARRAY): "{c-array}", ("c", MAGIC_C): "{c-magic}",
      ("r", SHOKZ): "{r-shokz}", ("r", SPK): "{r-spk}", ("r", HPUSB): "{r-hp}", ("r", MAGIC_R): "{r-magic}"}


def cid(name: str) -> str:
    return ID[("c", name)]


def rid(name: str) -> str:
    return ID[("r", name)]


class World:
    """The PC: which endpoints exist, the communications defaults, the call app's sessions."""

    def __init__(self, capture: list[str], render: list[str], def_cap: str, def_ren: str) -> None:
        self.capture, self.render = list(capture), list(render)
        self.def_cap, self.def_ren = def_cap, def_ren
        self.sessions: list[CallSession] = []
        self.rates = {SHOKZ: 16000}  # Bluetooth hands-free profile: 16 kHz; everything else 48 kHz

    def teams(self, flow: int, name: str, active: bool, peak: float | None = None) -> None:
        eid = cid(name) if flow == E_CAPTURE else rid(name)
        self.sessions.append(CallSession(flow, eid, name, "ms-teams.exe", TEAMS, active, peak))

    def topology(self) -> Topology:
        return Topology(endpoints={E_CAPTURE: [Endpoint(cid(n), n, E_CAPTURE) for n in self.capture],
                                   E_RENDER: [Endpoint(rid(n), n, E_RENDER) for n in self.render]},
                        defaults={E_CAPTURE: cid(self.def_cap) if self.def_cap else "",
                                  E_RENDER: rid(self.def_ren) if self.def_ren else ""},
                        sessions=[s for s in self.sessions
                                  if (s.endpoint in (self.capture if s.flow == E_CAPTURE else self.render))])


def office() -> World:
    """The user's normal setup: Bluetooth headset is the communications default for both directions."""
    return World([WEBCAM, ARRAY, SHOKZ], [SHOKZ, SPK, HPUSB], SHOKZ, SHOKZ)


# ---------------------------------------------------------------------------
# plan(): which devices a start takes
# ---------------------------------------------------------------------------
def test_device_key_pairs_capture_and_render_of_one_device():
    assert device_key(SHOKZ) == "openrun pro 2 by shokz"
    assert device_key(MAGIC_C) == device_key(MAGIC_R) == "magic sound"
    assert device_key(SPK) == "realtek(r) audio"
    assert device_key("Mikrofon (2- USB Audio)") == "usb audio" and device_key("Lautsprecher") == ""


def test_normal_setup_unchanged_with_and_without_a_call():
    w = office()
    p = plan(w.topology())  # no Teams session at all: the communications defaults (as up to 0.4.2)
    assert (p.mic.name, p.remote.name) == (SHOKZ, SHOKZ) and p.mic.source == "default" and not p.mismatches
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    p = plan(w.topology())
    assert (p.mic.endpoint_id, p.remote.endpoint_id) == (cid(SHOKZ), rid(SHOKZ)) and p.remote.source == "call_app"
    assert "Gegenseite: Kopfhörer (OpenRun Pro 2 by Shokz) (Teams gibt hier aus)" in p.preview_line()


def test_evidence_topology_idle_sessions_on_two_devices_and_system_sounds():
    """Teams idle: inactive render sessions on headset AND speakers (two entries each); system sounds are
    active on the speakers - not the call. The default stays the choice."""
    w = office()
    for name in (SHOKZ, SHOKZ, SPK, SPK):
        w.teams(E_RENDER, name, False)
    w.teams(E_CAPTURE, SHOKZ, False)
    topo = w.topology()  # the system-sounds / pythonw sessions are not in the call app's family: not listed
    p = plan(topo)
    assert (p.mic.name, p.remote.name) == (SHOKZ, SHOKZ)
    assert p.remote.source == "call_app_idle" and not p.remote.certain


def test_call_audio_on_a_non_default_render_endpoint():
    """The incident's start: Teams captures on "Magic Sound" and renders there, Windows default = speakers."""
    w = World([WEBCAM, ARRAY, MAGIC_C], [SPK, HPUSB, MAGIC_R], ARRAY, SPK)
    w.teams(E_CAPTURE, MAGIC_C, True)
    w.teams(E_RENDER, MAGIC_R, True)
    w.teams(E_RENDER, SPK, False)
    p = plan(w.topology())
    assert (p.mic.name, p.remote.name) == (MAGIC_C, MAGIC_R)
    assert p.remote.why == "Teams gibt hier aus"


def test_two_render_sessions_notification_on_another_device_does_not_win():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True, peak=0.0)  # nobody talks at this moment
    w.teams(E_RENDER, SPK, True, peak=0.4)  # Teams' notification sound on the speakers
    p = plan(w.topology())
    assert p.remote.name == SHOKZ  # paired with the microphone Teams uses


def test_started_before_joining_takes_the_paired_idle_device_then_follows():
    w = World([WEBCAM, ARRAY, MAGIC_C], [SPK, MAGIC_R], MAGIC_C, SPK)
    w.teams(E_RENDER, SPK, False)
    w.teams(E_RENDER, MAGIC_R, False)
    w.teams(E_CAPTURE, MAGIC_C, False)
    p = plan(w.topology())
    assert (p.mic.name, p.remote.name) == (MAGIC_C, MAGIC_R)  # same device as the mic beats the default


def test_user_fixed_devices_are_respected_but_a_mismatch_is_reported():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    p = plan(w.topology(), WEBCAM, SPK)
    assert (p.mic.name, p.remote.name) == (WEBCAM, SPK) and p.mic.source == p.remote.source == "fixed"
    assert any("Teams gibt über „Kopfhörer (OpenRun Pro 2 by Shokz)“ aus, eingestellt ist „Lautsprecher" in m
               for m in p.mismatches)
    assert len(p.mismatches) == 2
    q = plan(w.topology(), SHOKZ, SHOKZ)
    assert not q.mismatches


# ---------------------------------------------------------------------------
# RouteGuard: during the recording
# ---------------------------------------------------------------------------
def guard_for(mic: tuple[str, str], remote: tuple[str, str], auto: bool = True) -> RouteGuard:
    return RouteGuard(current={"mic": mic, "remote": remote}, auto={"mic": auto, "remote": auto},
                      wall=lambda: datetime(2026, 12, 8, 14, 45, tzinfo=UTC))


def obs(t: float, topo: Topology | None, mic_silent: float = 0.0, remote_silent: float = 0.0, talk: float = 0.0,
        dead: dict[str, float] | None = None) -> Observation:
    return Observation(elapsed_s=t, silent_s={"mic": mic_silent, "remote": remote_silent}, mic_talk_s=talk,
                       dead_s=dead or {}, topology=topo)


def test_guard_follows_a_headset_connected_mid_call_for_both_tracks():
    w = World([WEBCAM, ARRAY, MAGIC_C], [SPK, HPUSB], ARRAY, SPK)
    w.teams(E_CAPTURE, MAGIC_C, True)
    w.teams(E_RENDER, SPK, True)
    g = guard_for((cid(MAGIC_C), MAGIC_C), (rid(SPK), SPK))
    assert g.update(obs(10, w.topology())) == []
    # the headset connects; Teams moves capture and render to it
    w.capture.append(SHOKZ)
    w.render.append(SHOKZ)
    w.sessions = []
    w.teams(E_CAPTURE, MAGIC_C, False)
    w.teams(E_RENDER, SPK, False)
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    assert g.update(obs(62, w.topology(), remote_silent=1)) == []  # seen once: not yet
    sw = g.update(obs(64, w.topology(), remote_silent=3))
    assert {(s.track, s.name) for s in sw} == {("mic", SHOKZ), ("remote", SHOKZ)}
    assert g.update(obs(65, w.topology(), remote_silent=4)) == []  # in progress: not asked twice
    for s in sw:
        g.switched(s, True, 65.0)
    assert g.current == {"mic": (cid(SHOKZ), SHOKZ), "remote": (rid(SHOKZ), SHOKZ)}
    info = g.info()
    assert [e["action"] for e in info["events"]] == ["switch", "switch"]
    assert info["missing"]["remote"] == [{"from_s": 62.0, "to_s": 65.0, "why": f"umgeschaltet auf {SHOKZ}"}]
    assert missing_text(info["missing"], lambda x: f"{x:.0f}") == [
        f"Gegenseite fehlt von 62 bis 65 (umgeschaltet auf {SHOKZ})"]
    assert g.update(obs(70, w.topology())) == []  # settled


def test_guard_headset_battery_dies_falls_back_to_speakers_and_array():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    assert g.update(obs(5, w.topology())) == []
    w.capture.remove(SHOKZ)
    w.render.remove(SHOKZ)
    w.def_cap, w.def_ren = ARRAY, SPK
    w.sessions = []
    w.teams(E_CAPTURE, ARRAY, True)
    w.teams(E_RENDER, SPK, True)
    g.update(obs(100, w.topology(), dead={"mic": 4, "remote": 4}))
    sw = g.update(obs(102, w.topology(), dead={"mic": 6, "remote": 6}))
    assert {(s.track, s.name) for s in sw} == {("mic", ARRAY), ("remote", SPK)}
    assert all("Gerät getrennt" in s.reason for s in sw)


def test_guard_device_removed_without_session_info_takes_the_new_default():
    w = World([ARRAY, SHOKZ], [SPK, SHOKZ], SHOKZ, SHOKZ)  # no Teams process at all
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    w.capture.remove(SHOKZ)
    w.render.remove(SHOKZ)
    w.def_cap, w.def_ren = ARRAY, SPK
    g.update(obs(10, w.topology(), dead={"mic": 4, "remote": 4}))
    sw = g.update(obs(12, w.topology(), dead={"mic": 6, "remote": 6}))
    assert {(s.track, s.name) for s in sw} == {("mic", ARRAY), ("remote", SPK)}


def test_guard_ringtone_on_the_secondary_ringer_before_joining_does_not_switch():
    w = office()
    w.teams(E_RENDER, SPK, True, peak=0.5)  # ringing on the speakers, no capture yet
    w.teams(E_CAPTURE, SHOKZ, False)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in range(0, 20, 2):
        assert g.update(obs(t, w.topology(), remote_silent=t)) == []
    assert g.alerts == {}  # 18 s of ringing: below the warning threshold, no switch


def test_guard_notification_sound_on_other_device_mid_call_does_not_switch():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True, peak=0.0)
    w.teams(E_RENDER, SPK, True, peak=0.6)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in (2, 4, 6, 8):
        assert g.update(obs(t, w.topology())) == []


def test_guard_render_switch_mid_call_user_changes_teams_speaker():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    g.update(obs(5, w.topology()))
    w.sessions = []
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, HPUSB, True)  # Teams › Geräte › Lautsprecher: HP USB
    # the mic stays on the headset (same device as the recorded output): a deliberate change of Teams'
    # speaker is followed after about 10 s, not after 4 s (0.4.3 review: a Teams stream restart with a
    # ringtone/screen share elsewhere looks the same for a second or two)
    for t in (30, 32, 34, 36):
        assert g.update(obs(t, w.topology(), remote_silent=t - 28)) == []
    sw = g.update(obs(38, w.topology(), remote_silent=10))
    assert [(s.track, s.name) for s in sw] == [("remote", HPUSB)]


def test_guard_fixed_device_is_not_switched_but_warned_with_one_click_target():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SPK), SPK), auto=False)
    g.update(obs(2, w.topology()))
    assert g.update(obs(4, w.topology())) == []
    al = g.alerts["remote"]
    assert al.headline == f"Gegenseite wird nicht aufgenommen – Ton läuft über {SHOKZ}" and al.can_switch
    assert "fest eingestellt" in al.detail


def test_guard_silent_remote_with_a_conversation_on_the_mic_warns_without_session_info():
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SPK), SPK))
    assert g.update(obs(20, None, remote_silent=20, talk=12)) == [] and g.alerts == {}
    g.update(obs(30, None, remote_silent=30, talk=12))
    assert g.alerts == {}  # one round of evidence is not enough (0.4.3 review: two in a row)
    g.update(obs(31, None, remote_silent=31, talk=12))
    al = g.alerts["remote"]
    assert al.headline == "Gegenseite seit 31 s still – wird sie aufgenommen?" and not al.can_switch
    g.update(obs(40, None, remote_silent=0.5, talk=12))  # remote audible again
    assert g.alerts == {} and g.info()["missing"]["remote"][0]["from_s"] == 0.0
    acts = [e["action"] for e in g.events]
    assert acts == ["alert", "alert_cleared"]


def test_guard_quiet_remote_during_silence_on_both_sides_is_not_an_alarm():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True, peak=0.0)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in range(0, 120, 2):
        g.update(obs(t, w.topology(), mic_silent=t, remote_silent=t))
    assert g.alerts == {}


def test_guard_mic_silent_while_teams_captures_elsewhere():
    w = office()
    w.teams(E_CAPTURE, WEBCAM, True)
    w.teams(E_RENDER, SHOKZ, True)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ), auto=False)
    for t in (26, 28, 30, 32):  # Teams still renders on the headset: about 10 s before the warning
        g.update(obs(t, w.topology(), mic_silent=t))
        assert "mic" not in g.alerts
    g.update(obs(34, w.topology(), mic_silent=34))
    assert g.alerts["mic"].headline == f"Mikrofon wird nicht aufgenommen – Teams nimmt über {WEBCAM} auf"


def test_guard_failed_switch_backs_off_and_warns():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, HPUSB, True)
    g = guard_for((cid(SHOKZ), SHOKZ), (rid(SHOKZ), SHOKZ))
    for t in (2, 4, 6, 8):
        g.update(obs(t, w.topology()))
    (sw,) = g.update(obs(10, w.topology()))
    g.switched(sw, False, 11.0, "Gerät belegt")
    assert g.update(obs(12, w.topology())) == []  # backoff
    assert "remote" in g.alerts and g.alerts["remote"].can_switch
    assert g.update(obs(32, w.topology(), remote_silent=21))[0].name == HPUSB  # tried again later


# ---------------------------------------------------------------------------
# end to end: Controller + WasapiBackend (fake PortAudio) + RouteRunner
# ---------------------------------------------------------------------------
class PaStream:
    def __init__(self, info: dict[str, Any], cb: Any, channels: int) -> None:
        self.info, self.cb, self.channels = info, cb, channels
        self.active = False
        self.closed = False

    def start_stream(self) -> None:
        self.active = True

    def stop_stream(self) -> None:
        self.active = False

    def is_active(self) -> bool:
        return self.active

    def close(self) -> None:
        self.closed = True
        self.active = False

    def push(self, seconds: float = 0.02, value: int = 3000) -> None:
        if not self.active:
            return
        n = int(seconds * self.info["defaultSampleRate"])
        self.cb(np.full((n, self.channels), value, dtype=np.int16).tobytes(), n, {}, 0)


def install_fake_portaudio(monkeypatch: pytest.MonkeyPatch, world: World) -> types.SimpleNamespace:
    """PyAudioWPatch-shaped: the device list is read at PyAudio() (Pa_Initialize) and never refreshed."""
    log = types.SimpleNamespace(inits=0, terms=0, streams=[], instances=[])

    class PyAudio:
        def __init__(self) -> None:
            log.inits += 1
            log.instances.append(self)
            self._streams: set[Any] = set()
            self.caps = [{"index": i, "name": n, "defaultSampleRate": world.rates.get(n, 48000), "maxInputChannels": 1}
                         for i, n in enumerate(world.capture)]
            self.loops = [{"index": 100 + i, "name": f"{n} [Loopback]", "defaultSampleRate": world.rates.get(n, 48000),
                           "maxInputChannels": 2, "isLoopbackDevice": True} for i, n in enumerate(world.render)]

        def get_device_info_generator_by_host_api(self, host_api_type: int) -> Any:
            return iter(self.caps + self.loops)

        def get_loopback_device_info_generator(self) -> Any:
            return iter(self.loops)

        def get_default_wasapi_device(self, d_in: bool = False, d_out: bool = False) -> dict[str, Any]:
            return self.caps[0]

        def get_default_wasapi_loopback(self) -> dict[str, Any]:
            return self.loops[0]

        def open(self, **kw: Any) -> PaStream:
            info = next(d for d in self.caps + self.loops if d["index"] == kw["input_device_index"])
            if info["name"].replace(" [Loopback]", "") not in world.capture + world.render:
                raise OSError("Unanticipated host error (Gerät nicht mehr vorhanden)")
            s = PaStream(info, kw["stream_callback"], kw["channels"])
            self._streams.add(s)
            log.streams.append(s)
            return s

        def terminate(self) -> None:
            log.terms += 1

    mod = types.ModuleType("pyaudiowpatch")
    mod.PyAudio = PyAudio  # type: ignore[attr-defined]
    mod.paWASAPI, mod.paInt16, mod.paContinue = 13, 8, 0  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pyaudiowpatch", mod)
    from callrec.audio import registry, wasapi

    monkeypatch.setattr(wasapi.sys, "platform", "win32")
    reg = registry.AudioRegistry()
    monkeypatch.setattr(registry, "REGISTRY", reg)
    monkeypatch.setattr(wasapi, "REGISTRY", reg)
    monkeypatch.setattr(wasapi.WasapiBackend, "_topology", lambda self: world.topology())
    return log


def live(log: types.SimpleNamespace, name: str) -> PaStream:
    return next(s for s in reversed(log.streams) if s.info["name"].startswith(name) and s.active)


def make_controller(tmp_path: Path, world: World, monkeypatch: pytest.MonkeyPatch, mic: str = "auto",
                    out: str = "auto") -> tuple[Any, types.SimpleNamespace, Any, list[Any], list[tuple[str, str]]]:
    from callrec.audio.wasapi import WasapiBackend
    from callrec.routeguard import RouteRunner
    from tests.test_controller import FakeUi, _controller, _decision

    log = install_fake_portaudio(monkeypatch, world)
    ui = FakeUi(_decision)
    ctl, _q = _controller(ui, tmp_path)
    ctl.cfg.audio.mic_device, ctl.cfg.audio.loopback_device = mic, out
    ctl.backend_factory = lambda: WasapiBackend(["ms-teams.exe"])
    posted: list[Any] = []
    t = [0.0]
    runner = RouteRunner(lambda: ctl.cfg.audio, ctl, posted.append, ui.notify, probe=world.topology,
                         clock=lambda: t.__getitem__(0), probe_interval_s=0)
    ctl.route_info = runner.info
    return ctl, log, runner, posted, ui.notes


def run_posted(posted: list[Any]) -> None:
    while posted:
        posted.pop(0)()


def test_e2e_headset_connects_a_minute_into_the_call_and_disconnects_again(tmp_path: Path, monkeypatch):
    """THE incident: start without the headset (Magic Sound mic, speakers' loopback - correct then), the
    headset connects and Teams moves both directions to it -> the recording follows (new PortAudio
    initialisation, the headset was not in its device list); later the battery dies and Teams falls back
    to the speakers and the array -> the recording follows again. Both tracks stay aligned."""
    from callrec.calendar.service import Suggestion

    w = World([WEBCAM, ARRAY, MAGIC_C], [SPK, HPUSB], MAGIC_C, SPK)
    w.teams(E_CAPTURE, MAGIC_C, True)
    w.teams(E_RENDER, SPK, True)
    ctl, log, runner, posted, notes = make_controller(tmp_path, w, monkeypatch)
    assert ctl.start(Suggestion(None))
    rec = ctl.recorder
    assert (rec.mic.name, rec.loopback.name) == (MAGIC_C, f"{SPK} [Loopback]")
    meta = ctl.current.load_meta()
    assert meta["recording"]["route"]["start"]["remote"]["why"] == "Teams gibt hier aus"
    for _ in range(5):
        live(log, MAGIC_C).push()
        live(log, SPK).push()
        time.sleep(0.02)
    assert runner.step() == []
    # --- the headset connects; Teams moves capture and render to it
    w.capture.append(SHOKZ)
    w.render.append(SHOKZ)
    w.sessions = []
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    w.teams(E_CAPTURE, MAGIC_C, False)
    w.teams(E_RENDER, SPK, False)
    assert runner.step() == []  # seen once
    switches = runner.step()
    assert {(s.track, s.name) for s in switches} == {("mic", SHOKZ), ("remote", SHOKZ)}
    run_posted(posted)
    assert log.inits == 2 and log.terms == 1  # the headset needed a new PortAudio initialisation
    rec = ctl.recorder
    assert (rec.mic.name, rec.loopback.name) == (SHOKZ, f"{SHOKZ} [Loopback]")
    assert rec.mic.sample_rate == 16000 and rec._writers["mic"].device.sample_rate == 48000  # resampled
    assert any(t == "Gegenseite: Gerät gewechselt" for t, _m in notes)
    view = runner.view()
    assert view["alert"] is None and view["line"] == f"Mikrofon: {SHOKZ} · Gegenseite: {SHOKZ} (Teams gibt hier aus)"
    for _ in range(5):
        live(log, SHOKZ + " [Loopback]").push()
        next(s for s in reversed(log.streams) if s.info["name"] == SHOKZ and s.active).push()
        time.sleep(0.02)
    # --- the battery dies: the headset's streams stop, Teams falls back to speakers + array
    for s in log.streams:
        if s.info["name"].startswith(SHOKZ):
            s.active = False
    w.capture.remove(SHOKZ)
    w.render.remove(SHOKZ)
    w.def_cap, w.def_ren = ARRAY, SPK
    w.sessions = []
    w.teams(E_CAPTURE, ARRAY, True)
    w.teams(E_RENDER, SPK, True)
    ctl.tick()
    runner.step()
    switches = runner.step()
    assert {(s.track, s.name) for s in switches} == {("mic", ARRAY), ("remote", SPK)}
    run_posted(posted)
    assert log.inits == 2  # both devices are in the current PortAudio list: no new initialisation
    rec = ctl.recorder
    assert (rec.mic.name, rec.loopback.name) == (ARRAY, f"{SPK} [Loopback]")
    live(log, SPK).push()
    live(log, ARRAY).push()
    time.sleep(0.05)
    stopped = ctl.stop()
    meta = stopped.load_meta()
    route = meta["recording"]["route"]
    assert [e["action"] for e in route["events"]].count("switch") == 4
    assert route["devices_at_stop"]["loopback"]["name"] == f"{SPK} [Loopback]"
    # gaps under a second (this test runs in milliseconds) are not listed; the guard tests cover the intervals
    assert all(g["to_s"] >= g["from_s"] for g in (route.get("missing") or {}).get("remote", []))
    monkeypatch.setattr(sys, "platform", REAL_PLATFORM)  # soundfile picks its open function by platform
    audio = stopped.folder / "audio"
    mic_info, rem_info = sf.info(str(audio / "mic.part.wav")), sf.info(str(audio / "remote.part.wav"))
    assert mic_info.samplerate == 48000 and rem_info.samplerate == 48000
    assert mic_info.duration == pytest.approx(rem_info.duration, abs=0.06)  # aligned across both switches
    assert mic_info.duration == pytest.approx(meta["recording"]["duration_s"], abs=0.06)
    assert log.terms == 2  # every PortAudio initialisation was terminated


def test_e2e_normal_setup_records_headset_and_never_switches(tmp_path: Path, monkeypatch):
    from callrec.calendar.service import Suggestion

    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    w.teams(E_RENDER, SPK, False)
    ctl, log, runner, posted, _notes = make_controller(tmp_path, w, monkeypatch)
    assert ctl.start(Suggestion(None))
    assert (ctl.recorder.mic.name, ctl.recorder.loopback.name) == (SHOKZ, f"{SHOKZ} [Loopback]")
    for _ in range(10):
        assert runner.step() == []
    assert posted == [] and log.inits == 1
    stopped = ctl.stop()
    route = stopped.load_meta()["recording"]["route"]
    assert route.get("events") == [] and "missing" not in route or route["missing"] == {}


def test_e2e_fixed_device_warns_and_umschalten_switches(tmp_path: Path, monkeypatch):
    from callrec.calendar.service import Suggestion

    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    ctl, log, runner, posted, notes = make_controller(tmp_path, w, monkeypatch, out=SPK)
    s = Suggestion(None)
    ctl.route_preview = lambda: plan(w.topology(), "auto", SPK)
    assert ctl.start(s)
    assert "Gegenseite: Lautsprecher (Realtek(R) Audio) (fest eingestellt)" in s.devices
    assert "Teams gibt über" in s.device_warning
    assert any("Achtung: Teams gibt über" in m for _t, m in notes)  # also in "Aufnahme läuft"
    assert ctl.recorder.loopback.name == f"{SPK} [Loopback]"
    runner.step()
    runner.step()
    assert posted == []  # fixed: no automatic switch
    view = runner.view()
    assert view["alert"]["headline"] == f"Gegenseite wird nicht aufgenommen – Ton läuft über {SHOKZ}"
    assert any(t.startswith("Achtung: Gegenseite wird nicht aufgenommen") for t, _m in notes)
    assert runner.user_switch() is True
    assert ctl.recorder.loopback.name == f"{SHOKZ} [Loopback]"
    assert runner.view()["alert"] is None
    route = ctl.stop().load_meta()["recording"]["route"]
    assert [e.get("by") for e in route["events"] if e["action"] == "switch"] == ["user"]


def test_e2e_no_session_information_uses_the_042_resolution(tmp_path: Path, monkeypatch):
    from callrec.audio import wasapi
    from callrec.calendar.service import Suggestion

    w = office()
    ctl, log, runner, _p, _n = make_controller(tmp_path, w, monkeypatch)
    monkeypatch.setattr(wasapi.WasapiBackend, "_topology", lambda self: None)
    monkeypatch.setattr(wasapi.WasapiBackend, "_endpoints",
                        lambda self, flow: ({n: (cid(n) if flow == E_CAPTURE else rid(n))
                                             for n in (w.capture if flow == E_CAPTURE else w.render)}, SHOKZ))
    monkeypatch.setattr(wasapi.WasapiBackend, "_auto_name", lambda self, flow, d: d)
    assert ctl.start(Suggestion(None))
    assert (ctl.recorder.mic.name, ctl.recorder.loopback.name) == (SHOKZ, f"{SHOKZ} [Loopback]")
    assert ctl.route_plan is None and "route" not in ctl.current.load_meta()["recording"]
    ctl.stop()


# ---------------------------------------------------------------------------
# after the recording: transcript, summary, reconstruction
# ---------------------------------------------------------------------------
def test_trackcheck_detects_a_silent_remote_track():
    from callrec.models import AsrResult, AsrSegment
    from callrec.speakers.trackcheck import check

    mic = AsrResult("de", 1900.0, [AsrSegment(i * 10.0, i * 10.0 + 8.0, "Hallo zusammen") for i in range(30)])
    remote = AsrResult("de", 1900.0, [])
    rep = check(mic, remote, [], {}, None)
    assert "Gegenseite wurde vermutlich nicht aufgenommen" in rep.remote_missing
    rep2 = check(mic, AsrResult("de", 1900.0, [AsrSegment(0, 60, "ja")]), [], {}, None)
    assert rep2.remote_missing == ""


def test_missing_notes_render_in_transcript_and_summary_header():
    from callrec.pipeline import missing_notes
    from callrec.summary import render_summary_md
    from callrec.transcript import render_markdown

    meta = {"recording": {"route": {"missing": {"remote": [{"from_s": 62.0, "to_s": 65.0, "why": "umgeschaltet auf X"}]}}},
            "processing": {"identification": {"trackcheck": {"remote_missing": "Gegenseite fehlt ganz."}}}}
    notes = missing_notes(meta)
    assert notes == ["Gegenseite fehlt von 00:01:02 bis 00:01:05 (umgeschaltet auf X)", "Gegenseite fehlt ganz."]
    md = render_markdown("T", None, 100.0, [], [], {}, missing_notes=notes)
    assert md.splitlines()[2].startswith("- **Achtung – Aufnahme unvollständig:** Gegenseite fehlt von 00:01:02")
    s = render_summary_md("T", "Body", "m", "heute", notice=" ".join(notes))
    assert "> **Achtung – Aufnahme unvollständig:** Gegenseite fehlt von" in s
    assert missing_notes({}) == []


def _silent_remote_recording(tmp_path: Path, voices: int) -> Any:
    from callrec.models import AsrResult, AsrSegment, Word
    from callrec.recording import Recording

    folder = tmp_path / "rec"
    (folder / "audio").mkdir(parents=True)
    sf.write(str(folder / "audio" / "mic.flac"), np.zeros(16000, dtype=np.float32), 16000)
    sf.write(str(folder / "audio" / "remote.flac"), np.zeros(16000, dtype=np.float32), 16000)
    rec = Recording(folder)
    rec.save_meta({"title": "Call", "recording": {"status": "stopped", "duration_s": 120.0}})
    segs = [AsrSegment(i * 10.0, i * 10.0 + 8.0, f"Satz {i}", words=[Word(i * 10.0, i * 10.0 + 8.0, f" Satz{i}")])
            for i in range(12)]
    rec.save_asr("mic", AsrResult("de", 120.0, segs))
    return rec


@pytest.mark.parametrize("voices", [1, 2])
def test_reconstruct_from_the_mic_track_only_with_a_second_voice(tmp_path: Path, voices: int):
    from callrec.config import Config
    from callrec.models import SpeakerTurn
    from callrec.pipeline import RECONSTRUCTED_FILE, STEP_PRESETS, Components, Pipeline
    from tests.test_pipeline import FakeTranscriber

    rec = _silent_remote_recording(tmp_path, voices)
    turns = [SpeakerTurn(i * 10.0, i * 10.0 + 8.0, f"S{(i % voices) + 1}") for i in range(12)]

    class Diar:
        def diarize(self, samples, sr, progress=None):  # noqa: ANN001
            return turns

    from callrec.speakers.profiles import PlainFilePersistence, ProfileStore

    comps = Components(transcriber_factory=FakeTranscriber, diarizer_factory=Diar, embedder_factory=None,
                       profiles=ProfileStore(PlainFilePersistence(tmp_path / "vp.json")), summarizer_factory=None,
                       audio_loader=lambda p, r: (np.full(16000, 0.1, dtype=np.float32), 16000))
    p = Pipeline(Config(), comps)
    res = p.run(rec, STEP_PRESETS["reconstruct"])
    info = rec.load_meta()["processing"]["reconstruction"]
    if voices == 1:
        assert info["status"] == "lost" and "verloren" in res.messages[-1]
        assert not (rec.folder / RECONSTRUCTED_FILE).exists()
    else:
        assert info["status"] == "reconstructed" and info["voices"] == 2
        md = (rec.folder / RECONSTRUCTED_FILE).read_text(encoding="utf-8")
        assert "Rekonstruiert aus der Mikrofonspur" in md and "Stimme 2 (rekonstruiert)" in md


# ---------------------------------------------------------------------------
# building blocks: track writer across a source change, runner wiring, diagnostics, setup check
# ---------------------------------------------------------------------------
def test_replace_stream_keeps_the_timeline_and_resamples(tmp_path: Path):
    from callrec.audio.capture import REMOTE_PART, DeviceSpec, DualTrackRecorder
    from tests.test_audio import FakeBackend, _consent

    clock = {"t": 10.0}
    be = FakeBackend()
    mic, loop = be.resolve_devices("auto", "auto")  # 48 kHz mic, 44.1 kHz stereo loopback
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: clock["t"])
    r.start(_consent())
    be.streams[1].push(1.0, 11.0)  # remote 10.0-11.0 on the speakers
    headset = DeviceSpec("7", "Headset [Loopback]", 16000, 1, "loopback")
    r.replace_stream("remote", headset)
    assert not be.streams[1].active and be.streams[2].active and r.loopback == headset
    be.streams[2].push(1.0, 13.0)  # after a 1 s gap, 1 s on the headset (16 kHz -> 44.1 kHz)
    be.streams[0].push(3.0, 13.0)
    for _ in range(100):  # the writer threads process the queue asynchronously
        if r.talk_seconds("mic", 30) >= 1:
            break
        time.sleep(0.01)
    assert r.talk_seconds("mic", 30) >= 1
    clock["t"] = 13.0
    res = r.stop()
    info = sf.info(str(tmp_path / "audio" / REMOTE_PART))
    assert info.samplerate == 44100 and info.duration == pytest.approx(3.0, abs=0.02)
    data, _sr = sf.read(str(tmp_path / "audio" / REMOTE_PART), dtype="int16")
    second = data[int(1.2 * 44100):int(1.8 * 44100)]
    assert np.all(second == 0)  # the gap between the two sources is silence, the rest stays in place
    assert np.abs(data[int(2.3 * 44100):int(2.7 * 44100)]).mean() > 100
    assert res.remote.gaps >= 1


def test_replace_stream_failure_keeps_the_old_stream(tmp_path: Path):
    from callrec.audio.capture import DeviceSpec, DualTrackRecorder
    from tests.test_audio import FakeBackend, _consent

    be = FakeBackend()
    mic, loop = be.resolve_devices("auto", "auto")
    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: 0.0)
    r.start(_consent())
    be.fail_second = True
    with pytest.raises(OSError):
        r.replace_stream("remote", DeviceSpec("7", "X [Loopback]", 48000, 2, "loopback"))
    assert be.streams[1].active and r.loopback == loop
    r.stop()


def test_autostop_thread_drives_the_route_runner_and_survives_its_errors():
    from callrec.autostop import AutoStopRunner
    from callrec.config import AutoStopConfig
    from tests.test_autostop import FakeCtl

    calls: list[int] = []

    class Route:
        probe = None

        def step(self) -> None:
            calls.append(1)
            raise RuntimeError("kaputt")

        def release(self) -> None:
            pass

    r = AutoStopRunner(lambda: AutoStopConfig(), FakeCtl(), lambda fn: None)
    r.route = Route()
    r.step_route()
    r.step_route()
    assert calls == [1, 1]


def test_route_runner_notifies_once_and_beeps_only_when_asked():
    from callrec.audio.capture import DeviceSpec
    from callrec.config import AudioConfig
    from callrec.routeguard import RouteRunner

    beeps: list[int] = []
    notes: list[tuple[str, str]] = []
    att: list[int] = []

    class Ctl:
        is_recording = True
        session_id = 1
        recorder = None
        t = 0.0

        def current_devices(self) -> dict[str, Any]:
            return {"mic": DeviceSpec("1", SHOKZ, 16000, 1, "mic", cid(SHOKZ)),
                    "remote": DeviceSpec("2", f"{SPK} [Loopback]", 48000, 2, "loopback", rid(SPK))}

        def silence_durations(self) -> dict[str, float]:
            return {"mic": 0.0, "remote": self.t}

        def elapsed(self) -> float:
            return self.t

    cfg = AudioConfig()
    cfg.alert_sound = True
    ctl = Ctl()
    runner = RouteRunner(lambda: cfg, ctl, lambda fn: None, lambda t, m: notes.append((t, m)), probe=None,
                         beep=lambda: beeps.append(1))
    runner.attention = lambda: att.append(1)
    rec = types.SimpleNamespace(talk_seconds=lambda track, w: 15.0, dead_durations=lambda: {})
    ctl.recorder = rec  # type: ignore[assignment]
    for t in (10.0, 26.0, 28.0, 30.0):
        ctl.t = t
        runner.step()
    assert len(notes) == 1 and notes[0][0] == "Achtung: Gegenseite seit 28 s still" and beeps == [1] and att == [1]
    view = runner.view()
    assert view["line"] == f"Mikrofon: {SHOKZ} · Gegenseite: {SPK}" and view["alert"]["can_switch"] is False
    ctl.is_recording = False
    runner.step()
    assert runner.view() is None and runner.info(1)["events"][0]["action"] == "alert"


def test_live_listing_shows_call_app_capture_and_render_sessions_and_the_choice():
    from callrec import audiodiag
    from callrec.audio.endpoints import EndpointInfo, SessionInfo

    class Api:
        def default_id(self, flow: int, role: int) -> str | None:
            return {1: cid(SHOKZ), 0: rid(SPK)}[flow]

        def list_endpoints(self, flow: int, mask: int = 1) -> Any:
            if flow == E_CAPTURE:
                return [EndpointInfo(cid(SHOKZ), SHOKZ, 1, 1), EndpointInfo(cid(ARRAY), ARRAY, 1, 1)]
            return [EndpointInfo(rid(SHOKZ), SHOKZ, 1, 0), EndpointInfo(rid(SPK), SPK, 1, 0)]

        def sessions(self, eid: str, peaks: bool = False) -> list[SessionInfo]:
            return {cid(SHOKZ): [SessionInfo(TEAMS, 1, 0.0)], rid(SHOKZ): [SessionInfo(TEAMS, 1, 0.2)],
                    rid(SPK): [SessionInfo(TEAMS, 0), SessionInfo(999, 1, 0.5)]}.get(eid, [])

        def release(self) -> None:
            pass

    d = audiodiag.live_listing(api_factory=Api, family={TEAMS: "ms-teams.exe"})
    text = "\n".join(audiodiag.listing_lines(d))
    assert f"Anruf-App (gibt aus): {SHOKZ} (AKTIV), {SPK} (inaktiv)" in text
    assert f"Anruf-App (nimmt auf): {SHOKZ} (AKTIV)" in text
    assert "Pegel 0.200" in text and "<< Anruf-App" in text
    assert f"Gegenseite: {SHOKZ} (Teams gibt hier aus)" in text


def test_setup_check_explains_the_rule():
    from callrec.config import Config
    from callrec.setupcheck import check_audio_names

    item = check_audio_names(Config(), lambda: {"mic": SHOKZ, "out": SHOKZ, "mics": [SHOKZ], "outs": [SHOKZ]})
    assert "wo die Anruf-App (Teams) gerade aufnimmt und AUSGIBT" in item.detail
    assert f"Gegenseite (Ausgabegerät): {SHOKZ} (Windows-Kommunikationsgerät" in item.detail


def test_guard_unknown_endpoint_id_of_the_same_device_is_not_a_switch():
    w = office()
    w.teams(E_CAPTURE, SHOKZ, True)
    w.teams(E_RENDER, SHOKZ, True)
    g = guard_for(("", SHOKZ), ("", SHOKZ))  # ids not resolvable at the start (0.4.2 path)
    for t in (2, 4, 6):
        assert g.update(obs(t, w.topology())) == []
    assert g.current["remote"] == (rid(SHOKZ), SHOKZ)

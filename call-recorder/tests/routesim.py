"""Simulation harness for the 0.4.3 device follower (review of 0.4.3).

Drives the REAL :class:`callrec.routeguard.RouteRunner` (and through it :class:`callrec.audio.routing.RouteGuard`,
:func:`callrec.audio.routing.plan` and :func:`callrec.audio.endpoints.read_topology`) through a whole call,
second by second, with randomised but realistic Core Audio session timelines shaped like the user's PC:
Teams (``ms-teams.exe``) with idle render sessions on several endpoints (two entries each), notification
sounds and ringtones on the speakers, screen sharing with computer sound, a second Teams window / pre-join
screen, system sounds and videos of other apps, enumeration failures, Teams restarting its streams,
Bluetooth profile flaps that make the headset vanish for a moment (and sometimes kill our stream).

Only the Windows boundary is faked: the Core Audio API (endpoint lists, sessions, peak meters) and the
recorder's signal state (loud seconds per track, dead streams). ``python -m tests.routesim`` prints the
numbers for many seeds.
"""

from __future__ import annotations

import random
import sys
from dataclasses import dataclass, field
from typing import Any

from callrec.audio.endpoints import SessionInfo, read_topology
from callrec.audio.routing import E_CAPTURE, E_RENDER
from callrec.config import AudioConfig
from callrec.routeguard import RouteRunner

SHOKZ = "Kopfhörer (OpenRun Pro 2 by Shokz)"
ARRAY = "Microphone Array (AMD Audio Device)"
WEBCAM = "Mikrofon (HD Pro Webcam C920)"
MAGIC = "Mikrofon (Magic Sound)"
SPK = "Lautsprecher (Realtek(R) Audio)"
HPUSB = "Lautsprecher (HP USB Media Audio)"
TEAMS, TEAMS_WEBVIEW, SYSTEM, BROWSER = 4711, 4712, 900, 1234
FAMILY = {TEAMS: "ms-teams.exe", TEAMS_WEBVIEW: "msedgewebview2.exe"}


def eid(flow: int, name: str) -> str:
    return f"{{{'c' if flow == E_CAPTURE else 'r'}:{name}}}"


@dataclass
class Sess:
    flow: int
    name: str
    pid: int
    active: bool = False
    peak: Any = 0.0  # float | None (meter not readable) | "speech" (follows the remote voice)


@dataclass
class Ep:
    id: str
    name: str


class World:
    """The PC at one moment (mutated by the scenario every second)."""

    def __init__(self, rng: random.Random, capture: list[str], render: list[str], def_cap: str, def_ren: str,
                 peaks_readable: bool = True) -> None:
        self.rng = rng
        self.capture, self.render = list(capture), list(render)
        self.def_cap, self.def_ren = def_cap, def_ren
        self.sessions: list[Sess] = []
        self.peaks_readable = peaks_readable
        self.remote_talking = False
        self.hidden: set[str] = set()  # endpoint names vanished for a moment (Bluetooth flap)
        # one-probe read failures (set by the scenario before a probe)
        self.fail_list: set[int] = set()
        self.skip_list: set[int] = set()
        self.fail_sessions: set[str] = set()

    # -- the fake Core Audio API used by read_topology -------------------------------------------------
    def api(self) -> Any:
        world = self

        class Api:
            skipped: dict[int, int] = {}

            def list_endpoints(self, flow: int) -> list[Ep]:
                if flow in world.fail_list:
                    raise OSError("EnumAudioEndpoints failed")
                names = world.capture if flow == E_CAPTURE else world.render
                out = [Ep(eid(flow, n), n) for n in names if n not in world.hidden]
                self.skipped[flow] = 0
                if flow in world.skip_list and out:
                    out.pop(world.rng.randrange(len(out)))
                    self.skipped[flow] = 1
                return out

            def default_id(self, flow: int, role: int) -> str:
                n = world.def_cap if flow == E_CAPTURE else world.def_ren
                return eid(flow, n) if n and n not in world.hidden else ""

            def sessions(self, endpoint_id: str, peaks: bool = False) -> list[SessionInfo]:
                if endpoint_id in world.fail_sessions:
                    raise OSError("IAudioSessionManager2 failed")
                out = []
                for s in world.sessions:
                    if eid(s.flow, s.name) != endpoint_id:
                        continue
                    peak = None
                    if peaks and s.active and world.peaks_readable and s.peak is not None:
                        if s.peak == "speech":  # a session peak meter sampled at a random moment of speech
                            peak = world.rng.uniform(0.01, 0.5) if world.remote_talking and world.rng.random() < 0.8 \
                                else world.rng.uniform(0.0, 0.001)
                        else:
                            peak = float(s.peak)
                    out.append(SessionInfo(s.pid, 1 if s.active else 0, peak))
                return out

            def forget(self, endpoint_id: str) -> None:
                pass

            def endpoint_ids(self, flow: int) -> list[str]:
                names = world.capture if flow == E_CAPTURE else world.render
                return [eid(flow, n) for n in names if n not in world.hidden]

        return Api()

    def light(self) -> Any:
        from callrec.audio.endpoints import light_signature

        self.light_calls = getattr(self, "light_calls", 0) + 1
        return light_signature(self.api())

    def topology(self) -> Any:
        return read_topology(self.api(), [], family=dict(FAMILY))


@dataclass
class Dev:
    endpoint_id: str
    name: str


class Ctl:
    """The controller/recorder surface RouteRunner uses; switches are carried out at once."""

    def __init__(self, mic: str, remote: str) -> None:
        self.is_recording = True
        self.session_id = 1
        self.t = 0.0
        self.devices = {"mic": Dev(eid(E_CAPTURE, mic), mic), "remote": Dev(eid(E_RENDER, remote), remote)}
        self.last_loud = {"mic": 0.0, "remote": 0.0}
        self.mic_loud: list[float] = []
        self.dead_at: dict[str, float] = {}
        self.switch_log: list[tuple[float, str, str, str]] = []  # (t, track, name, by)
        self.fail_switch: set[str] = set()  # names that cannot be opened
        self.recorder = self

    # controller
    def current_devices(self) -> dict[str, Any]:
        return dict(self.devices)

    def silence_durations(self) -> dict[str, float]:
        return {k: max(0.0, self.t - v) for k, v in self.last_loud.items()}

    def elapsed(self) -> float:
        return self.t

    def switch_device(self, track: str, endpoint_id: str, name: str, **kw: Any) -> tuple[bool, str]:
        if name in self.fail_switch:
            return False, "lässt sich nicht öffnen"
        same = name == self.devices[track].name
        self.switch_log.append((self.t, track, name, "reopen-dead" if same and track in self.dead_at
                                else "reopen-alive" if same else kw.get("by", "")))
        self.devices[track] = Dev(endpoint_id, name)
        self.dead_at.pop(track, None)
        return True, ""

    # recorder
    def talk_seconds(self, track: str, window_s: float) -> float:
        return float(sum(1 for x in self.mic_loud if self.t - x < window_s))

    def dead_durations(self) -> dict[str, float]:
        # health_warnings runs every 2 s on the UI thread: a death is noticed at the next even second
        out = {"mic": 0.0, "remote": 0.0}
        for k, at in self.dead_at.items():
            seen = float(int(at) + (2 - int(at) % 2))
            out[k] = max(0.0, self.t - seen)
        return out


@dataclass
class Result:
    name: str
    seed: int
    probes: int = 0  # full topology reads (0.4.4 budget)
    light_probes: int = 0
    switches: list[tuple[float, str, str, str]] = field(default_factory=list)
    reopens: int = 0  # reopening the same device after its stream died (legitimate)
    false_switches: int = 0
    alerts: list[tuple[float, str, str]] = field(default_factory=list)
    missing: dict[str, Any] = field(default_factory=dict)
    first_switch_after_move: float | None = None
    first_alert_after_move: float | None = None


def _runner(ctl: Ctl, world: World, cfg: AudioConfig, clock: list[float]) -> RouteRunner:
    return RouteRunner(lambda: cfg, ctl, lambda fn: fn(), probe=world.topology, clock=lambda: clock[0],
                       probe_interval_s=2.0, beep=lambda: None, light=world.light)


def _base_sessions(world: World) -> None:
    """Teams in a call on the headset; idle render sessions on the speakers, the dock and the headset
    (two entries per endpoint, as on the user's PC)."""
    world.sessions = [Sess(E_CAPTURE, SHOKZ, TEAMS, True, 0.0), Sess(E_RENDER, SHOKZ, TEAMS, True, "speech")]
    for n in (SHOKZ, SPK, SPK, HPUSB, HPUSB):
        world.sessions.append(Sess(E_RENDER, n, TEAMS, False))
    world.sessions.append(Sess(E_RENDER, SHOKZ, TEAMS_WEBVIEW, False))


# ---------------------------------------------------------------------------------------------------------
# the everyday case: the call never moves
# ---------------------------------------------------------------------------------------------------------
def normal_call(seed: int, duration_s: int = 3600, peaks_readable: bool | None = None,
                flaps: bool = True, failures: bool = True) -> Result:
    rng = random.Random(seed)
    if peaks_readable is None:
        peaks_readable = rng.random() < 0.7
    world = World(rng, [WEBCAM, ARRAY, SHOKZ], [SHOKZ, SPK, HPUSB], SHOKZ, SHOKZ, peaks_readable)
    _base_sessions(world)
    cfg = AudioConfig()
    ctl = Ctl(SHOKZ, SHOKZ)
    clock = [0.0]
    runner = _runner(ctl, world, cfg, clock)
    res = Result("normal", seed)

    # conversation script: (until_t, who) with long legitimately silent stretches
    script: list[tuple[int, str]] = []
    t = 0
    if rng.random() < 0.5:  # waiting room / lobby: nobody talks for 2-5 min
        t = rng.randint(120, 300)
        script.append((t, "none"))
    while t < duration_s:
        kind = rng.choices(["dialog", "present", "hold", "listen", "muted"], [6, 1, 1, 1, 1])[0]
        length = {"dialog": rng.randint(60, 600), "present": rng.randint(300, 900), "hold": rng.randint(60, 400),
                  "listen": rng.randint(120, 900), "muted": rng.randint(300, 1200)}[kind]
        t += length
        script.append((t, kind))

    def who(now: int) -> str:
        for until, kind in script:
            if now < until:
                return kind
        return "dialog"

    # timed events: (start, end, apply, undo)
    events: list[tuple[int, int, Any, Any]] = []

    def add_session(s: Sess) -> tuple[Any, Any]:
        return (lambda: world.sessions.append(s), lambda: world.sessions.remove(s) if s in world.sessions else None)

    def set_active(match: Any, value: bool, peak: Any = None) -> tuple[Any, Any]:
        saved: list[tuple[Sess, bool, Any]] = []

        def do() -> None:
            for s in world.sessions:
                if match(s):
                    saved.append((s, s.active, s.peak))
                    s.active = value
                    if peak is not None:
                        s.peak = peak

        def undo() -> None:
            for s, a, p in saved:
                s.active, s.peak = a, p
            saved.clear()

        return do, undo

    for _ in range(rng.randint(5, 25)):  # Teams notification sounds on the speakers (secondary ringer)
        st = rng.randint(0, duration_s - 5)
        do, undo = add_session(Sess(E_RENDER, SPK, TEAMS, True, rng.uniform(0.1, 0.6)))
        events.append((st, st + rng.randint(1, 2), do, undo))
    for _ in range(rng.randint(0, 2)):  # ringtone of a second incoming call
        st = rng.randint(0, duration_s - 40)
        do, undo = add_session(Sess(E_RENDER, SPK, TEAMS, True, rng.uniform(0.1, 0.6)))
        events.append((st, st + rng.randint(15, 35), do, undo))
    for _ in range(rng.randint(0, 2)):  # screen sharing with computer sound (loopback session on the speakers)
        st = rng.randint(0, duration_s - 60)
        do, undo = add_session(Sess(E_RENDER, SPK, TEAMS, True, rng.choice([None, 0.0, 0.2])))
        events.append((st, st + rng.randint(300, 1200), do, undo))
    for _ in range(rng.randint(0, 2)):  # second Teams window / pre-join screen: mic preview on the webcam
        st = rng.randint(0, duration_s - 130)
        en = st + rng.randint(30, 120)
        do, undo = add_session(Sess(E_CAPTURE, WEBCAM, TEAMS_WEBVIEW, True, 0.0))
        events.append((st, en, do, undo))
        do, undo = add_session(Sess(E_RENDER, SPK, TEAMS_WEBVIEW, True, 0.0))
        events.append((st, en, do, undo))
    for _ in range(rng.randint(0, 20)):  # system sounds / a video in the browser on the speakers (not Teams)
        st = rng.randint(0, duration_s - 200)
        do, undo = add_session(Sess(E_RENDER, SPK, rng.choice([SYSTEM, BROWSER]), True, 0.3))
        events.append((st, st + rng.randint(1, 180), do, undo))
    for _ in range(rng.randint(0, 6)):  # Teams restarts a stream (device settings, noise suppression)
        st = rng.randint(0, duration_s - 5)
        flow = rng.choice([E_CAPTURE, E_RENDER])
        do, undo = set_active(lambda s, f=flow: s.pid == TEAMS and s.flow == f and s.name == SHOKZ and s.active, False)
        events.append((st, st + rng.randint(1, 3), do, undo))
    flap_times: list[tuple[int, int, bool]] = []
    if flaps:
        for _ in range(rng.randint(0, 4)):  # Bluetooth profile flap: the headset vanishes for a moment
            st = rng.randint(10, duration_s - 10)
            flap_times.append((st, st + rng.choice([1, 1, 2, 2, 3]), rng.random() < 0.5))

    for sec in range(duration_s):
        now = float(sec)
        clock[0] = ctl.t = now
        for st, en, do, undo in events:
            if sec == st:
                do()
            if sec == en:
                undo()
        world.hidden = set()
        for st, en, kills in flap_times:
            if st <= sec < en:
                world.hidden = {SHOKZ}
                if kills and sec == st:
                    for track, dev in ctl.devices.items():
                        if dev.name == SHOKZ:
                            ctl.dead_at.setdefault(track, now)
        world.def_cap = ARRAY if SHOKZ in world.hidden else SHOKZ
        world.def_ren = SPK if SHOKZ in world.hidden else SHOKZ
        mode = who(sec)
        r = rng.random()
        if mode == "dialog":
            remote, user = r < 0.45, 0.45 <= r < 0.9
        elif mode == "present":
            remote, user = r < 0.01, r >= 0.05
        elif mode == "listen":
            remote, user = r < 0.85, r >= 0.97
        elif mode == "muted":  # the user is muted and silent; the remote side talks now and then
            remote, user = r < 0.3, False
        else:  # hold / lobby: silence on both sides
            remote, user = False, False
        world.remote_talking = remote
        for track, loud in (("mic", user), ("remote", remote)):
            dev = ctl.devices[track]
            if loud and track not in ctl.dead_at and dev.name == SHOKZ and SHOKZ not in world.hidden:
                ctl.last_loud[track] = now
                if track == "mic":
                    ctl.mic_loud.append(now)
        ctl.mic_loud = [x for x in ctl.mic_loud if now - x < 40]
        # one-probe read failures
        world.fail_list, world.skip_list, world.fail_sessions = set(), set(), set()
        if failures:
            if rng.random() < 0.02:
                world.fail_list = {rng.choice([E_CAPTURE, E_RENDER])}
            if rng.random() < 0.02:
                world.skip_list = {rng.choice([E_CAPTURE, E_RENDER])}
            if rng.random() < 0.03:
                world.fail_sessions = {eid(rng.choice([E_CAPTURE, E_RENDER]), rng.choice([SHOKZ, SPK]))}
        runner.step()
    guard = runner._guard
    assert guard is not None
    res.switches = list(ctl.switch_log)
    for _t, _track, _name, by in ctl.switch_log:
        if by == "reopen-dead":  # the stream died with the flap: opening the same device again is right
            res.reopens += 1
        else:
            res.false_switches += 1
    res.alerts = [(e["t"], e["track"], e.get("detail", "")) for e in guard.events if e["action"] == "alert"]
    guard.finish(duration_s)
    res.missing = {k: list(v) for k, v in guard.missing.items() if v}
    res.probes, res.light_probes = runner.probes, runner.light_probes
    return res


# ---------------------------------------------------------------------------------------------------------
# the incident: the headset connects mid-call, Teams moves capture and render to it
# ---------------------------------------------------------------------------------------------------------
def incident(seed: int, duration_s: int = 600, peaks_readable: bool = True, follow: bool = True,
             fixed: bool = False, switch_fails: bool = False) -> Result:
    rng = random.Random(seed)
    world = World(rng, [WEBCAM, ARRAY, MAGIC], [SPK, HPUSB], MAGIC, SPK, peaks_readable)
    world.sessions = [Sess(E_CAPTURE, MAGIC, TEAMS, True, 0.0), Sess(E_RENDER, SPK, TEAMS, True, "speech"),
                      Sess(E_RENDER, SPK, TEAMS, False), Sess(E_RENDER, HPUSB, TEAMS, False)]
    cfg = AudioConfig()
    cfg.follow_call_app = follow
    if fixed:
        cfg.loopback_device = SPK
    ctl = Ctl(MAGIC, SPK)
    if switch_fails:
        ctl.fail_switch = {SHOKZ}
    clock = [0.0]
    runner = _runner(ctl, world, cfg, clock)
    res = Result("incident", seed)
    connect = rng.randint(30, 300)
    moved = connect + rng.randint(1, 3)
    for sec in range(duration_s):
        now = float(sec)
        clock[0] = ctl.t = now
        if sec == connect:
            world.capture.append(SHOKZ)
            world.render.append(SHOKZ)
            world.sessions += [Sess(E_RENDER, SHOKZ, TEAMS, False), Sess(E_RENDER, SHOKZ, TEAMS, False)]
        if sec == moved:  # Teams moves capture and render to the headset
            for s in world.sessions:
                s.active = False
            world.sessions += [Sess(E_CAPTURE, SHOKZ, TEAMS, True, 0.0), Sess(E_RENDER, SHOKZ, TEAMS, True, "speech")]
            world.def_cap = world.def_ren = SHOKZ
        r = rng.random()
        remote, user = r < 0.45, 0.45 <= r < 0.9
        world.remote_talking = remote
        call_on = SHOKZ if sec >= moved else None
        for track, loud in (("mic", user), ("remote", remote)):
            dev = ctl.devices[track]
            where = (SHOKZ if call_on else (MAGIC if track == "mic" else SPK))
            # a mic in the room still hears the user (the Magic Sound mic picks up the voice)
            hears = dev.name == where or (track == "mic" and dev.name in (MAGIC, SHOKZ))
            if loud and hears:
                ctl.last_loud[track] = now
                if track == "mic":
                    ctl.mic_loud.append(now)
        ctl.mic_loud = [x for x in ctl.mic_loud if now - x < 40]
        runner.step()
        if sec >= moved:
            if res.first_switch_after_move is None and any(n == SHOKZ and tr == "remote" for _t, tr, n, _b in ctl.switch_log):
                res.first_switch_after_move = now - moved
            g = runner._guard
            if res.first_alert_after_move is None and g is not None and "remote" in g.alerts:
                res.first_alert_after_move = now - moved
    guard = runner._guard
    assert guard is not None
    res.switches = list(ctl.switch_log)
    res.alerts = [(e["t"], e["track"], e.get("detail", "")) for e in guard.events if e["action"] == "alert"]
    guard.finish(duration_s)
    res.missing = {k: list(v) for k, v in guard.missing.items() if v}
    return res


# ---------------------------------------------------------------------------------------------------------
# review of 0.4.4: the call moves although no device is added and no Windows default changes (the cheap
# check every 2 s sees nothing), Teams restarts with new PIDs, a new Teams helper process takes over
# ---------------------------------------------------------------------------------------------------------
TEAMS_NEW, TEAMS_HELPER = 5011, 5012


def moved(seed: int, kind: str = "render", follow: bool = True, duration_s: int = 2400) -> Result:
    """The headset is there from the start and Teams uses it; at a random moment Teams moves:

    * ``render``: only the sound, to the dock (the user picks another speaker in Teams);
    * ``both``: microphone to the webcam and sound to the dock;
    * ``restart``: Teams restarts with NEW process ids on the same headset (must move nothing);
    * ``restart_move``: Teams restarts with new process ids and comes back on webcam + dock;
    * ``helper``: a NEW Teams child process (not in the cached process family) takes over on webcam + dock.

    The process family comes from the real :class:`callrec.audio.endpoints.FamilyCache` (fake process list)."""
    from callrec.audio.endpoints import FamilyCache

    rng = random.Random(seed)
    world = World(rng, [WEBCAM, ARRAY, SHOKZ], [SHOKZ, SPK, HPUSB], SHOKZ, SHOKZ, rng.random() < 0.7)
    _base_sessions(world)
    rows = [(1, 0, "System"), (TEAMS, 1, "ms-teams.exe"), (TEAMS_WEBVIEW, TEAMS, "msedgewebview2.exe"),
            (SYSTEM, 1, "audiodg.exe"), (BROWSER, 1, "chrome.exe")]
    clock = [0.0]
    cache = FamilyCache(rows=lambda: list(rows), clock=lambda: clock[0])
    world.topology = lambda: read_topology(world.api(), ["ms-teams.exe"], family_cache=cache)  # type: ignore[method-assign]
    cfg = AudioConfig()
    cfg.follow_call_app = follow
    ctl = Ctl(SHOKZ, SHOKZ)
    runner = _runner(ctl, world, cfg, clock)
    res = Result(f"moved-{kind}", seed)
    at = rng.randint(120, duration_s - 300)
    mic_at, ren_at = SHOKZ, SHOKZ
    for sec in range(duration_s):
        now = float(sec)
        clock[0] = ctl.t = now
        if sec == at:
            if kind in ("restart", "restart_move", "helper"):
                pid = TEAMS_HELPER if kind == "helper" else TEAMS_NEW
                if kind == "helper":
                    rows.append((TEAMS_HELPER, TEAMS, "ms-teams.exe"))
                else:  # the old Teams is gone, the new one starts
                    rows[:] = [r for r in rows if r[0] not in (TEAMS, TEAMS_WEBVIEW)] + [(TEAMS_NEW, 1, "ms-teams.exe")]
                    world.sessions = [s for s in world.sessions if s.pid not in (TEAMS, TEAMS_WEBVIEW)]
                for s in world.sessions:
                    if s.pid in (TEAMS, TEAMS_WEBVIEW):
                        s.active = False
                mic_at, ren_at = (SHOKZ, SHOKZ) if kind == "restart" else (WEBCAM, HPUSB)
                world.sessions += [Sess(E_CAPTURE, mic_at, pid, True, 0.0), Sess(E_RENDER, ren_at, pid, True, "speech")]
            else:
                ren_at = HPUSB
                mic_at = WEBCAM if kind == "both" else SHOKZ
                for s in world.sessions:
                    if s.pid == TEAMS and s.active and (s.flow == E_RENDER or kind == "both"):
                        s.active = False
                world.sessions.append(Sess(E_RENDER, HPUSB, TEAMS, True, "speech"))
                if kind == "both":
                    world.sessions.append(Sess(E_CAPTURE, WEBCAM, TEAMS, True, 0.0))
        r = rng.random()
        remote, user = r < 0.45, 0.45 <= r < 0.9
        world.remote_talking = remote
        for track, loud in (("mic", user), ("remote", remote)):
            dev = ctl.devices[track]
            where = mic_at if track == "mic" else ren_at
            hears = dev.name == where or (track == "mic" and dev.name in (SHOKZ, WEBCAM))
            if loud and hears:
                ctl.last_loud[track] = now
                if track == "mic":
                    ctl.mic_loud.append(now)
        ctl.mic_loud = [x for x in ctl.mic_loud if now - x < 40]
        runner.step()
        if sec >= at and kind != "restart":
            g = runner._guard
            if res.first_switch_after_move is None and any(n == ren_at and tr == "remote" and t >= at
                                                           for t, tr, n, _b in ctl.switch_log):
                res.first_switch_after_move = now - at
            if res.first_alert_after_move is None and g is not None and "remote" in g.alerts:
                res.first_alert_after_move = now - at
    guard = runner._guard
    assert guard is not None
    res.switches = list(ctl.switch_log)
    res.false_switches = sum(1 for t, _tr, _n, _b in ctl.switch_log if kind == "restart" or t < at)
    res.alerts = [(e["t"], e["track"], e.get("detail", "")) for e in guard.events if e["action"] == "alert"]
    guard.finish(duration_s)
    res.missing = {k: list(v) for k, v in guard.missing.items() if v}
    res.probes, res.light_probes = runner.probes, runner.light_probes
    return res


def moved_report(n: int) -> list[str]:
    out = []
    for kind in ("render", "both", "restart_move", "helper", "restart"):
        for follow in (True, False):
            lat_sw, lat_al, false_sw, false_al, probes = [], [], 0, 0, []
            for seed in range(n):
                r = moved(seed, kind, follow)
                probes.append(r.probes)
                if r.first_switch_after_move is not None:
                    lat_sw.append(r.first_switch_after_move)
                if r.first_alert_after_move is not None:
                    lat_al.append(r.first_alert_after_move)
                false_sw += r.false_switches
                if kind == "restart":
                    false_al += len(r.alerts)

            def rng_(v: list[float]) -> str:
                return f"{min(v):.0f}-{max(v):.0f} s (n={len(v)})" if v else "never"
            extra = f", false switches {false_sw}, warnings {false_al}" if kind == "restart" else ""
            out.append(f"moved/{kind}, follow {'on' if follow else 'off'}: switch {rng_(lat_sw)}, "
                       f"warning {rng_(lat_al)}{extra}, full reads/40 min {min(probes)}-{max(probes)}")
    return out


def main(argv: list[str]) -> int:
    n = int(argv[1]) if len(argv) > 1 else 300
    tot_sw = tot_al = tot_re = 0
    worst: list[str] = []
    for seed in range(n):
        r = normal_call(seed)
        tot_sw += r.false_switches
        tot_al += len(r.alerts)
        tot_re += r.reopens
        if r.false_switches or r.alerts:
            worst.append(f"seed {seed}: switches={r.switches} alerts={r.alerts}")
    print(f"normal call, {n} x 1 h: false switches {tot_sw}, false warnings {tot_al}, "
          f"reopens after a dead stream {tot_re}")
    for line in worst[:10]:
        print("  ", line)
    for label, kw in (("incident, peaks readable", {}), ("incident, peak meter unavailable", {"peaks_readable": False}),
                      ("incident, follow off", {"follow": False}), ("incident, output fixed", {"fixed": True}),
                      ("incident, switch fails", {"switch_fails": True})):
        lat_sw, lat_al = [], []
        for seed in range(min(n, 100)):
            r = incident(seed, **kw)  # type: ignore[arg-type]
            if r.first_switch_after_move is not None:
                lat_sw.append(r.first_switch_after_move)
            if r.first_alert_after_move is not None:
                lat_al.append(r.first_alert_after_move)
        def rng_(v: list[float]) -> str:
            return f"{min(v):.0f}-{max(v):.0f} s (n={len(v)})" if v else "never"
        print(f"{label}: switch after move {rng_(lat_sw)}, warning after move {rng_(lat_al)}")
    for line in moved_report(min(n, 100)):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

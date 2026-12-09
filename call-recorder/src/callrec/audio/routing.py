"""Which devices to record: where the call app (Teams) actually captures and renders - pure logic.

Up to 0.4.2 the remote side was recorded from the Windows *default* render device for
communications unless Teams had an ACTIVE render session at the very moment of the start, and the
choice was never revisited. A headset connected after the start (Teams moves capture and render to
it) left the recorder on the now silent built-in speakers for the rest of the call.

0.4.3 (design (b) of the incident analysis, see README "Gerätewahl"):

* :func:`plan` chooses both endpoints from a :class:`Topology` (all active endpoints, the
  communications defaults and every audio session of the call-app process family, with state and,
  where readable, the session's peak meter). An ACTIVE call-app session decides; with several,
  the one paired with the other direction (same physical device: the part in brackets of the
  friendly name, e.g. "Kopfhörer (OpenRun Pro 2 by Shokz)" / "Headset (OpenRun Pro 2 by Shokz)"),
  then the endpoint recorded so far (no flapping on a notification sound), then one with sound,
  then the communications default. Without an active session: an idle session paired with the other
  direction, else the communications default - exactly the 0.4.1/0.4.2 rule.
* :class:`RouteGuard` re-evaluates this during the recording (every probe, about 2 s) and asks for a
  switch when the call app has been seen on another endpoint twice in a row; it raises the
  prominent warnings ("Gegenseite wird nicht aufgenommen – Ton läuft über …") from the tracks'
  signal, and keeps the history (switches, warnings, missing intervals) for meta.json.

Nothing here touches Windows; :mod:`callrec.audio.endpoints` reads the topology,
:mod:`callrec.routeguard` drives the guard and the controller switches the streams.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

E_RENDER, E_CAPTURE = 0, 1
TRACK_FLOW = {"mic": E_CAPTURE, "remote": E_RENDER}
TRACK_NAMES = {"mic": "Mikrofon", "remote": "Gegenseite"}
PEAK_SOUND = 0.003  # session peak meter (0..1) above about -50 dBFS: the call is producing sound
CONFIRM_OBSERVATIONS = 2  # the call app must be seen on another endpoint this many probes in a row
# ... and this many when the recorded endpoint is still the same physical device as where the call app
# captures/renders in the OTHER direction (the call evidently still runs there: a restart of one of Teams'
# streams for a second or two, with a ringtone or a screen share active elsewhere, must not move it)
CONFIRM_OBSERVATIONS_ANCHORED = 5
SWITCH_BACKOFF_S = 20.0  # after a failed switch, wait this long before trying the same target again
CONVERSATION_WINDOW_S = 30.0
CONVERSATION_MIN_S = 8.0  # loud seconds on the mic track within the window = a conversation is going on
SIGNAL_BACK_S = 2.0  # a track that was loud within this many seconds has a signal
DEAD_STREAM_S = 3.0  # a stream that stopped delivering this long (device removed) is replaced


@dataclass(frozen=True)
class Endpoint:
    id: str
    name: str
    flow: int


@dataclass(frozen=True)
class CallSession:
    """An audio session of the call app (or a process it started) on one endpoint."""

    flow: int
    endpoint_id: str
    endpoint: str
    process: str
    pid: int
    active: bool
    peak: float | None = None  # session peak meter, None = not readable

    @property
    def sounding(self) -> bool:
        return self.active and self.peak is not None and self.peak >= PEAK_SOUND

    def describe(self) -> str:
        state = "aktiv" if self.active else "ruhend"
        level = f", Pegel {self.peak:.3f}" if self.peak is not None and self.active else ""
        return f"{self.process} (PID {self.pid}) auf {self.endpoint} – {state}{level}"


@dataclass
class Topology:
    endpoints: dict[int, list[Endpoint]] = field(default_factory=dict)  # flow -> active endpoints (Windows order)
    defaults: dict[int, str] = field(default_factory=dict)  # flow -> communications default id
    sessions: list[CallSession] = field(default_factory=list)
    complete: bool = True  # False: an endpoint/session could not be read
    app_running: bool = True  # a process of the call app runs
    unlisted: set[int] = field(default_factory=set)  # flows whose endpoint list failed or skipped a device
    unreadable: set[str] = field(default_factory=set)  # endpoint ids whose sessions could not be read

    def reliable_for(self, *endpoint_ids: str) -> bool:
        """Both endpoint lists were read in full and the sessions of these endpoints, too: only such a
        picture may move a recording (a read that failed half-way never switches)."""
        return not self.unlisted and not any(e and e in self.unreadable for e in endpoint_ids)

    def name(self, eid: str) -> str:
        for eps in self.endpoints.values():
            for e in eps:
                if e.id == eid:
                    return e.name
        for s in self.sessions:
            if s.endpoint_id == eid:
                return s.endpoint
        return ""

    def present(self, eid: str) -> bool:
        return any(e.id == eid for eps in self.endpoints.values() for e in eps)

    def of(self, flow: int, active: bool | None = None) -> list[CallSession]:
        return [s for s in self.sessions if s.flow == flow and (active is None or s.active == active)]

    def order(self, flow: int) -> list[str]:
        ids = [e.id for e in self.endpoints.get(flow, [])]
        for s in self.sessions:
            if s.flow == flow and s.endpoint_id not in ids:
                ids.append(s.endpoint_id)
        return ids


def device_key(name: str) -> str:
    """The physical device of an endpoint friendly name: "Kopfhörer (OpenRun Pro 2 by Shokz)" ->
    "openrun pro 2 by shokz". Windows composes the friendly name from the endpoint name and the
    device description in brackets ("Speakers (XYZ Audio Adapter)", PKEY_Device_FriendlyName);
    duplicates get a "2- " prefix. Empty when the name has no bracket part."""
    i = name.find("(")
    if i < 0:
        return ""
    inner = name[i + 1:].strip()
    if inner.endswith(")"):
        inner = inner[:-1]
    inner = re.sub(r"^\d+\s*-\s*", "", inner.strip())
    return re.sub(r"\s+", " ", inner).casefold()


def paired(name_a: str, name_b: str) -> bool:
    ka, kb = device_key(name_a), device_key(name_b)
    return bool(ka) and ka == kb


@dataclass(frozen=True)
class Pick:
    endpoint_id: str
    name: str
    source: str  # call_app | call_app_idle | default | fixed | none
    why: str = ""

    @property
    def certain(self) -> bool:
        """Decided by an ACTIVE session of the call app (or fixed by the user)."""
        return self.source in ("call_app", "fixed")

    def to_dict(self) -> dict[str, str]:
        return {"endpoint_id": self.endpoint_id, "name": self.name, "source": self.source, "why": self.why}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().casefold()


def _fixed(topo: Topology, flow: int, wanted: str) -> Pick:
    w = _norm(wanted)
    eps = topo.endpoints.get(flow, [])
    found = next((e for e in eps if _norm(e.name) == w), None) or next((e for e in eps if w and w in _norm(e.name)), None)
    if found is None:
        return Pick("", wanted, "fixed", "in den Einstellungen festgelegt (Gerät derzeit nicht vorhanden)")
    return Pick(found.id, found.name, "fixed", "in den Einstellungen festgelegt")


def pick(flow: int, topo: Topology, *, pair_with: str = "", current: str = "") -> Pick | None:
    """The endpoint the call app uses for ``flow`` (see the module docstring for the order)."""
    order = topo.order(flow)
    pos = {eid: i for i, eid in enumerate(order)}
    default = topo.defaults.get(flow, "")
    what = "gibt hier aus" if flow == E_RENDER else "nimmt hier auf"
    active = topo.of(flow, active=True)
    if active:
        ids = list(dict.fromkeys(s.endpoint_id for s in active))

        def rank(eid: str) -> tuple[int, int, int, int, int]:
            name = topo.name(eid)
            return (int(bool(pair_with) and paired(name, pair_with)), int(eid == current),
                    int(any(s.sounding for s in active if s.endpoint_id == eid)), int(eid == default),
                    -pos.get(eid, 999))

        eid = max(ids, key=rank)
        return Pick(eid, topo.name(eid), "call_app", f"Teams {what}")
    idle = list(dict.fromkeys(s.endpoint_id for s in topo.of(flow, active=False)))
    if pair_with:
        for eid in idle:
            if paired(topo.name(eid), pair_with) and topo.present(eid):
                return Pick(eid, topo.name(eid), "call_app_idle", "Teams hat hier eine ruhende Sitzung (gleiches Gerät)")
    if current and current in idle and topo.present(current):
        return Pick(current, topo.name(current), "call_app_idle", "Teams hat hier eine ruhende Sitzung")
    if default:
        return Pick(default, topo.name(default), "default", "Windows-Standardgerät für Kommunikation")
    return None


@dataclass
class RoutePlan:
    mic: Pick | None
    remote: Pick | None
    auto_mic: Pick | None  # what "auto" would choose (for the warning when a device is fixed)
    auto_remote: Pick | None
    mismatches: list[str] = field(default_factory=list)

    def get(self, track: str) -> Pick | None:
        return self.mic if track == "mic" else self.remote

    def auto(self, track: str) -> Pick | None:
        return self.auto_mic if track == "mic" else self.auto_remote

    def preview_line(self) -> str:
        """ "Mikrofon: …, Gegenseite: … (Teams gibt hier aus)" for the start prompt / recording bar."""
        def one(p: Pick | None, what: str) -> str:
            if p is None:
                return f"{what}: Windows-Standard"
            tag = {"call_app": " (Teams gibt hier aus)" if what == "Gegenseite" else " (Teams nimmt hier auf)",
                   "call_app_idle": " (Teams-Gerät)", "default": " (Windows-Standard)", "fixed": " (fest eingestellt)"}
            return f"{what}: {p.name or '?'}{tag.get(p.source, '')}"

        return f"{one(self.mic, 'Mikrofon')} · {one(self.remote, 'Gegenseite')}"

    def to_dict(self) -> dict[str, Any]:
        return {"mic": self.mic.to_dict() if self.mic else None,
                "remote": self.remote.to_dict() if self.remote else None,
                "mismatches": list(self.mismatches)}


def plan(topo: Topology, mic_pref: str = "auto", out_pref: str = "auto", *,
         current_mic: str = "", current_remote: str = "") -> RoutePlan:
    """Both endpoints. ``*_pref``: "auto" or a device name from the settings (respected, but a
    mismatch with where the call app captures/renders is reported)."""
    cur_remote_name = topo.name(current_remote) if current_remote else ""
    a_mic = pick(E_CAPTURE, topo, pair_with=cur_remote_name, current=current_mic)
    a_remote = pick(E_RENDER, topo, pair_with=a_mic.name if a_mic else "", current=current_remote)
    if a_mic is not None and not a_mic.certain and a_remote is not None and a_remote.certain:
        a_mic = pick(E_CAPTURE, topo, pair_with=a_remote.name, current=current_mic) or a_mic
    mic_fixed = mic_pref.strip().lower() not in ("", "auto")
    out_fixed = out_pref.strip().lower() not in ("", "auto")
    fixed_mic = _fixed(topo, E_CAPTURE, mic_pref) if mic_fixed else None
    fixed_out = _fixed(topo, E_RENDER, out_pref) if out_fixed else None
    notes: list[str] = []
    if fixed_mic is not None and a_mic is not None and a_mic.certain and fixed_mic.endpoint_id != a_mic.endpoint_id:
        notes.append(f"Teams nimmt über „{a_mic.name}“ auf, eingestellt ist „{fixed_mic.name}“.")
    if fixed_out is not None and a_remote is not None and a_remote.certain \
            and fixed_out.endpoint_id != a_remote.endpoint_id:
        notes.append(f"Teams gibt über „{a_remote.name}“ aus, eingestellt ist „{fixed_out.name}“.")
    mic = fixed_mic or a_mic
    remote = fixed_out or a_remote
    return RoutePlan(mic, remote, a_mic, a_remote, notes)


# ---------------------------------------------------------------------------
# the guard during a recording (pure state machine, no clocks or threads of its own)
# ---------------------------------------------------------------------------
@dataclass
class Switch:
    track: str  # "mic" | "remote"
    endpoint_id: str
    name: str
    reason: str  # German, for the log/meta
    by: str = "automatic"  # automatic | user


@dataclass
class Alert:
    track: str
    headline: str
    detail: str
    target_id: str = ""  # where the call app is - "Umschalten" switches there
    target_name: str = ""
    kind: str = "silence"  # silence (cleared by a signal) | mismatch (fixed device: cleared when Teams is back on it)

    @property
    def can_switch(self) -> bool:
        return bool(self.target_id)


@dataclass
class Observation:
    elapsed_s: float
    silent_s: dict[str, float]  # seconds since each track was last loud
    mic_talk_s: float  # loud seconds on the mic track within the last CONVERSATION_WINDOW_S
    dead_s: dict[str, float] = field(default_factory=dict)  # seconds a track's stream delivers nothing
    topology: Topology | None = None  # None = not probed this round / unknown
    probe_failed: bool = False  # a topology read was due but failed (as opposed to: no probing at all)


@dataclass
class RouteGuard:
    """Decides switches and warnings for one recording.

    ``current`` = {track: (endpoint id, name)} as recorded now; ``auto`` = {track: bool} - only
    "auto" tracks are switched on their own; fixed ones get a warning with "Umschalten"."""

    current: dict[str, tuple[str, str]]
    auto: dict[str, bool]
    follow: bool = True
    alert_after_s: float = 25.0
    wall: Callable[[], datetime] = field(default=lambda: datetime.now(UTC), repr=False)
    events: list[dict[str, Any]] = field(default_factory=list)
    missing: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: {"mic": [], "remote": []})
    alerts: dict[str, Alert] = field(default_factory=dict)
    _seen: dict[str, tuple[str, int, float]] = field(default_factory=dict)  # track -> (eid, count, first elapsed)
    _pending: dict[str, str] = field(default_factory=dict)  # track -> target id of a switch in progress
    _failed: dict[tuple[str, str], float] = field(default_factory=dict)  # (track, eid) -> elapsed of the failure
    _open_gap: dict[str, float] = field(default_factory=dict)  # track -> elapsed the missing part began
    _evidence: dict[str, int] = field(default_factory=dict)  # track -> rounds in a row with evidence of a wrong device
    last_plan: RoutePlan | None = None

    # -- bookkeeping ----------------------------------------------------------------------------
    def _event(self, elapsed: float, action: str, track: str, **kw: Any) -> None:
        entry = {"at": self.wall().astimezone().isoformat(timespec="seconds"), "t": round(elapsed, 1),
                 "action": action, "track": track}
        entry.update({k: v for k, v in kw.items() if v not in (None, "")})
        self.events.append(entry)

    def _open(self, track: str, start: float) -> None:
        if track not in self._open_gap:
            self._open_gap[track] = max(0.0, start)

    def _close(self, track: str, end: float, why: str) -> None:
        start = self._open_gap.pop(track, None)
        if start is None:
            return
        if end - start >= 1.0:
            self.missing[track].append({"from_s": round(start, 1), "to_s": round(end, 1), "why": why})

    def finish(self, elapsed: float) -> None:
        for track in list(self._open_gap):
            self._close(track, elapsed, "bis zum Ende der Aufnahme")

    # -- the controller reports the outcome of a switch -------------------------------------------
    def switched(self, sw: Switch, ok: bool, elapsed: float, message: str = "") -> None:
        self._pending.pop(sw.track, None)
        old = self.current.get(sw.track, ("", ""))
        if ok:
            self.current[sw.track] = (sw.endpoint_id, sw.name)
            self._seen.pop(sw.track, None)
            self._event(elapsed, "switch", sw.track, **{"from": old[1], "to": sw.name, "by": sw.by,
                                                       "detail": sw.reason})
            self._close(sw.track, elapsed, f"umgeschaltet auf {sw.name}")
            self.alerts.pop(sw.track, None)
        else:
            self._failed[(sw.track, sw.endpoint_id)] = elapsed
            self._event(elapsed, "switch_failed", sw.track, **{"from": old[1], "to": sw.name, "detail": message})

    def pending(self, track: str) -> bool:
        return track in self._pending

    def confirming(self) -> bool:
        """A move of the call app or a silence warning is being confirmed (seen in fewer than the needed
        reads in a row): the next reads should follow quickly (0.4.4 adaptive interval)."""
        return bool(self._seen) or bool(self._evidence)

    # -- one round --------------------------------------------------------------------------------
    def update(self, obs: Observation) -> list[Switch]:
        out: list[Switch] = []
        topo = obs.topology
        el = obs.elapsed_s
        plan_now: RoutePlan | None = None
        if topo is not None:
            plan_now = plan(topo, current_mic=self.current["mic"][0], current_remote=self.current["remote"][0])
            self.last_plan = plan_now
        # a read that failed half-way (an endpoint list or the sessions of a recorded endpoint) never moves
        # the recording; and while a switch runs (a new PortAudio initialisation stops BOTH streams) the
        # other track is not judged either
        decide = topo is not None and topo.reliable_for(self.current["mic"][0], self.current["remote"][0]) \
            and not self._pending
        if decide and topo is not None:
            for track in ("mic", "remote"):
                cid = self.current[track][0]
                if cid and not topo.present(cid) and obs.dead_s.get(track, 0.0) <= 0.0:
                    decide = False  # not listed, but our stream on it runs: a glitch of the listing
        for track in ("mic", "remote"):
            if topo is None or not decide:  # switches and mismatch state stay as they are
                self._silence_check(track, obs, topo if decide else None, plan_now if decide else None,
                                    held=topo is None and obs.probe_failed or topo is not None)
                continue
            cur_id = self.current[track][0]
            target = plan_now.auto(track) if plan_now is not None else None
            if not cur_id and target is not None and _norm(target.name) == _norm(self.current[track][1]):
                cur_id = target.endpoint_id  # endpoint id was not resolvable at the start: same device by name
                self.current[track] = (cur_id, self.current[track][1])
            dead =obs.dead_s.get(track, 0.0) >= DEAD_STREAM_S
            # 1) the call app uses another endpoint (seen CONFIRM_OBSERVATIONS times in a row)
            want = None
            if target is not None and target.endpoint_id and target.endpoint_id != cur_id and topo is not None:
                # gone: the stream died, or the endpoint is no longer listed AND the stream says so too (a
                # stream that still runs proves the device is there - a listing glitch moves nothing)
                gone = dead or (bool(cur_id) and not topo.present(cur_id) and obs.dead_s.get(track, 0.0) > 0.0)
                # render: only while a call runs (Teams captures) - a ringtone on the "secondary ringer"
                # before the call is joined must not move the recording away from the headset
                in_call = track == "mic" or any(s.active for s in topo.of(E_CAPTURE))
                if (target.certain and (in_call or gone)) or gone:
                    want = target
            elif dead and target is not None and target.endpoint_id == cur_id and topo is not None and topo.present(cur_id):
                want = target  # stream died, device still there (Bluetooth profile switch ...): open it again
            if want is None:
                self._seen.pop(track, None)
                old = self.alerts.get(track)
                if old is not None and old.kind == "mismatch":
                    self.alerts.pop(track)
                    self._event(el, "alert_cleared", track, detail="Teams nutzt wieder das aufgenommene Gerät")
            else:
                eid, n, first = self._seen.get(track, ("", 0, el))
                self._seen[track] = (want.endpoint_id, n + 1 if eid == want.endpoint_id else 1,
                                     first if eid == want.endpoint_id else el)
            seen = self._seen.get(track)
            need = CONFIRM_OBSERVATIONS
            if want is not None and want.endpoint_id != cur_id and not dead \
                    and self._anchored(track, topo, cur_id, want.endpoint_id):
                need = CONFIRM_OBSERVATIONS_ANCHORED
            confirmed = seen is not None and seen[1] >= need
            if want is not None and confirmed and seen is not None:
                if track == "remote" or self.silent(obs, track) >= SIGNAL_BACK_S or dead:
                    # a dead stream stopped recording when it died, not when the guard first noticed it
                    self._open(track, min(seen[2], el - obs.dead_s.get(track, 0.0)) if dead else seen[2])
                failed_at = self._failed.get((track, want.endpoint_id))
                backoff = failed_at is not None and el - failed_at < SWITCH_BACKOFF_S
                reopen = want.endpoint_id == cur_id
                if (self.auto.get(track, True) or reopen) and self.follow and not self.pending(track) and not backoff:
                    why = ("Gerät getrennt – " if dead else "") + f"Teams {'gibt' if track == 'remote' else 'nimmt'} " \
                          f"jetzt über „{want.name}“ {'aus' if track == 'remote' else 'auf'}"
                    if reopen:
                        why = f"Stream ausgefallen – „{want.name}“ neu geöffnet"
                    sw = Switch(track, want.endpoint_id, want.name, why)
                    self._pending[track] = want.endpoint_id
                    out.append(sw)
                elif not self.pending(track) and not reopen:
                    self._raise(track, el, want.endpoint_id, want.name, fixed=not self.auto.get(track, True),
                                kind="mismatch")
            # 2) the track is silent although the call produces sound / a conversation runs
            self._silence_check(track, obs, topo, plan_now)
        return out

    @staticmethod
    def _anchored(track: str, topo: Topology, cur_id: str, target_id: str) -> bool:
        """The recorded endpoint is the same device as an endpoint the call app is ACTIVE on in the other
        direction, the target is not."""
        other = E_RENDER if track == "mic" else E_CAPTURE
        names = [s.endpoint for s in topo.of(other, active=True)]
        cur, tgt = topo.name(cur_id), topo.name(target_id)
        return bool(cur) and topo.present(cur_id) and any(paired(cur, n) for n in names) \
            and not any(paired(tgt, n) for n in names)

    @staticmethod
    def silent(obs: Observation, track: str) -> float:
        return float(obs.silent_s.get(track, 0.0))

    def _silence_check(self, track: str, obs: Observation, topo: Topology | None, p: RoutePlan | None,
                       held: bool = False) -> None:
        """``held``: no usable picture this round (a read failed): no new warning, the count of rounds with
        evidence stays as it is (only a signal coming back ends a warning)."""
        el = obs.elapsed_s
        silent = self.silent(obs, track)
        if silent < SIGNAL_BACK_S:  # signal (back): warning over, a missing part ends here
            self._evidence.pop(track, None)
            if track in self.alerts and self.alerts[track].kind == "silence":
                self.alerts.pop(track)
                self._event(el, "alert_cleared", track, detail="Signal wieder vorhanden")
            seen = self._seen.get(track)
            if not self.pending(track) and not (seen is not None and seen[1] >= CONFIRM_OBSERVATIONS):
                self._close(track, max(0.0, el - silent), "Signal wieder vorhanden")
            return
        if held:
            return
        if self.pending(track) or silent < self.alert_after_s:
            self._evidence.pop(track, None)
            return
        if track in self.alerts and self.alerts[track].kind == "mismatch":
            return
        cur_id, cur_name = self.current[track]
        target = p.auto(track) if p is not None else None
        elsewhere = target is not None and target.certain and target.endpoint_id != cur_id \
            and not (topo is not None and self._anchored(track, topo, cur_id, target.endpoint_id)
                     and self._seen.get(track, ("", 0, 0.0))[1] < CONFIRM_OBSERVATIONS_ANCHORED)
        if track == "remote":
            # evidence that the call's sound goes somewhere else than the recorded endpoint:
            # * Teams renders elsewhere (the plan), or produces sound (readable peak) on another endpoint;
            # * Teams' session HERE produces sound, but the loopback hears nothing;
            # * a conversation runs on the mic - only when there is no picture of the sessions at all (no
            #   probing) or Teams renders nowhere here during a call; with Teams rendering right here a
            #   silent remote side is just silent (the user presents, hold, waiting room)
            # (sound of Teams on another endpoint counts only while Teams renders nothing here: its ringtones
            # and notification sounds go to the "secondary ringer" while the call itself plays here)
            here_active = topo is not None and any(s.active and s.endpoint_id == cur_id for s in topo.of(E_RENDER))
            here_sound = topo is not None and any(s.sounding for s in topo.of(E_RENDER) if s.endpoint_id == cur_id)
            other_sound = topo is not None and not here_active \
                and any(s.sounding and s.endpoint_id != cur_id for s in topo.of(E_RENDER))
            if topo is None:
                talk_counts = True
            else:
                in_call = any(s.active for s in topo.of(E_CAPTURE))
                talk_counts = in_call and not here_active
            conversation = obs.mic_talk_s >= CONVERSATION_MIN_S and talk_counts
            evidence = elsewhere or other_sound or here_sound or conversation
            strong = elsewhere or here_sound
        else:
            # another active capture of Teams (a second window's pre-join preview) counts only while Teams
            # captures nothing on the recorded microphone
            here_active = topo is not None and any(s.active and s.endpoint_id == cur_id for s in topo.of(E_CAPTURE))
            other_capture = topo is not None and not here_active \
                and any(s.active and s.endpoint_id != cur_id for s in topo.of(E_CAPTURE))
            evidence = elsewhere or other_capture
            strong = elsewhere
        if not evidence:
            self._evidence.pop(track, None)
            return
        # seen in two rounds in a row (a notification sound lasts one probe); evidence that only holds while
        # Teams has no active session on the recorded endpoint needs about 10 s (Teams restarting one of its
        # streams leaves it without one for a second or two)
        self._evidence[track] = self._evidence.get(track, 0) + 1
        need = CONFIRM_OBSERVATIONS if strong or topo is None else CONFIRM_OBSERVATIONS_ANCHORED
        if self._evidence[track] < need and track not in self.alerts:
            return
        if elsewhere and target is not None:
            self._raise(track, el, target.endpoint_id, target.name, start=el - silent)
        else:
            self._raise(track, el, "", "", start=el - silent, quiet_for=silent, here=cur_name)

    def _raise(self, track: str, el: float, target_id: str, target_name: str, *, fixed: bool = False,
               start: float | None = None, quiet_for: float = 0.0, here: str = "", kind: str = "silence") -> None:
        if target_id:
            if track == "remote":
                head = f"Gegenseite wird nicht aufgenommen – Ton läuft über {target_name}"
                detail = (f"Aufgenommen wird „{self.current[track][1]}“. "
                          + ("Das Gerät ist in den Einstellungen fest eingestellt. " if fixed else "")
                          + "„Umschalten“ nimmt ab sofort dort auf.")
            else:
                head = f"Mikrofon wird nicht aufgenommen – Teams nimmt über {target_name} auf"
                detail = (f"Aufgenommen wird „{self.current[track][1]}“. "
                          + ("Das Gerät ist in den Einstellungen fest eingestellt. " if fixed else "")
                          + "„Umschalten“ nimmt ab sofort dort auf.")
        else:
            secs = int(quiet_for)
            if track == "remote":
                head = f"Gegenseite seit {secs} s still – wird sie aufgenommen?"
                detail = (f"Aufgenommen wird „{here}“, es kommt dort kein Ton an, obwohl der Call läuft. Ausgabegerät "
                          "in Teams prüfen (Teams › Einstellungen › Geräte).")
            else:
                head = f"Mikrofon seit {secs} s still – wird es aufgenommen?"
                detail = f"Aufgenommen wird „{here}“; Teams nimmt über ein anderes Mikrofon auf."
        new = Alert(track, head, detail, target_id, target_name, kind=kind)
        old = self.alerts.get(track)
        if start is not None:
            self._open(track, start)
        if old is None or old.target_id != new.target_id:
            self._event(el, "alert", track, detail=head)
        self.alerts[track] = new

    # -- for the UI and meta.json -----------------------------------------------------------------
    def info(self) -> dict[str, Any]:
        return {"events": list(self.events),
                "missing": {k: list(v) for k, v in self.missing.items() if v},
                "devices": {t: {"endpoint_id": c[0], "name": c[1]} for t, c in self.current.items()}}


def missing_text(missing: dict[str, list[dict[str, Any]]] | None, fmt: Callable[[float], str]) -> list[str]:
    """ "Gegenseite fehlt von 00:01:02 bis 00:01:08 (umgeschaltet auf …)" lines for transcript/details."""
    out: list[str] = []
    for track in ("remote", "mic"):
        for gap in (missing or {}).get(track) or []:
            try:
                a, b = float(gap["from_s"]), float(gap["to_s"])
            except (KeyError, TypeError, ValueError):
                continue
            why = f" ({gap['why']})" if gap.get("why") else ""
            out.append(f"{TRACK_NAMES[track]} fehlt von {fmt(a)} bis {fmt(b)}{why}")
    return out

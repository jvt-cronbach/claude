"""Read-only access to Windows audio endpoints and sessions - never an ``IAudioClient``, never a stream.

What a call of this module does on Windows (pycaw 20260927 / comtypes 1.5.0 interfaces):

* ``IMMDeviceEnumerator::GetDefaultAudioEndpoint`` / ``GetDevice`` / ``EnumAudioEndpoints`` and
  ``IMMDevice::GetId`` / ``GetState`` - the MMDevice API of the audio endpoint builder service;
* ``IMMDevice::OpenPropertyStore(STGM_READ)`` + ONE ``GetValue(PKEY_Device_FriendlyName)`` - not
  the full property-store read of ``pycaw.AudioUtilities.CreateDevice`` (which reads every key);
* ``IMMDevice::Activate(IAudioSessionManager2)`` + ``IAudioSessionEnumerator`` + per session
  ``IAudioSessionControl2::GetProcessId`` / ``GetState`` - the session list of the audio service.

None of these opens the device for capture: no ``IAudioClient`` is activated, so no audio engine
stream and no capture APO (e.g. a microphone-array effect) is started. PortAudio (PyAudioWPatch)
by contrast activates an ``IAudioClient`` on every endpoint when it is initialised - that only
happens at a recording start and on the explicit "Geräte prüfen" (see :mod:`callrec.audio.wasapi`).

A :class:`CoreAudio` object belongs to the thread that created it (COM single-threaded apartment):
every thread that probes creates its own and calls :meth:`CoreAudio.release` before ending.
Every public call is counted in :data:`callrec.audio.registry.API_COUNTER`.
"""

from __future__ import annotations

import contextlib
import logging
import sys
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from callrec.audio.registry import API_COUNTER

log = logging.getLogger(__name__)

E_RENDER, E_CAPTURE = 0, 1
E_CONSOLE, E_MULTIMEDIA, E_COMMUNICATIONS = 0, 1, 2
DEVICE_STATE_ACTIVE = 0x1
SESSION_ACTIVE = 1  # AudioSessionStateActive
ROLE_NAMES = {E_CONSOLE: "console", E_MULTIMEDIA: "multimedia", E_COMMUNICATIONS: "communications"}

# never two session probes at the same time (detection, auto-stop, recording start, diagnostics)
PROBE_LOCK = threading.Lock()


@dataclass(frozen=True)
class EndpointInfo:
    id: str
    name: str
    state: int
    flow: int

    @property
    def active(self) -> bool:
        return self.state == DEVICE_STATE_ACTIVE


@dataclass(frozen=True)
class SessionInfo:
    pid: int
    state: int  # 0 inactive, 1 active, 2 expired
    peak: float | None = None  # session peak meter 0..1 (only when asked for, None = not readable)


def friendly_name_key() -> Any:
    from comtypes import GUID
    from pycaw.api.mmdeviceapi.depend.structures import PROPERTYKEY

    key = PROPERTYKEY()
    key.fmtid = GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}")
    key.pid = 14  # PKEY_Device_FriendlyName
    return key


class CoreAudio:
    """Read-only Core Audio access for one thread (COM must be initialised in it)."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Nur unter Windows verfügbar")
        from pycaw.pycaw import AudioUtilities

        API_COUNTER.add("CoCreateInstance(MMDeviceEnumerator)")
        self._enum: Any = AudioUtilities.GetDeviceEnumerator()
        self._devices: dict[str, Any] = {}
        self._managers: dict[str, Any] = {}
        self.skipped: dict[int, int] = {}  # flow -> devices the last list_endpoints() could not read

    # -- endpoints -----------------------------------------------------------
    def _device(self, endpoint_id: str) -> Any:
        dev = self._devices.get(endpoint_id)
        if dev is None:
            dev = self._enum.GetDevice(endpoint_id)
            self._devices[endpoint_id] = dev
        return dev

    def default_id(self, flow: int, role: int) -> str | None:
        API_COUNTER.add("GetDefaultAudioEndpoint")
        try:
            dev = self._enum.GetDefaultAudioEndpoint(flow, role)
        except Exception:  # E_NOTFOUND: no device of that flow at all
            return None
        if dev is None:
            return None
        eid = str(dev.GetId())
        self._devices[eid] = dev
        return eid

    def state(self, endpoint_id: str) -> int:
        API_COUNTER.add("GetState", endpoint_id)
        return int(self._device(endpoint_id).GetState())

    def friendly_name(self, endpoint_id: str) -> str:
        API_COUNTER.add("FriendlyName", endpoint_id)
        return self._name_of(self._device(endpoint_id))

    @staticmethod
    def _name_of(dev: Any) -> str:
        store = dev.OpenPropertyStore(0)  # STGM_READ
        value = store.GetValue(friendly_name_key())
        try:
            return str(value.GetValue() or "")
        finally:
            with contextlib.suppress(Exception):
                value.clear()

    def list_endpoints(self, flow: int, state_mask: int = DEVICE_STATE_ACTIVE) -> list[EndpointInfo]:
        """Endpoints of ``flow`` with their friendly names (one property each)."""
        API_COUNTER.add("EnumAudioEndpoints")
        out: list[EndpointInfo] = []
        coll = self._enum.EnumAudioEndpoints(flow, state_mask)
        self.skipped[flow] = 0
        for i in range(int(coll.GetCount())):
            try:
                dev = coll.Item(i)
                eid = str(dev.GetId())
                self._devices[eid] = dev
                out.append(EndpointInfo(eid, self._name_of(dev), int(dev.GetState()), flow))
            except Exception as exc:  # a device vanishing while listed
                log.debug("Endpunkt %s nicht lesbar: %s", i, exc)
                self.skipped[flow] += 1
        return out

    # -- sessions ------------------------------------------------------------
    def sessions(self, endpoint_id: str, peaks: bool = False) -> list[SessionInfo]:
        """All audio sessions on one endpoint (PID and state). ``peaks``: also the peak meter of each
        ACTIVE session (``IAudioMeterInformation`` queried from the session control - read-only, no
        stream; None where the interface is not offered)."""
        from pycaw.pycaw import IAudioSessionControl2, IAudioSessionManager2

        API_COUNTER.add("Sessions", endpoint_id)
        mgr = self._managers.get(endpoint_id)
        if mgr is None:
            import comtypes

            iface = self._device(endpoint_id).Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
            mgr = iface.QueryInterface(IAudioSessionManager2)
            self._managers[endpoint_id] = mgr
        enum = mgr.GetSessionEnumerator()
        out = []
        for i in range(int(enum.GetCount())):
            ctl = enum.GetSession(i)
            if ctl is None:
                continue
            c2 = ctl.QueryInterface(IAudioSessionControl2)
            state = int(c2.GetState())
            peak = self._peak(ctl) if peaks and state == SESSION_ACTIVE else None
            out.append(SessionInfo(int(c2.GetProcessId()), state, peak))
        return out

    @staticmethod
    def _peak(ctl: Any) -> float | None:
        try:
            from pycaw.pycaw import IAudioMeterInformation

            return float(ctl.QueryInterface(IAudioMeterInformation).GetPeakValue())
        except Exception:  # E_NOINTERFACE or a vanishing session: unknown
            return None

    def forget(self, endpoint_id: str) -> None:
        self._devices.pop(endpoint_id, None)
        self._managers.pop(endpoint_id, None)

    def release(self) -> None:
        self._managers.clear()
        self._devices.clear()
        self._enum = None


# -- processes (no audio API) -----------------------------------------------------------------------
def _norm(name: str) -> str:
    n = name.strip().lower()
    return n[:-4] if n.endswith(".exe") else n


def call_app_family(names: Iterable[str], procs: Iterable[tuple[int, int, str]] | None = None,
                    depth: int = 4) -> dict[int, str]:
    """PIDs of the call app's processes and of the processes they started (up to ``depth`` levels):
    {pid: "ms-teams.exe" | "msedgewebview2.exe (gestartet von ms-teams.exe)"}. One process listing,
    no audio API. ``procs`` = (pid, ppid, name) for tests."""
    want = {_norm(n) for n in names if n.strip()}
    if not want:
        return {}
    if procs is None:
        import psutil

        rows = []
        for p in psutil.process_iter(["pid", "ppid", "name"]):
            info = p.info
            rows.append((int(info.get("pid") or 0), int(info.get("ppid") or 0), str(info.get("name") or "")))
    else:
        rows = list(procs)
    children: dict[int, list[tuple[int, str]]] = {}
    roots: dict[int, str] = {}
    for pid, ppid, name in rows:
        children.setdefault(ppid, []).append((pid, name))
        if _norm(name) in want:
            roots[pid] = name
    family = dict(roots)
    frontier = [(pid, name) for pid, name in roots.items()]
    for _ in range(depth):
        nxt = []
        for parent, pname in frontier:
            root_name = pname.split(" (gestartet von ")[-1].rstrip(")") if "gestartet von" in pname else pname
            for pid, name in children.get(parent, []):
                if pid in family or pid == parent:
                    continue
                family[pid] = f"{name} (gestartet von {root_name})"
                nxt.append((pid, family[pid]))
        frontier = nxt
    return family


# -- the whole picture: where does the call app capture and render? (recording start, during a recording,
#    "audio-status --live") ---------------------------------------------------------------------------
def read_topology(api: Any, process_names: Iterable[str], family: dict[int, str] | None = None,
                  peaks: bool = True) -> Any:
    """:class:`callrec.audio.routing.Topology` from ``api`` (a :class:`CoreAudio` or a fake): the active
    capture and render endpoints, both communications defaults and every session of the call app's
    process family (with state and peak meter). Errors of single devices make it incomplete, never fail.
    Only during a recording, at its start and on explicit diagnostics - never in idle."""
    from callrec.audio.routing import CallSession, Endpoint, Topology

    API_COUNTER.add("Topology")
    fam = family if family is not None else call_app_family(process_names)
    topo = Topology(app_running=bool(fam))
    for flow in (E_CAPTURE, E_RENDER):
        try:
            topo.endpoints[flow] = [Endpoint(e.id, e.name, flow) for e in api.list_endpoints(flow)]
            if (getattr(api, "skipped", None) or {}).get(flow):  # a device could not be read: list incomplete
                topo.unlisted.add(flow)
                topo.complete = False
        except Exception as exc:
            log.debug("Endpunkte (flow=%s) nicht lesbar: %s", flow, exc)
            topo.endpoints[flow] = []
            topo.unlisted.add(flow)
            topo.complete = False
        try:
            topo.defaults[flow] = api.default_id(flow, E_COMMUNICATIONS) or ""
        except Exception:
            topo.defaults[flow] = ""
        if not fam:
            continue
        for ep in topo.endpoints[flow]:
            try:
                infos = api.sessions(ep.id, peaks=peaks)
            except Exception as exc:  # a device vanishing (Bluetooth): incomplete, never "gone"
                log.debug("Sitzungen von %s nicht lesbar: %s", ep.name, exc)
                topo.complete = False
                topo.unreadable.add(ep.id)
                with contextlib.suppress(Exception):
                    api.forget(ep.id)
                continue
            for si in infos:
                if si.pid in fam and si.state in (0, SESSION_ACTIVE):
                    topo.sessions.append(CallSession(flow, ep.id, ep.name, fam[si.pid], si.pid,
                                                     si.state == SESSION_ACTIVE, si.peak))
    return topo


def topology_now(process_names: Iterable[str], timeout: float = 6.0) -> Any:
    """One topology read in a short-lived thread with its own COM apartment (start prompt, diagnostics).
    None off Windows, on error or timeout. Holds :data:`PROBE_LOCK` (never two probes at once)."""
    if sys.platform != "win32":
        return None
    out: dict[str, Any] = {}
    names = list(process_names)

    def work() -> None:
        from callrec.audio.wasapi import com_initialized

        if not PROBE_LOCK.acquire(timeout=timeout / 2):
            return
        try:
            with com_initialized():
                api = CoreAudio()
                try:
                    out["topo"] = read_topology(api, names)
                finally:
                    api.release()
        except Exception as exc:  # noqa: BLE001
            log.info("Geräte der Anruf-App nicht ermittelbar: %s", exc)
        finally:
            PROBE_LOCK.release()

    t = threading.Thread(target=work, name="topology", daemon=True)
    t.start()
    t.join(timeout)
    return out.get("topo")

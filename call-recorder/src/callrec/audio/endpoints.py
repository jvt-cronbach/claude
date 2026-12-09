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
        # friendly names do not change while an endpoint exists: read once per endpoint (0.4.4; up to
        # 0.4.3 every probe opened the property store of every endpoint)
        self._names: dict[str, str] = {}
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
        name = self._names.get(endpoint_id)
        if name is None:
            API_COUNTER.add("FriendlyName", endpoint_id)
            name = self._names[endpoint_id] = self._name_of(self._device(endpoint_id))
        return name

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
                name = self._names.get(eid)
                if name is None:
                    API_COUNTER.add("FriendlyName", eid)
                    name = self._names[eid] = self._name_of(dev)
                out.append(EndpointInfo(eid, name, int(dev.GetState()), flow))
            except Exception as exc:  # a device vanishing while listed
                log.debug("Endpunkt %s nicht lesbar: %s", i, exc)
                self.skipped[flow] += 1
        return out

    def endpoint_ids(self, flow: int, state_mask: int = DEVICE_STATE_ACTIVE) -> list[str]:
        """Only the ids (no property store): the light probe during a recording."""
        API_COUNTER.add("EnumAudioEndpoints")
        coll = self._enum.EnumAudioEndpoints(flow, state_mask)
        out = []
        for i in range(int(coll.GetCount())):
            with contextlib.suppress(Exception):
                dev = coll.Item(i)
                eid = str(dev.GetId())
                self._devices[eid] = dev
                out.append(eid)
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
        self._names.pop(endpoint_id, None)

    def release(self) -> None:
        self._managers.clear()
        self._devices.clear()
        self._names.clear()
        self._enum = None


# -- processes (no audio API) -----------------------------------------------------------------------
def _norm(name: str) -> str:
    n = name.strip().lower()
    return n[:-4] if n.endswith(".exe") else n


def process_rows() -> list[tuple[int, int, str]]:
    """(pid, ppid, exe name) of every process. Windows: ONE ``CreateToolhelp32Snapshot`` (pid, parent and
    exe name of all processes in one system call, ~1 ms). psutil's ``process_iter(["ppid", "name"])``
    instead opens every process and checks its creation time on each listing (measured 15 ms CPU per
    listing for 500 processes on Linux; more on Windows) - it is only the fallback."""
    if sys.platform == "win32":
        try:
            return [(pid, ppid, name) for pid, ppid, name, _threads in toolhelp_snapshot()]
        except Exception:  # noqa: BLE001
            log.debug("Prozessliste über Toolhelp nicht lesbar", exc_info=True)
    import psutil

    rows = []
    for p in psutil.process_iter(["pid", "ppid", "name"]):
        info = p.info
        rows.append((int(info.get("pid") or 0), int(info.get("ppid") or 0), str(info.get("name") or "")))
    return rows


def toolhelp_snapshot() -> list[tuple[int, int, str, int]]:
    """Windows: (pid, ppid, exe name, thread count) of every process from one Toolhelp snapshot."""
    import ctypes
    from ctypes import wintypes

    class ProcessEntry32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessEntry32W)]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == wintypes.HANDLE(-1).value:
        raise OSError("CreateToolhelp32Snapshot fehlgeschlagen")
    out: list[tuple[int, int, str, int]] = []
    try:
        e = ProcessEntry32W()
        e.dwSize = ctypes.sizeof(ProcessEntry32W)
        ok = k.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out.append((int(e.th32ProcessID), int(e.th32ParentProcessID), str(e.szExeFile), int(e.cntThreads)))
            ok = k.Process32NextW(snap, ctypes.byref(e))
    finally:
        k.CloseHandle(snap)
    return out


class FamilyCache:
    """The call app's process family for the probes DURING a recording (route guard and auto-stop).

    Up to 0.4.3 both probes listed every process on every probe (every 2 s and every 3 s). The family
    changes rarely: it is listed again when it is older than ``max_age_s``, when the names change, or
    when a session belongs to a PID the last listing did not know (a new Teams process) - at most every
    ``unknown_refresh_s``. ``listings`` counts the process listings (budget tests, ``callrec perf``)."""

    def __init__(self, rows: Any = None, clock: Any = None, max_age_s: float = 60.0,
                 unknown_refresh_s: float = 10.0) -> None:
        import time

        self.rows = rows or process_rows
        self.clock = clock or time.monotonic
        self.max_age_s = max_age_s
        self.unknown_refresh_s = unknown_refresh_s
        self.listings = 0
        self._lock = threading.Lock()
        self._names: tuple[str, ...] = ()
        self._family: dict[int, str] = {}
        self._known: set[int] = set()
        self._at = float("-inf")

    def _refresh(self, names: tuple[str, ...]) -> None:
        rows = list(self.rows())
        self.listings += 1
        API_COUNTER.add("ProcessList")
        self._family = call_app_family(names, rows)
        self._known = {r[0] for r in rows}
        self._names = names
        self._at = self.clock()

    def get(self, names: Iterable[str], session_pids: Iterable[int] = ()) -> dict[int, str]:
        key = tuple(sorted(_norm(n) for n in names if n.strip()))
        with self._lock:
            now = self.clock()
            if key != self._names or now - self._at >= self.max_age_s or any(p not in self._known for p in session_pids) and now - self._at >= self.unknown_refresh_s:
                self._refresh(key)
            return dict(self._family)

    def clear(self) -> None:
        with self._lock:
            self._at = float("-inf")
            self._names = ()


FAMILY = FamilyCache()


def call_app_family(names: Iterable[str], procs: Iterable[tuple[int, int, str]] | None = None,
                    depth: int = 4) -> dict[int, str]:
    """PIDs of the call app's processes and of the processes they started (up to ``depth`` levels):
    {pid: "ms-teams.exe" | "msedgewebview2.exe (gestartet von ms-teams.exe)"}. One process listing,
    no audio API. ``procs`` = (pid, ppid, name) for tests."""
    want = {_norm(n) for n in names if n.strip()}
    if not want:
        return {}
    rows = process_rows() if procs is None else list(procs)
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
                  peaks: bool = True, family_cache: FamilyCache | None = None) -> Any:
    """:class:`callrec.audio.routing.Topology` from ``api`` (a :class:`CoreAudio` or a fake): the active
    capture and render endpoints, both communications defaults and every session of the call app's
    process family (with state and peak meter). Errors of single devices make it incomplete, never fail.
    Only during a recording, at its start and on explicit diagnostics - never in idle.
    ``family_cache`` (during a recording): the family from :class:`FamilyCache` instead of a listing."""
    from callrec.audio.routing import CallSession, Endpoint, Topology

    API_COUNTER.add("Topology")
    names = list(process_names)
    if family is not None:
        fam = family
    elif family_cache is not None:
        fam = family_cache.get(names)
    else:
        fam = call_app_family(names)
    topo = Topology(app_running=bool(fam))
    raw: list[tuple[int, Any, Any]] = []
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
            raw.extend((flow, ep, si) for si in infos)
    if family is None and family_cache is not None and raw:
        fam = family_cache.get(names, [si.pid for _f, _e, si in raw])  # a new Teams process: listed again
    for flow, ep, si in raw:
        if si.pid in fam and si.state in (0, SESSION_ACTIVE):
            topo.sessions.append(CallSession(flow, ep.id, ep.name, fam[si.pid], si.pid,
                                             si.state == SESSION_ACTIVE, si.peak))
    return topo


def light_signature(api: Any) -> tuple[Any, ...]:
    """Endpoint ids per flow and both communications defaults (no names, no sessions)."""
    API_COUNTER.add("LightProbe")
    eps = []
    for flow in (E_CAPTURE, E_RENDER):
        eps.append((flow, tuple(sorted(api.endpoint_ids(flow)))))
    defaults = tuple((flow, api.default_id(flow, E_COMMUNICATIONS) or "") for flow in (E_CAPTURE, E_RENDER))
    return tuple(eps), defaults


def light_signature_of(topo: Any) -> tuple[Any, ...]:
    """The same signature from a full topology (to compare with the next light read)."""
    eps = tuple((flow, tuple(sorted(e.id for e in topo.endpoints.get(flow, [])))) for flow in (E_CAPTURE, E_RENDER))
    defaults = tuple((flow, topo.defaults.get(flow, "")) for flow in (E_CAPTURE, E_RENDER))
    return eps, defaults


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

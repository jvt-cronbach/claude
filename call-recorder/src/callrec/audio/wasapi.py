"""WASAPI capture via PyAudioWPatch, default-device lookup via pycaw (Windows only).

Everything Windows-specific is imported lazily inside functions so that this
module can be imported (and type-checked) on any platform.

PortAudio is only initialised here (:class:`WasapiBackend`): at a recording start and on the
explicit "Geräte prüfen". Its initialisation activates an ``IAudioClient`` on every endpoint
(PortAudio's WASAPI host API reads each device's mix format), so it never runs in idle, at the
app start or when the settings open - device NAMES come from :mod:`callrec.audio.endpoints`.
Every initialise/open/close/terminate holds :data:`callrec.audio.registry.PA_LOCK` and is tracked
in :data:`callrec.audio.registry.REGISTRY`.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from callrec.audio.capture import DataCallback, DeviceSpec
from callrec.audio.devices import base_name, map_endpoint
from callrec.audio.registry import API_COUNTER, PA_LOCK, REGISTRY
from callrec.detect import match_call_process

log = logging.getLogger(__name__)

# Windows Core Audio constants (also in pycaw.constants)
E_RENDER = 0
E_CAPTURE = 1
E_COMMUNICATIONS = 2
DEVICE_STATE_ACTIVE = 0x1


class WasapiUnavailable(RuntimeError):
    pass


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WasapiUnavailable("Audioaufnahme ist nur unter Windows verfügbar.")


@contextlib.contextmanager
def com_initialized() -> Iterator[None]:
    """COM must be initialised in every thread that calls pycaw."""
    import comtypes

    comtypes.CoInitialize()
    try:
        yield
    finally:
        comtypes.CoUninitialize()


def default_endpoint_name(flow: int, role: int = E_COMMUNICATIONS) -> tuple[str, str] | None:
    """(friendly name, endpoint id) of the Windows default device for ``role`` (one property read)."""
    _require_windows()
    from callrec.audio.endpoints import CoreAudio

    try:
        api = CoreAudio()
        eid = api.default_id(flow, role)
        if not eid:
            return None
        return api.friendly_name(eid), eid
    except Exception:
        log.exception("Standardgerät (flow=%s, role=%s) nicht ermittelbar", flow, role)
        return None


def endpoint_names(timeout: float = 8.0) -> tuple[list[str], list[str]]:
    """Friendly names of the active capture and render endpoints for the settings and the setup
    checklist - without PortAudio and without ``IAudioClient`` (see :mod:`callrec.audio.endpoints`).
    Runs in its own short-lived thread (own COM apartment). ([], []) off Windows or on error."""
    if sys.platform != "win32":
        return [], []
    out: dict[str, Any] = {}

    def work() -> None:
        from callrec.audio.endpoints import CoreAudio

        try:
            with com_initialized():
                api = CoreAudio()
                try:
                    out["mics"] = [e.name for e in api.list_endpoints(E_CAPTURE)]
                    out["outs"] = [e.name for e in api.list_endpoints(E_RENDER)]
                    for flow, key in ((E_CAPTURE, "def_mic"), (E_RENDER, "def_out")):
                        eid = api.default_id(flow, E_COMMUNICATIONS)
                        out[key] = api.friendly_name(eid) if eid else ""
                finally:
                    api.release()
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=work, name="endpoint-names", daemon=True)
    t.start()
    t.join(timeout)
    if "error" in out:
        log.warning("Geräteliste nicht verfügbar: %s", out["error"])
    return list(out.get("mics") or []), list(out.get("outs") or [])


def communication_defaults(timeout: float = 8.0, lists: bool = False) -> dict[str, Any]:
    """For the setup checklist without PortAudio: {"mic": name, "out": name, "mics": [...],
    "outs": [...]} from the endpoint API (names only). ``lists=False``: only the two communications
    defaults are read (with "auto" devices nothing else is needed - no other endpoint is looked at)."""
    if sys.platform != "win32":
        raise WasapiUnavailable("Nur unter Windows prüfbar.")
    out: dict[str, Any] = {}

    def work() -> None:
        from callrec.audio.endpoints import CoreAudio

        try:
            with com_initialized():
                api = CoreAudio()
                try:
                    for flow, key in ((E_CAPTURE, "mic"), (E_RENDER, "out")):
                        eid = api.default_id(flow, E_COMMUNICATIONS)
                        out[key] = api.friendly_name(eid) if eid else ""
                    if lists:
                        out["mics"] = [e.name for e in api.list_endpoints(E_CAPTURE)]
                        out["outs"] = [e.name for e in api.list_endpoints(E_RENDER)]
                finally:
                    api.release()
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=work, name="endpoint-defaults", daemon=True)
    t.start()
    t.join(timeout)
    if "error" in out:
        raise WasapiUnavailable(str(out["error"]))
    if "mic" not in out:
        raise WasapiUnavailable("Windows hat die Geräteliste nicht rechtzeitig geliefert.")
    return out


def _legacy_default_endpoint_name(flow: int, role: int) -> tuple[str, str] | None:
    """0.4.1's :func:`default_endpoint_name` (pycaw ``AudioUtilities.CreateDevice``) - fallback only."""
    from pycaw.pycaw import AudioUtilities

    try:
        dev = AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(flow, role)
        wrapped = AudioUtilities.CreateDevice(dev)
    except Exception:
        log.exception("Standardgerät (flow=%s, role=%s) nicht ermittelbar", flow, role)
        return None
    if wrapped is None:
        return None
    return str(wrapped.FriendlyName or ""), str(wrapped.id or "")


@dataclass(frozen=True)
class CallAppSession:
    """An audio session of the call app (or a helper process it started) on a capture endpoint."""

    endpoint: str
    process: str  # e.g. "ms-teams.exe" or "msedgewebview2.exe (gestartet von ms-teams.exe)"
    pid: int
    active: bool  # AudioSessionStateActive (the app is capturing right now)
    endpoint_id: str = ""

    def describe(self) -> str:
        return f"{self.process} (PID {self.pid}) auf {self.endpoint}"


def _ancestor_names(proc: Any, limit: int = 4) -> list[str]:
    names: list[str] = []
    try:
        for parent in proc.parents()[:limit]:
            with contextlib.suppress(Exception):
                names.append(str(parent.name()))
    except Exception:
        pass
    return names


def call_app_sessions(flow: int, process_names: set[str] | list[str],
                      errors: list[str] | None = None) -> list[CallAppSession]:
    """All audio sessions (active or not) of the configured call app on ALL active endpoints of ``flow``.

    A full scan: only at a recording start (to record the device Teams uses) and, during a
    recording, as a fallback while Teams was not seen on the recording's endpoint - never in idle.
    Must run in a thread with COM initialised (:func:`com_initialized`). Errors for single
    devices/sessions are skipped (devices come and go, e.g. Bluetooth profile switches) and, if
    ``errors`` is given, noted there - the result is then possibly incomplete."""
    _require_windows()
    from pycaw.pycaw import AudioUtilities, IAudioSessionControl2
    from pycaw.utils import AudioSession

    API_COUNTER.add("FullScan")
    found: list[CallAppSession] = []
    for dev in AudioUtilities.GetAllDevices(flow, DEVICE_STATE_ACTIVE):
        if dev is None:
            continue
        try:
            enum = dev.AudioSessionManager.GetSessionEnumerator()
            count = enum.GetCount()
        except Exception as exc:
            if errors is not None:
                errors.append(f"Gerät: {exc}")
            continue
        for i in range(count):
            try:
                ctl = enum.GetSession(i)
                if ctl is None:
                    continue
                session = AudioSession(ctl.QueryInterface(IAudioSessionControl2))
                state = int(session.State)
            except Exception as exc:
                if errors is not None:
                    errors.append(f"Sitzung: {exc}")
                continue
            try:
                proc = session.Process
                if proc is None:
                    continue
                matched = match_call_process(str(proc.name()), _ancestor_names(proc), process_names)
                if matched is None:
                    continue
                found.append(CallAppSession(str(dev.FriendlyName), matched, int(proc.pid),
                                            state == 1, str(getattr(dev, "id", "") or "")))  # 1 = active
            except Exception:
                continue
    return found


def endpoints_with_active_session(flow: int, process_names: set[str]) -> list[str]:
    """Friendly names of endpoints on which one of ``process_names`` (or a helper process started
    by one of them) has an *active* audio session."""
    names: list[str] = []
    for s in call_app_sessions(flow, process_names):
        if s.active and s.endpoint not in names:
            names.append(s.endpoint)
    return names


class _PaStream:
    def __init__(self, stream: Any, desc: str) -> None:
        self._stream = stream
        self._closed = False
        self._rid = REGISTRY.add("stream", desc, self.stop)

    def start(self) -> None:
        with PA_LOCK:
            self._stream.start_stream()

    def stop(self) -> None:
        with PA_LOCK:  # the check inside the lock: two threads (stop path, watchdog) never close twice
            if self._closed:
                return
            try:
                if self._stream.is_active():
                    self._stream.stop_stream()
            except Exception:
                log.debug("Stream nicht anhaltbar (Gerät weg?)", exc_info=True)
            finally:
                self._closed = True
                REGISTRY.remove(self._rid)
                self._stream.close()

    def is_active(self) -> bool:
        return not self._closed and bool(self._stream.is_active())


class WasapiBackend:
    """CaptureBackend implementation for Windows: one PortAudio initialisation, closed exactly once.

    Use as a context manager (``with WasapiBackend() as b``) or call :meth:`close` in ``finally``."""

    PROBE_WAIT_S = 5.0  # longest wait for another thread's session probe at a recording start

    def __init__(self, teams_processes: list[str] | None = None) -> None:
        _require_windows()
        import pyaudiowpatch as pyaudio

        self._pyaudio = pyaudio
        self.teams_processes = set(teams_processes or [])
        self._closed = False
        self._streams: list[_PaStream] = []
        # endpoints the auto-stop probes during the recording: the mic's endpoint and where Teams was active
        self.probe_endpoints: list[str] = []
        self.teams_endpoint: tuple[str, str] | None = None  # (id, name) Teams was active on at the start
        self.route_plan: Any = None  # callrec.audio.routing.RoutePlan of the start (None = 0.4.2 resolution)
        self.topology: Any = None
        with PA_LOCK:
            if REGISTRY.pa_active:
                if any(r.kind == "stream" for r in REGISTRY.live()):
                    # open streams = a recording of this process runs (or is starting/stopping): never
                    # close them. A second initialisation is merely reference counted (as up to 0.4.1).
                    log.warning("PortAudio ist bereits initialisiert und Streams sind offen - nichts geschlossen")
                else:
                    # PortAudio is reference counted: a leftover initialisation would keep the device list
                    # of back then (a headset plugged in since would be missing) - close it first
                    REGISTRY.force_close_all("Vor neuer PortAudio-Initialisierung")
            API_COUNTER.add("Pa_Initialize")
            self._pa = pyaudio.PyAudio()
            REGISTRY.note_init()
            self._rid = REGISTRY.add("backend", "PortAudio (WASAPI)", self.close)

    def __enter__(self) -> WasapiBackend:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- enumeration ---------------------------------------------------
    def _wasapi_devices(self) -> list[dict[str, Any]]:
        return list(self._pa.get_device_info_generator_by_host_api(host_api_type=self._pyaudio.paWASAPI))

    @staticmethod
    def _spec(info: dict[str, Any], kind: str) -> DeviceSpec:
        return DeviceSpec(
            id=str(info["index"]),
            name=str(info["name"]),
            sample_rate=int(info["defaultSampleRate"]),
            channels=max(1, int(info["maxInputChannels"])),
            kind=kind,
        )

    def capture_devices(self) -> list[DeviceSpec]:
        return [
            self._spec(i, "mic")
            for i in self._wasapi_devices()
            if int(i["maxInputChannels"]) > 0 and not i.get("isLoopbackDevice", False)
        ]

    def loopback_devices(self) -> list[DeviceSpec]:
        return [self._spec(i, "loopback") for i in self._pa.get_loopback_device_info_generator()]

    def render_device_names(self) -> list[str]:
        return [base_name(d.name) for d in self.loopback_devices()]

    # -- resolution ----------------------------------------------------
    def _endpoints(self, flow: int) -> tuple[dict[str, str], str]:
        """({friendly name: endpoint id} of the active endpoints, communications default name)."""
        from callrec.audio.endpoints import CoreAudio

        by_name: dict[str, str] = {}
        default = ""
        try:
            with com_initialized():
                api = CoreAudio()
                try:
                    try:  # the default first: it decides the device; the list only feeds the auto-stop probe
                        eid = api.default_id(flow, E_COMMUNICATIONS)
                        default = api.friendly_name(eid) if eid else ""
                    except Exception:
                        log.exception("Standardgerät für Kommunikation nicht ermittelbar")
                    try:
                        by_name = {e.name: e.id for e in api.list_endpoints(flow)}
                    except Exception:
                        log.exception("Endpunkte nicht ermittelbar")
                finally:
                    api.release()
        except Exception:
            log.exception("Endpunkte nicht ermittelbar")
        if not default:
            # the way up to 0.4.1 (pycaw's full device wrapper) - never record the wrong device only
            # because the slimmer read failed
            with contextlib.suppress(Exception), com_initialized():
                found = _legacy_default_endpoint_name(flow, E_COMMUNICATIONS)
                if found:
                    default = found[0]
                    by_name.setdefault(found[0], found[1])
        return by_name, default

    def _auto_name(self, flow: int, comm_default: str) -> str:
        # 1) the endpoint Teams is actively using (a full scan - this is the recording start), 2) the
        # Windows default communications device
        if self.teams_processes:
            from callrec.audio.endpoints import PROBE_LOCK

            # never wait long for a probe of another thread (one hanging on a vanishing Bluetooth
            # device would block the recording start): without the lock fall back to the default
            if not PROBE_LOCK.acquire(timeout=self.PROBE_WAIT_S):
                log.warning("Teams-Gerät nicht ermittelt (eine andere Abfrage läuft) - Standardgerät")
                return comm_default
            try:
                with com_initialized():
                    active = [s for s in call_app_sessions(flow, self.teams_processes) if s.active]
                if active:
                    log.info("Teams nutzt aktiv: %s", active[0].endpoint)
                    if flow == E_CAPTURE:
                        self.teams_endpoint = (active[0].endpoint_id, active[0].endpoint)
                    return active[0].endpoint
            except Exception:
                log.exception("Teams-Gerät nicht ermittelbar")
            finally:
                PROBE_LOCK.release()
        return comm_default

    def _topology(self) -> Any:
        """Where the call app captures/renders (:func:`callrec.audio.endpoints.read_topology`), or None.
        Never waits long for another thread's probe (one hanging on a vanishing Bluetooth device would
        block the recording start) - without it the 0.4.2 resolution follows."""
        from callrec.audio.endpoints import PROBE_LOCK, CoreAudio, read_topology

        if not PROBE_LOCK.acquire(timeout=self.PROBE_WAIT_S):
            log.warning("Geräte der Anruf-App nicht ermittelt (eine andere Abfrage läuft) - Standardgeräte")
            return None
        try:
            with com_initialized():
                api = CoreAudio()
                try:
                    return read_topology(api, self.teams_processes)
                finally:
                    api.release()
        except Exception:
            log.exception("Geräte der Anruf-App nicht ermittelbar - Standardgeräte")
            return None
        finally:
            PROBE_LOCK.release()

    def resolve_devices(self, mic_pref: str, loopback_pref: str) -> tuple[DeviceSpec, DeviceSpec]:
        """The PortAudio devices to record: endpoint names (Windows API) mapped to the PortAudio
        WASAPI devices of THIS initialisation (current device list - also after a device change).

        0.4.3: both endpoints from where the call app captures AND renders (:func:`callrec.audio.routing.plan`);
        without session information (no Teams process, read failed) the 0.4.2 way: Teams' active
        capture endpoint, else the communications defaults."""
        from callrec.audio.routing import plan

        mics = self.capture_devices()
        loops = self.loopback_devices()
        if not mics:
            raise WasapiUnavailable("Kein WASAPI-Mikrofon gefunden.")
        if not loops:
            raise WasapiUnavailable("Kein WASAPI-Loopback-Gerät gefunden.")
        topo = self._topology() if self.teams_processes or "auto" in (mic_pref.strip().lower(),
                                                                       loopback_pref.strip().lower()) else None
        self.topology = topo
        mic_eid = loop_eid = ""
        usable = topo is not None and all(topo.endpoints.get(f) and topo.defaults.get(f) for f in (E_CAPTURE, E_RENDER))
        if usable:
            assert topo is not None
            rp = plan(topo, mic_pref, loopback_pref)
            self.route_plan = rp
            for line in rp.mismatches:
                log.warning("Gerätewahl: %s", line)
            log.info("Gerätewahl: %s", rp.preview_line())
            for s in topo.sessions:
                log.info("Sitzung der Anruf-App: %s", s.describe())
            mic_name = rp.mic.name if rp.mic is not None else ""
            loop_name = rp.remote.name if rp.remote is not None else ""
            mic_eid = rp.mic.endpoint_id if rp.mic is not None else ""
            loop_eid = rp.remote.endpoint_id if rp.remote is not None else ""
            if rp.auto_mic is not None and rp.auto_mic.certain:
                self.teams_endpoint = (rp.auto_mic.endpoint_id, rp.auto_mic.name)
            cap_eps = {e.name: e.id for e in topo.endpoints[E_CAPTURE]}
            ren_eps = {e.name: e.id for e in topo.endpoints[E_RENDER]}
        else:  # the 0.4.2 resolution
            self.route_plan = None
            cap_eps, cap_default = self._endpoints(E_CAPTURE)
            ren_eps, ren_default = self._endpoints(E_RENDER)
            mic_name = self._auto_name(E_CAPTURE, cap_default) if mic_pref.strip().lower() == "auto" else mic_pref
            loop_name = (self._auto_name(E_RENDER, ren_default) if loopback_pref.strip().lower() == "auto"
                         else loopback_pref)

        default_in = self._default_index(d_in=True)
        mic, note = map_endpoint(mics, mic_name, default_in)
        if note:
            log.info("Mikrofon %r: %s", mic_name, note)
        if mic is None:
            log.warning("Mikrofon %r nicht gefunden - verwende WASAPI-Standardeingang", mic_name)
            mic = self._spec(self._pa.get_default_wasapi_device(d_in=True), "mic")
            mic_eid = ""
        mic = dataclasses.replace(mic, endpoint_id=mic_eid or self._endpoint_id(cap_eps, mic.name))

        loop, note = map_endpoint(loops, loop_name)
        if note:
            log.info("Ausgabegerät %r: %s", loop_name, note)
        if loop is None:
            log.warning("Ausgabegerät %r nicht gefunden - verwende Standard-Loopback", loop_name)
            loop = self._spec(self._pa.get_default_wasapi_loopback(), "loopback")
            loop_eid = ""
        loop = dataclasses.replace(loop, endpoint_id=loop_eid or self._endpoint_id(ren_eps, base_name(loop.name)))
        self.probe_endpoints = [e for e in (mic.endpoint_id, self.teams_endpoint[0] if self.teams_endpoint else "")
                                if e]
        self.probe_endpoints = list(dict.fromkeys(self.probe_endpoints))
        return mic, loop

    def find_device(self, track: str, endpoint_name: str, endpoint_id: str = "") -> DeviceSpec | None:
        """The PortAudio device of THIS initialisation for an endpoint (switch during a recording), or None
        when PortAudio does not list it - a device connected after the initialisation (PyAudioWPatch
        0.2.12.9 offers no device-list update) needs a new initialisation. Only an exact or truncated
        name counts, never a merely similar one."""
        devices = self.capture_devices() if track == "mic" else self.loopback_devices()
        found, note = map_endpoint(devices, endpoint_name)
        if found is None or note == "ähnlicher Name":
            return None
        return dataclasses.replace(found, endpoint_id=endpoint_id)

    def _default_index(self, d_in: bool) -> str:
        try:
            return str(self._pa.get_default_wasapi_device(d_in=d_in)["index"])
        except Exception:
            return ""

    @staticmethod
    def _endpoint_id(by_name: dict[str, str], pa_name: str) -> str:
        specs = [DeviceSpec(eid, name, 0, 0, "") for name, eid in by_name.items()]
        found, _note = map_endpoint(specs, base_name(pa_name))
        return found.id if found is not None else ""

    # -- streams -------------------------------------------------------
    def open_stream(self, device: DeviceSpec, on_data: DataCallback, frames_per_buffer: int) -> _PaStream:
        pa = self._pyaudio
        if self._closed:
            raise WasapiUnavailable("PortAudio ist bereits beendet.")

        def callback(in_data: bytes | None, frame_count: int, time_info: dict[str, float], status: int) -> tuple[None, int]:
            if in_data:
                on_data(in_data, time.monotonic())
            return (None, pa.paContinue)

        with PA_LOCK:
            API_COUNTER.add("Pa_OpenStream", device.endpoint_id)
            stream = self._pa.open(
                format=pa.paInt16,
                channels=device.channels,
                rate=device.sample_rate,
                input=True,
                input_device_index=int(device.id),
                frames_per_buffer=frames_per_buffer,
                stream_callback=callback,
                start=False,
            )
            s = _PaStream(stream, f"{device.kind}: {base_name(device.name)}")
            self._streams.append(s)
            return s

    def close(self) -> None:
        """Close every stream (errors ignored) and ALWAYS reach ``Pa_Terminate``. Idempotent.

        PyAudio.terminate() closes its streams in a loop without try (pyaudiowpatch 0.2.12.9
        ``PyAudio.terminate``): one stream whose close raises would skip ``pa.terminate()`` and leave
        PortAudio initialised - so the streams are closed here first, each on its own."""
        with PA_LOCK:
            if self._closed:
                return
            self._closed = True
            for s in self._streams:
                try:
                    s.stop()
                except Exception:
                    log.warning("Audio-Stream ließ sich nicht schließen", exc_info=True)
            self._streams = []
            for st in list(getattr(self._pa, "_streams", ()) or ()):
                try:
                    st.close()
                except Exception:
                    log.debug("PortAudio-Stream ließ sich nicht schließen", exc_info=True)
            with contextlib.suppress(Exception):
                self._pa._streams = set()
            try:
                API_COUNTER.add("Pa_Terminate")
                self._pa.terminate()
            except Exception:
                log.warning("PortAudio ließ sich nicht sauber beenden", exc_info=True)
            finally:
                REGISTRY.note_terminate()
                REGISTRY.remove(self._rid)

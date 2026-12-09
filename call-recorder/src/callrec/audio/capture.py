"""Backend-independent dual-track recorder.

The audio callback only enqueues raw bytes with a monotonic timestamp; a writer
thread per track down-mixes to mono, fills gaps with silence (WASAPI loopback
delivers *no* packets while nothing is played) and streams to a crash-safe WAV.
Both tracks share the same time origin, so they stay aligned for merging.

0.4.3: a track can change its source during the recording (:meth:`DualTrackRecorder.replace_stream`,
:meth:`DualTrackRecorder.reopen` - the call app moved to a headset connected mid-call). The WAV keeps
its sample rate: chunks of a source with another rate/channel count are down-mixed and resampled
(soxr) to it, and the time between the old source's last and the new source's first chunk is filled
with silence from the timestamps - the timeline of both tracks stays aligned.
"""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

import numpy as np

from callrec.audio.wavwriter import StreamingWavWriter
from callrec.consent import ConsentRecord, require_consent

log = logging.getLogger(__name__)

MIC_PART = "mic.part.wav"
REMOTE_PART = "remote.part.wav"


@dataclass(frozen=True)
class DeviceSpec:
    id: str  # backend specific identifier (PortAudio index as text)
    name: str
    sample_rate: int
    channels: int
    kind: str  # "mic" | "loopback"
    endpoint_id: str = ""  # Windows endpoint id, if known

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class CaptureStream(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def is_active(self) -> bool: ...


DataCallback = Callable[[bytes, float], None]


class CaptureBackend(Protocol):
    def resolve_devices(self, mic_pref: str, loopback_pref: str) -> tuple[DeviceSpec, DeviceSpec]: ...

    def open_stream(self, device: DeviceSpec, on_data: DataCallback, frames_per_buffer: int) -> CaptureStream: ...

    def close(self) -> None: ...


def downmix_int16(data: bytes, channels: int) -> np.ndarray:
    frames = np.frombuffer(data, dtype="<i2")
    if channels <= 1:
        return frames.copy()
    usable = frames.size - frames.size % channels
    multi = frames[:usable].reshape(-1, channels).astype(np.int32)
    return (multi.sum(axis=1) // channels).astype(np.int16)


def dbfs_to_level(dbfs: float) -> float:
    """-45 dBFS -> 0.0056 (peak, full scale = 1.0)."""
    return float(10.0 ** (dbfs / 20.0))


def peak_level(mono: np.ndarray) -> float:
    """Peak of an int16 block as 0..1 (cheap: one pass over a block that is written anyway)."""
    if mono.size == 0:
        return 0.0
    return min(1.0, float(np.max(np.abs(mono.astype(np.int32)))) / 32768.0)


@dataclass
class TrackStats:
    frames: int = 0
    chunks: int = 0
    inserted_silence_s: float = 0.0
    gaps: int = 0
    errors: list[str] = field(default_factory=list)


class TrackWriter:
    """Consumes (bytes, timestamp) chunks for one device and writes a mono WAV."""

    def __init__(
        self,
        path: Path,
        device: DeviceSpec,
        t0: float,
        gap_threshold_s: float = 0.5,
        checkpoint_interval_s: float = 2.0,
        loud_level: float = 0.0056,
    ) -> None:
        self.path = path
        self.device = device
        self.t0 = t0
        self.gap_threshold_s = gap_threshold_s
        self.writer = StreamingWavWriter(path, device.sample_rate, 1, checkpoint_interval_s)
        self.stats = TrackStats()
        self.last_data_t: float | None = None  # timestamp of the last chunk delivered by the device
        self.level = 0.0  # peak of the last written chunk, 0..1 (for the level meter; read from the UI)
        # silence detection for the automatic end: timestamp of the last chunk whose peak reached
        # ``loud_level`` (every chunk is checked on the writer thread, not just a sample)
        self.loud_level = loud_level
        self.last_loud_t: float | None = None
        self._queue: queue.Queue[tuple[bytes, float, DeviceSpec | None, object] | None] = queue.Queue()
        self._resampler: tuple[DeviceSpec, Any] | None = None  # (source, soxr.ResampleStream) of a source != track rate
        # the stream the last chunk came from (DualTrackRecorder._feed: one token per opened stream). A new
        # stream after a device switch is a discontinuity: its first chunk is placed exactly by its timestamp
        # (any positive lag is filled, not only one above gap_threshold_s) and the resampler starts afresh.
        self._segment: object | None = None
        self.loud_seconds: list[int] = []  # whole seconds since t0 with a loud chunk (last few minutes, ascending)
        self._thread = threading.Thread(target=self._run, name=f"writer-{device.kind}", daemon=True)
        self._lock = threading.Lock()

    # called from the audio thread: must be cheap
    def on_data(self, data: bytes, t: float, source: DeviceSpec | None = None, segment: object = None) -> None:
        self.last_data_t = t
        self._queue.put((data, t, source, segment))

    def start(self) -> None:
        self._thread.start()

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            try:
                self.process_chunk(*item)
            except Exception as exc:  # keep recording the other chunks
                log.exception("Fehler beim Schreiben (%s)", self.device.kind)
                self.stats.errors.append(str(exc))

    def _convert(self, mono: np.ndarray, src: DeviceSpec) -> np.ndarray:
        """A chunk of another source (after a device switch) at the track's sample rate."""
        if src.sample_rate == self.device.sample_rate:
            self._resampler = None
            return mono
        if self._resampler is None or self._resampler[0] != src:
            import soxr

            self._resampler = (src, soxr.ResampleStream(src.sample_rate, self.device.sample_rate, 1, dtype="int16"))
        return np.asarray(self._resampler[1].resample_chunk(mono), dtype=np.int16)

    def _flush_resampler(self) -> None:
        """End of a resampled segment: write what soxr still holds (its filter delay), then forget it."""
        rs, self._resampler = self._resampler, None
        if rs is None:
            return
        try:
            tail = np.asarray(rs[1].resample_chunk(np.zeros(0, dtype=np.int16), last=True), dtype=np.int16)
        except Exception:  # noqa: BLE001 - a few ms of audio, never worth losing the track
            log.debug("Resampler-Rest nicht lesbar", exc_info=True)
            return
        if tail.size:
            with self._lock:
                self.writer.write(tail)
                self.stats.frames = self.writer.frames_written

    def process_chunk(self, data: bytes, t: float, source: DeviceSpec | None = None, segment: object = None) -> None:
        src = source or self.device
        resync = False
        if segment is not self._segment:
            if self._segment is not None:  # a new stream (device switch / reopen): a discontinuity
                self._flush_resampler()
                resync = True
            self._segment = segment
        mono = downmix_int16(data, src.channels)
        if mono.size == 0:
            return
        # the chunk's duration from the SOURCE (a resampler holds back its filter delay at first and gives it
        # back at the flush: positions come from what the device delivered, not from what soxr returned)
        dur = mono.size / src.sample_rate
        self.level = peak_level(mono)
        if self.level >= self.loud_level:
            self.last_loud_t = t
            sec = int(t - self.t0)
            if not self.loud_seconds or self.loud_seconds[-1] != sec:
                self.loud_seconds.append(sec)
                if len(self.loud_seconds) > 600:
                    del self.loud_seconds[:300]
        converted = src is not self.device and src != self.device
        rate = self.device.sample_rate
        expected_start = (t - self.t0) - dur
        threshold = self.RESYNC_MIN_S if resync else self.gap_threshold_s
        if converted and self._resampler is not None \
                and expected_start - self.writer.seconds_written > threshold:
            # a pause of the source (the loopback delivers nothing while nothing plays): what the resampler
            # still holds belongs BEFORE the pause - written now, the resampler starts afresh after it
            self._flush_resampler()
        with self._lock:
            lag = expected_start - self.writer.seconds_written
            if lag > threshold:  # placed by the timestamp, also when the resampler returns nothing yet
                silence = int(round(lag * rate))
                self.writer.write_silence(silence)
                self.stats.inserted_silence_s += silence / rate
                self.stats.gaps += 1
        if converted:
            mono = self._convert(mono, src)
        if mono.size == 0:
            return
        with self._lock:
            self.writer.write(mono)
            self.stats.frames = self.writer.frames_written
            self.stats.chunks += 1

    RESYNC_MIN_S = 0.002  # at a new stream: fill any lag above this (one 2048-frame buffer is 43 ms)

    def finish(self, total_seconds: float) -> TrackStats:
        """Drain the queue, pad to ``total_seconds`` and close the file."""
        self._queue.put(None)
        if self._thread.is_alive():
            self._thread.join(timeout=30)
        self._flush_resampler()
        with self._lock:
            missing = int(round(total_seconds * self.device.sample_rate)) - self.writer.frames_written
            if missing > 0:
                self.writer.write_silence(missing)
                self.stats.inserted_silence_s += missing / self.device.sample_rate
            self.stats.frames = self.writer.frames_written
            self.writer.close()
        return self.stats


@dataclass
class RecordingResult:
    duration_s: float
    mic: TrackStats
    remote: TrackStats
    warnings: list[str]


class DualTrackRecorder:
    def __init__(
        self,
        backend: CaptureBackend,
        folder: Path,
        mic: DeviceSpec,
        loopback: DeviceSpec,
        gap_threshold_s: float = 0.5,
        frames_per_buffer: int = 2048,
        clock: Callable[[], float] = time.monotonic,
        silence_dbfs: float = -45.0,
    ) -> None:
        self.backend = backend
        self.folder = folder
        self.mic = mic
        self.loopback = loopback
        self.gap_threshold_s = gap_threshold_s
        self.frames_per_buffer = frames_per_buffer
        self.clock = clock
        self.loud_level = dbfs_to_level(silence_dbfs)
        self.t0: float | None = None
        self._streams: dict[str, CaptureStream] = {}  # track ("mic" | "remote") -> stream
        self._writers: dict[str, TrackWriter] = {}
        self.consent: ConsentRecord | None = None
        self._warnings: list[str] = []
        self._dead_since: dict[str, float] = {}  # track -> clock() when its stream was first seen inactive
        # track -> clock() since when it has no stream at all (a switch in progress or failed)
        self._streamless_since: dict[str, float] = {}
        self._suspended = False  # suspend() ... reopen(): a new PortAudio initialisation is in progress
        self._stopped = False  # stop() began: never open a stream again (a switch racing with the stop)
        self._switch_lock = threading.Lock()

    @property
    def is_recording(self) -> bool:
        return self.t0 is not None

    @property
    def elapsed(self) -> float:
        return 0.0 if self.t0 is None else self.clock() - self.t0

    def start(self, consent: ConsentRecord | None) -> None:
        # Hard gate: never open an audio stream without a valid confirmation.
        self.consent = require_consent(consent)
        if self.t0 is not None:
            raise RuntimeError("Aufnahme läuft bereits")
        audio_dir = self.folder / "audio"
        audio_dir.mkdir(parents=True, exist_ok=True)
        t0 = self.clock()
        mic_w = TrackWriter(audio_dir / MIC_PART, self.mic, t0, self.gap_threshold_s, loud_level=self.loud_level)
        rem_w = TrackWriter(audio_dir / REMOTE_PART, self.loopback, t0, self.gap_threshold_s, loud_level=self.loud_level)
        mic_w.start()
        rem_w.start()
        self._writers = {"mic": mic_w, "remote": rem_w}
        self.t0 = t0
        try:
            for track, dev in (("mic", self.mic), ("remote", self.loopback)):
                self._streams[track] = self.backend.open_stream(dev, self._feed(track, dev), self.frames_per_buffer)
            for s in self._streams.values():
                s.start()
        except Exception:
            log.exception("Audiogeräte konnten nicht geöffnet werden")
            self.stop()
            raise
        log.info("Aufnahme gestartet: Mikrofon=%s, Loopback=%s", self.mic.name, self.loopback.name)

    def _feed(self, track: str, dev: DeviceSpec) -> DataCallback:
        """The callback of ONE stream: its chunks carry the stream's own token, so the writer knows where a
        new stream begins (placed by its timestamp, resampler restarted)."""
        w = self._writers[track]
        segment = object()
        src = None if dev == w.device else dev
        return lambda data, t: w.on_data(data, t, src, segment)

    def _gated_feed(self, track: str, dev: DeviceSpec) -> tuple[DataCallback, threading.Event]:
        """Like :meth:`_feed`, but chunks are dropped until the returned event is set (the new stream runs
        while the old one is still being stopped - never two sources writing into one track)."""
        feed = self._feed(track, dev)
        gate = threading.Event()

        def cb(data: bytes, t: float) -> None:
            if gate.is_set():
                feed(data, t)

        return cb, gate

    def device(self, track: str) -> DeviceSpec:
        return self.mic if track == "mic" else self.loopback

    def _set_device(self, track: str, dev: DeviceSpec) -> None:
        if track == "mic":
            self.mic = dev
        else:
            self.loopback = dev

    def replace_stream(self, track: str, dev: DeviceSpec, backend: CaptureBackend | None = None) -> None:
        """Record ``track`` from ``dev`` from now on (the other track keeps running untouched).

        The new stream is opened before the old one is stopped: if it cannot be opened, the old one
        keeps recording (the error is raised). The time between the old source's last and the new
        source's first chunk becomes silence in the WAV - both tracks stay aligned."""
        with self._switch_lock:
            if self.t0 is None or self._stopped:
                raise RuntimeError("Keine Aufnahme aktiv")
            be = backend or self.backend
            feed, gate = self._gated_feed(track, dev)
            new = be.open_stream(dev, feed, self.frames_per_buffer)
            try:
                new.start()
            except Exception:  # the old stream was not touched: it keeps recording
                with contextlib.suppress(Exception):
                    new.stop()
                raise
            old = self._streams.get(track)
            if old is not None:
                try:
                    old.stop()
                except Exception:
                    log.debug("Alter Stream (%s) ließ sich nicht anhalten", track, exc_info=True)
            gate.set()
            self._streams[track] = new
            self._dead_since.pop(track, None)
            self._streamless_since.pop(track, None)
            self._set_device(track, dev)
            log.info("Spur %s nimmt jetzt auf von: %s", track, dev.name)

    def suspend(self) -> None:
        """Stop every stream (before PortAudio is initialised anew for a device connected meanwhile)."""
        with self._switch_lock:
            now = self.clock()
            for track, s in list(self._streams.items()):
                try:
                    s.stop()
                except Exception:
                    log.debug("Stream (%s) ließ sich nicht anhalten", track, exc_info=True)
            self._streams = {}
            for track in ("mic", "remote"):
                self._streamless_since.setdefault(track, now)
            self._dead_since.clear()
            self._suspended = True

    def reopen(self, backend: CaptureBackend, devices: dict[str, DeviceSpec | None]) -> dict[str, str]:
        """After :meth:`suspend` and a new PortAudio initialisation: open ``devices`` (track -> device;
        None = keep that track silent). Returns {track: error} for streams that could not be opened."""
        errors: dict[str, str] = {}
        with self._switch_lock:
            self._suspended = False
            if self.t0 is None or self._stopped:  # stopped meanwhile (app quit, session end): open nothing
                return {track: "Aufnahme beendet" for track in devices}
            self.backend = backend
            for track, dev in devices.items():
                if dev is None:
                    errors[track] = "kein Gerät"
                    continue
                try:
                    s = backend.open_stream(dev, self._feed(track, dev), self.frames_per_buffer)
                    s.start()
                except Exception as exc:
                    log.exception("Stream %s (%s) ließ sich nicht öffnen", track, dev.name)
                    errors[track] = str(exc)
                    continue
                self._streams[track] = s
                self._dead_since.pop(track, None)
                self._streamless_since.pop(track, None)
                self._set_device(track, dev)
        return errors

    def talk_seconds(self, track: str, window_s: float) -> float:
        """Seconds with a loud chunk on ``track`` within the last ``window_s`` (a conversation going on)."""
        w = self._writers.get(track)
        if w is None or self.t0 is None:
            return 0.0
        now = int(self.clock() - self.t0)
        return float(sum(1 for sec in list(w.loud_seconds) if now - sec < window_s))

    def dead_durations(self) -> dict[str, float]:
        """Seconds each track's stream has been inactive (updated by :meth:`health_warnings`)."""
        now = self.clock()
        out = {"mic": 0.0, "remote": 0.0}
        for track, since in list(self._dead_since.items()):
            out[track] = max(0.0, now - since)
        if self.t0 is None or self._suspended:  # a new initialisation is running: not dead, just switching
            return out
        streams = self._streams
        for track in ("mic", "remote"):
            if track not in streams:
                out[track] = max(out[track], now - self._streamless_since.get(track, now))
        return out

    LEVEL_HOLD_S = 0.5

    def levels(self) -> dict[str, float]:
        """Current peak level per track (0..1); 0 when a track delivered nothing recently
        (the loopback delivers no packets at all while nothing is played)."""
        out = {"mic": 0.0, "remote": 0.0}
        if self.t0 is None:
            return out
        now = self.clock()
        for key, w in self._writers.items():
            if w.last_data_t is not None and now - w.last_data_t <= self.LEVEL_HOLD_S:
                out[key] = w.level
        return out

    def silence_durations(self) -> dict[str, float]:
        """Seconds since each track last reached the "loud" level (since the start if never).

        The loopback delivers no packets while nothing is played - that counts as silence, too."""
        out = {"mic": 0.0, "remote": 0.0}
        if self.t0 is None:
            return out
        now = self.clock()
        for key, w in self._writers.items():
            last = w.last_loud_t if w.last_loud_t is not None else self.t0
            out[key] = max(0.0, now - max(last, self.t0))
        return out

    # A microphone delivers packets continuously (also during silence); the loopback
    # legitimately delivers nothing while nothing is played, so only the mic is watched.
    MIC_STALL_S = 5.0

    def all_streams_dead_s(self) -> float:
        """Seconds since NO stream delivers anymore (0 = at least one is alive). Updated by
        :meth:`health_warnings`."""
        if self.t0 is None:
            return 0.0
        streams = self._streams
        since: list[float] = []
        for track in ("mic", "remote"):
            if track in streams:
                if track not in self._dead_since:
                    return 0.0
                since.append(self._dead_since[track])
            else:  # no stream at all (a switch failed): dead, too
                since.append(self._streamless_since.get(track, self.clock()))
        return max(0.0, self.clock() - max(since))

    def health_warnings(self) -> list[str]:
        """Called periodically while recording; reports dead streams, stalled mic, write errors.

        A stream that died (device removed, Bluetooth profile switch, PC asleep) is not re-opened:
        another device or a re-initialised one may run at another sample rate, which one WAV track
        cannot change mid-file. The other track keeps recording; the dead one is padded with silence
        at the stop, so both stay aligned."""
        out = []
        now = self.clock()
        names = {"mic": "Mikrofon", "remote": "Lautsprecher-Loopback"}
        for track, s in list(self._streams.items()):
            try:
                active = s.is_active()
            except Exception:
                active = False
            if not active:
                self._dead_since.setdefault(track, now)
                out.append(f"{names[track]}-Stream ist nicht mehr aktiv (Gerät getrennt oder Ruhezustand?) – "
                           "CallRecorder wechselt auf das Gerät, das die Anruf-App jetzt nutzt; sonst bleibt diese "
                           "Spur ab hier still.")
            else:
                self._dead_since.pop(track, None)
        mic_w = self._writers.get("mic")
        if mic_w is not None and self.t0 is not None:
            now = self.clock()
            last = mic_w.last_data_t if mic_w.last_data_t is not None else self.t0
            if now - last > self.MIC_STALL_S:
                out.append(
                    f"Mikrofon liefert seit {int(now - last)} s keine Daten (Gerät getrennt oder Bluetooth-Profil gewechselt?)"
                )
        for key, w in self._writers.items():
            if w.stats.errors:
                out.append(f"Schreibfehler in der Spur {key}: {w.stats.errors[-1]} (Datenträger voll?)")
        for msg in out:
            base = msg.split(" seit ")[0].split(" – ")[0]
            if not any(m.split(" seit ")[0].split(" – ")[0] == base for m in self._warnings):
                self._warnings.append(msg)
        return out

    def stop(self) -> RecordingResult:
        if self.t0 is None:
            raise RuntimeError("Keine Aufnahme aktiv")
        with self._switch_lock:
            self._stopped = True
            for s in self._streams.values():
                try:
                    s.stop()
                except Exception:
                    log.exception("Stream konnte nicht gestoppt werden")
            self._streams = {}
        duration = self.clock() - self.t0
        stats = {k: w.finish(duration) for k, w in self._writers.items()}
        self.t0 = None
        log.info("Aufnahme beendet nach %.1f s", duration)
        return RecordingResult(
            duration_s=duration,
            mic=stats.get("mic", TrackStats()),
            remote=stats.get("remote", TrackStats()),
            warnings=list(self._warnings),
        )

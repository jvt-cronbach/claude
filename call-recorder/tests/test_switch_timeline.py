"""0.4.3 review: the timeline of both tracks across device switches, sample-accurate.

Synthetic sources with known content: every source carries a short click at every whole 5 s of the wall
clock. The microphone delivers continuously, the loopback only around its clicks (WASAPI loopback delivers
nothing while nothing plays). During the recording the remote track switches to a 16 kHz mono headset and
back, the mic to a 44.1 kHz stereo device, and once PortAudio is re-initialised (both streams stopped for
1.2 s). Every click must land at its wall-clock position within a few milliseconds on both tracks, the
re-initialisation gap must be silence (neither doubled nor missing) and both files must have the length of
the recording. ``CALLREC_TIMELINE_S=3600`` runs a whole hour.
"""

from __future__ import annotations

import os
import random
from pathlib import Path
from typing import Any

import numpy as np
import soundfile as sf

from callrec.audio.capture import MIC_PART, REMOTE_PART, DeviceSpec, DualTrackRecorder

CLICK_EVERY_S = 5.0
CLICK_S = 0.004
FPB = 2048


class Stream:
    def __init__(self, dev: DeviceSpec, cb: Any) -> None:
        self.dev, self.cb = dev, cb
        self.active = False
        self.pos = 0  # frames delivered so far (source clock)
        self.t_open = 0.0

    def start(self) -> None:
        self.active = True

    def stop(self) -> None:
        self.active = False

    def is_active(self) -> bool:
        return self.active


class Backend:
    def __init__(self) -> None:
        self.streams: list[Stream] = []

    def open_stream(self, device: DeviceSpec, on_data: Any, frames_per_buffer: int) -> Stream:
        s = Stream(device, on_data)
        self.streams.append(s)
        return s

    def resolve_devices(self, *a: Any) -> Any:
        raise NotImplementedError

    def close(self) -> None:
        pass


def _signal(start_s: float, n: int, rate: int, channels: int) -> np.ndarray:
    """Source content: a click (full scale square burst) at every whole CLICK_EVERY_S of the wall clock."""
    t = start_s + np.arange(n) / rate
    phase = np.mod(t, CLICK_EVERY_S)
    mono = np.where(phase < CLICK_S, 20000, 0).astype(np.int16)
    return np.repeat(mono[:, None], channels, axis=1)


def _drive(r: DualTrackRecorder, be: Backend, clock: dict[str, float], duration: float,
           events: dict[float, Any], rng: random.Random) -> None:
    """Advance the wall clock in 1 ms steps; every active stream delivers a buffer when one is full
    (timestamp = now + 0..3 ms callback jitter). The loopback only delivers around its clicks."""
    t0 = clock["t"]
    step = 0.001
    pending = sorted(events.items())
    now = 0.0
    while now < duration:
        while pending and pending[0][0] <= now:
            pending.pop(0)[1]()
        for s in list(be.streams):
            if not s.active:
                continue
            if s.pos == 0 and s.t_open == 0.0:
                s.t_open = now
            rate = s.dev.sample_rate
            due = int((now - s.t_open) * rate)
            while due - s.pos >= FPB:
                start_s = s.t_open + s.pos / rate
                s.pos += FPB
                if s.dev.kind == "loopback" and np.mod(start_s + 0.5, CLICK_EVERY_S) > 1.0:
                    continue  # nothing played: the loopback delivers no packet
                data = _signal(start_s, FPB, rate, s.dev.channels).tobytes()
                clock["t"] = t0 + now
                s.cb(data, t0 + s.t_open + s.pos / rate + rng.uniform(0.0, 0.003))
        now = round(now + step, 6)
        clock["t"] = t0 + now


def _clicks(path: Path) -> tuple[np.ndarray, int, int]:
    data, sr = sf.read(str(path), dtype="int16")
    on = np.flatnonzero((np.abs(data[1:]) > 5000) & (np.abs(data[:-1]) <= 5000)) + 1
    if data.size and abs(int(data[0])) > 5000:
        on = np.concatenate([[0], on])
    return on / sr, sr, data.size


def test_tracks_stay_on_the_wall_clock_across_switches_and_a_reinit(tmp_path: Path) -> None:
    duration = float(os.environ.get("CALLREC_TIMELINE_S", "300"))
    rng = random.Random(7)
    clock = {"t": 1000.0}
    be = Backend()
    mic = DeviceSpec("0", "Microphone Array", 48000, 1, "mic")
    loop = DeviceSpec("1", "Lautsprecher [Loopback]", 48000, 2, "loopback")
    headset_l = DeviceSpec("2", "Kopfhörer [Loopback]", 16000, 1, "loopback")
    headset_m = DeviceSpec("3", "Kopfhörer", 16000, 1, "mic")
    usb = DeviceSpec("4", "USB Mic", 44100, 2, "mic")
    from tests.test_audio import _consent

    r = DualTrackRecorder(be, tmp_path, mic, loop, clock=lambda: clock["t"], frames_per_buffer=FPB)
    r.start(_consent())
    third = duration / 6
    gap = (4.3 * third, 4.3 * third + 1.2)

    def reinit() -> None:
        r.suspend()

    def reopen() -> None:
        assert r.reopen(be, {"mic": headset_m, "remote": headset_l}) == {}

    events = {
        third + 0.37: lambda: r.replace_stream("remote", headset_l),
        2 * third + 0.81: lambda: r.replace_stream("mic", usb),
        3 * third + 0.13: lambda: r.replace_stream("remote", loop),
        gap[0]: reinit,
        gap[1]: reopen,
        5 * third + 0.52: lambda: r.replace_stream("mic", mic),
    }
    _drive(r, be, clock, duration, events, rng)
    res = r.stop()
    assert abs(res.duration_s - duration) < 0.01
    for part, track in ((MIC_PART, "mic"), (REMOTE_PART, "remote")):
        found, sr, n = _clicks(tmp_path / "audio" / part)
        assert sr == 48000 and abs(n / sr - duration) < 0.01, (track, n / sr)
        expected = np.arange(0.0, duration - 0.1, CLICK_EVERY_S)
        lost = (expected >= gap[0] - 0.05) & (expected <= gap[1] + 0.1)  # nothing recorded while re-initialising
        want = expected[~lost]
        assert found.size == want.size, (track, found.size, want.size)
        err = np.abs(found - want)
        assert err.max() < 0.006, (track, float(err.max()), want[int(err.argmax())])
        data, _sr = sf.read(str(tmp_path / "audio" / part), dtype="int16")
        hole = data[int((gap[0] + 0.05) * sr):int((gap[1] - 0.05) * sr)]
        assert hole.size and not np.any(hole), track  # the re-initialisation gap is silence

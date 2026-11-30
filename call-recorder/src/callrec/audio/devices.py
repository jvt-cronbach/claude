"""Pure helpers for matching Windows endpoint names to PortAudio devices."""

from __future__ import annotations

import re

from callrec.audio.capture import DeviceSpec

_LOOPBACK_SUFFIX = re.compile(r"\s*\[loopback\]\s*$", re.IGNORECASE)


def base_name(name: str) -> str:
    return _LOOPBACK_SUFFIX.sub("", name).strip()


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", base_name(name)).casefold()


def match_device(devices: list[DeviceSpec], wanted: str) -> DeviceSpec | None:
    """Find the device whose (loopback-suffix stripped) name matches ``wanted``.

    Order: exact match, then prefix match (PortAudio may truncate long names),
    then substring match. Ties are resolved by list order.
    """
    if not wanted:
        return None
    w = _norm(wanted)
    for d in devices:
        if _norm(d.name) == w:
            return d
    for d in devices:
        n = _norm(d.name)
        if n and (w.startswith(n) or n.startswith(w)):
            return d
    for d in devices:
        if w in _norm(d.name):
            return d
    return None


def describe(d: DeviceSpec) -> str:
    return f"{base_name(d.name)} ({d.sample_rate} Hz, {d.channels} Kanal/Kanäle)"


# PortAudio's WASAPI host API copies PKEY_Device_FriendlyName as UTF-8 into a 128-byte buffer
# (PA_WASAPI_DEVICE_NAME_LEN, pa_win_wasapi.c) and appends " [Loopback]" to render endpoints within
# the same limit: names of 116+ bytes can arrive truncated. MME/DirectSound names (31 characters)
# are never used here - only WASAPI devices are matched.
PA_NAME_BYTES = 127


def _may_be_truncated(pa_name: str) -> bool:
    return len(pa_name.encode("utf-8")) >= PA_NAME_BYTES - len(" [Loopback]") - 4


def map_endpoint(devices: list[DeviceSpec], endpoint_name: str, default_id: str = "") -> tuple[DeviceSpec | None, str]:
    """PortAudio WASAPI device for a Windows endpoint friendly name -> (device, note).

    Exact (case/space-insensitive) first; with several devices of the same name the PortAudio
    default (``default_id``) if it is one of them, else the first (noted). Then a PortAudio name
    that is a truncated prefix of the endpoint name. Then the generous :func:`match_device`."""
    if not endpoint_name:
        return None, ""
    w = _norm(endpoint_name)
    exact = [d for d in devices if _norm(d.name) == w]
    if len(exact) == 1:
        return exact[0], ""
    if exact:
        chosen = next((d for d in exact if d.id == default_id), exact[0])
        return chosen, f"{len(exact)} Geräte heißen „{base_name(endpoint_name)}“ – verwendet: Nr. {chosen.id}"
    for d in devices:
        n = _norm(d.name)
        if n and _may_be_truncated(base_name(d.name)) and w.startswith(n):
            return d, "Gerätename von PortAudio gekürzt"
    found = match_device(devices, endpoint_name)
    return found, ("ähnlicher Name" if found is not None else "")

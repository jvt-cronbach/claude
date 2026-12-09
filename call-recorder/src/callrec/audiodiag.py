"""Audio diagnostics: what the app holds and does (both UIs and ``callrec audio-status``), plus an
on-demand, read-only listing of the capture/render endpoints and their audio sessions.

The listing is the logic of the measurement helper ``list-audio-sessions.py``: endpoint
enumeration, the friendly name (one property), the default roles and - for active endpoints -
the session list. No ``IAudioClient``, no stream; it runs only when asked for (button / CLI).
"""

from __future__ import annotations

import os
import sys
import threading
from datetime import datetime
from typing import Any

E_RENDER, E_CAPTURE = 0, 1
ROLES = {0: "console", 1: "multimedia", 2: "communications"}
DEV_STATE = {1: "aktiv", 2: "deaktiviert", 4: "nicht vorhanden", 8: "ausgesteckt"}
SESSION_STATE = {0: "inaktiv", 1: "AKTIV", 2: "abgelaufen"}
MODE_TEXT = {"audio": "Audio (nur Kommunikationsgerät, nur solange Teams läuft)",
             "calendar_only": "nur Kalender (keine Audio-Abfrage)", "off": "aus"}


def _proc_name(pid: int) -> tuple[str, str]:
    if pid == 0:
        return "(Systemsounds)", ""
    try:
        import psutil

        p = psutil.Process(pid)
        parent = p.parent()
        return p.name(), parent.name() if parent is not None else ""
    except Exception:
        return "(beendet)", ""


def own_pids() -> set[int]:
    pids = {os.getpid()}
    try:
        import psutil

        pids |= {c.pid for c in psutil.Process().children(recursive=True)}
    except Exception:
        pass
    return pids


def live_listing(timeout: float = 15.0, api_factory: Any = None, process_names: list[str] | None = None,
                 family: dict[int, str] | None = None) -> dict[str, Any]:
    """{"at", "endpoints": [{flow, name, id, state, default_for, sessions: [{pid, process, parent, state, own,
    call_app, peak}]}], "route": {...}, "errors"} - collected in its own thread (own COM apartment).

    0.4.3: sessions of the call app (``process_names`` and the processes they started) are marked, with
    the peak meter of active ones, and "route" says which devices a recording would take now and why."""
    out: dict[str, Any] = {"at": datetime.now().isoformat(timespec="seconds"), "endpoints": [], "errors": []}
    if sys.platform != "win32" and api_factory is None:
        out["errors"].append("Nur unter Windows verfügbar.")
        return out
    mine = own_pids()
    if family is None:
        try:
            from callrec.audio.endpoints import call_app_family

            family = call_app_family(process_names or [])
        except Exception:  # noqa: BLE001
            family = {}
    fam = family

    def work() -> None:
        from callrec.audio.endpoints import PROBE_LOCK

        ctx: Any
        if api_factory is None:
            from callrec.audio.endpoints import CoreAudio
            from callrec.audio.wasapi import com_initialized

            ctx, factory = com_initialized(), CoreAudio
        else:
            import contextlib

            ctx, factory = contextlib.nullcontext(), api_factory
        with PROBE_LOCK, ctx:
            api = factory()
            try:
                defaults: dict[str, list[str]] = {}
                for flow in (E_RENDER, E_CAPTURE):
                    for role, rname in ROLES.items():
                        eid = api.default_id(flow, role)
                        if eid:
                            defaults.setdefault(eid, []).append(rname)
                for flow, fname in ((E_CAPTURE, "capture"), (E_RENDER, "render")):
                    for e in api.list_endpoints(flow, 0xF):
                        ep: dict[str, Any] = {"flow": fname, "name": e.name, "id": e.id, "state": DEV_STATE.get(e.state, str(e.state)),
                              "default_for": defaults.get(e.id, []), "sessions": []}
                        if e.state == 1:
                            try:
                                try:
                                    infos = api.sessions(e.id, peaks=True)
                                except TypeError:  # an API without peak meters
                                    infos = api.sessions(e.id)
                                for s in infos:
                                    name, parent = _proc_name(s.pid)
                                    ep["sessions"].append({"pid": s.pid, "process": name, "parent": parent,
                                                           "state": SESSION_STATE.get(s.state, str(s.state)),
                                                           "own": s.pid in mine, "call_app": s.pid in fam,
                                                           "peak": getattr(s, "peak", None)})
                            except Exception as exc:  # noqa: BLE001
                                out["errors"].append(f"{e.name}: {exc}")
                        out["endpoints"].append(ep)
                out["route"] = _route_now(out["endpoints"], defaults, fam)
            finally:
                api.release()

    def guarded() -> None:
        try:
            work()
        except Exception as exc:  # noqa: BLE001
            out["errors"].append(str(exc))

    t = threading.Thread(target=guarded, name="audio-listing", daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        out["errors"].append("Windows hat nicht rechtzeitig geantwortet.")
    return out


def _route_now(endpoints: list[dict[str, Any]], defaults: dict[str, list[str]], fam: dict[int, str]) -> dict[str, Any]:
    """What a recording started now would take (the rule of :func:`callrec.audio.routing.plan`)."""
    from callrec.audio.routing import CallSession, Endpoint, Topology, plan

    topo = Topology(app_running=bool(fam))
    for ep in endpoints:
        flow = E_CAPTURE if ep["flow"] == "capture" else E_RENDER
        if ep["state"] != "aktiv":
            continue
        topo.endpoints.setdefault(flow, []).append(Endpoint(ep["id"], ep["name"], flow))
        if "communications" in ep["default_for"]:
            topo.defaults[flow] = ep["id"]
        for s in ep["sessions"]:
            if s.get("call_app") and s["state"] in ("AKTIV", "inaktiv"):
                topo.sessions.append(CallSession(flow, ep["id"], ep["name"], fam.get(s["pid"], s["process"]), s["pid"],
                                                 s["state"] == "AKTIV", s.get("peak")))
    p = plan(topo)
    return {"line": p.preview_line(), "mic_why": p.mic.why if p.mic else "", "remote_why": p.remote.why if p.remote else "",
            "teams_running": bool(fam)}


def _age(s: float) -> str:
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{s // 60} min {s % 60} s" if s >= 60 else f"{s} s"


def status_lines(st: dict[str, Any]) -> list[str]:
    """German text of :meth:`callrec.housekeeping.Housekeeping.status`."""
    lines = [f"Stand: {st.get('at', '')} (Prozess {st.get('pid', '')}, gestartet {st.get('app_started', '')})"]
    audio = st.get("audio") or {}
    live = audio.get("live") or []
    lines.append("")
    lines.append("Was CallRecorder gerade hält:")
    if not live:
        lines.append("  nichts – kein PortAudio, kein Audio-Stream" + (" (Aufnahme läuft?)" if st.get("recording") else ""))
    for r in live:
        lines.append(f"  {r['kind']}: {r['desc']} – seit {_age(r['age_s'])}, erstellt in {r['site']}")
    lines.append(f"  PortAudio-Initialisierungen seit dem Start: {audio.get('pa_initialized', 0)}, beendet: "
                 f"{audio.get('pa_terminated', 0)}, offen: {audio.get('pa_active', 0)}")
    for f in audio.get("forced") or []:
        lines.append(f"  vom Wächter geschlossen: {f}")
    det = st.get("detection") or {}
    iv = st.get("detection_interval") or {}
    lines.append("")
    lines.append(f"Call-Erkennung: {MODE_TEXT.get(det.get('mode', 'off'), det.get('mode', ''))}")
    lines.append(f"  Zustand: {det.get('state', '')}")
    if det.get("mode") == "audio":
        lines.append(f"  Teams läuft: {'ja' if det.get('teams_running') else 'nein'} · Abfrage alle "
                     f"{iv.get('poll_s', '?')} s solange Teams läuft, sonst nur Prozessprüfung alle {iv.get('idle_s', '?')} s")
        for e in det.get("endpoints") or []:
            lines.append(f"  abgefragtes Gerät: {e.get('name')} ({e.get('why')})")
        if not det.get("endpoints"):
            lines.append("  abgefragtes Gerät: keins (noch nicht nötig)")
    lines.append(f"  Prozessprüfungen: {det.get('process_checks', 0)} · Sitzungsabfragen seit dem Start: "
                 f"{det.get('probes', 0)} (Fehler: {det.get('probe_errors', 0)})")
    if det.get("last_probe_at"):
        lines.append(f"  letzte Abfrage: {det.get('last_probe_at')} – {det.get('last_result', '')}")
    if det.get("last_error"):
        lines.append(f"  letzter Fehler: {det.get('last_error')}")
    lines.append(f"  letztes Aufwachen aus dem Ruhezustand: {det.get('last_resume_at') or '–'}")
    calls = st.get("api_calls") or {}
    lines.append(f"  Audio-API-Aufrufe seit dem Start: {calls.get('total', 0)}"
                 + (" (" + ", ".join(f"{k} {v}" for k, v in sorted((calls.get('by_op') or {}).items())) + ")"
                    if calls.get("by_op") else ""))
    lines.append("")
    kids = st.get("children") or []
    lines.append("Arbeitsprozesse von CallRecorder: " + ("keine" if not kids else ""))
    for c in kids:
        lines.append(f"  {c['role_text']} (PID {c['pid']}) seit {_age(c['age_s'])}"
                     + ("" if c.get("waited_for") else " – wird von niemandem erwartet"))
    for r in st.get("children_reaped") or []:
        lines.append(f"  beendet: {r}")
    return lines


def listing_lines(d: dict[str, Any]) -> list[str]:
    lines = [f"Audiogeräte und -sitzungen (nur lesend abgefragt) {d.get('at', '')}"]
    for flow, title in (("capture", "Aufnahmegeräte"), ("render", "Wiedergabegeräte")):
        lines.append("")
        lines.append(f"{title}:")
        for ep in [e for e in d.get("endpoints") or [] if e["flow"] == flow]:
            if ep["state"] != "aktiv" and not ep["sessions"]:
                continue
            dflt = f"  [Standard: {', '.join(ep['default_for'])}]" if ep["default_for"] else ""
            lines.append(f"- {ep['name']} ({ep['state']}){dflt}")
            for s in ep["sessions"]:
                if s["state"] == "abgelaufen":
                    continue
                par = f", gestartet von {s['parent']}" if s.get("parent") else ""
                own = "  << CallRecorder" if s.get("own") else ""
                app = "  << Anruf-App" if s.get("call_app") else ""
                peak = s.get("peak")
                lvl = f", Pegel {peak:.3f}" if isinstance(peak, float) and s["state"] == "AKTIV" else ""
                lines.append(f"    {s['state']:<8} PID {s['pid']:<6} {s['process']}{par}{lvl}{own}{app}")
        active = [(e["name"], s) for e in d.get("endpoints") or [] if e["flow"] == flow
                  for s in e["sessions"] if s["state"] == "AKTIV"]
        lines.append("  -> aktive Sitzungen: " + (", ".join(f"{s['process']} ({s['pid']}) auf {n}" for n, s in active)
                                                 or "keine"))
        mine_app = [(e["name"], s) for e in d.get("endpoints") or [] if e["flow"] == flow
                    for s in e["sessions"] if s.get("call_app") and s["state"] != "abgelaufen"]
        what = "nimmt auf" if flow == "capture" else "gibt aus"
        lines.append(f"  -> Anruf-App ({what}): " + (", ".join(f"{n} ({s['state']})" for n, s in mine_app)
                                                     or "keine Sitzung"))
    route = d.get("route")
    if route:
        lines.append("")
        lines.append("Eine Aufnahme jetzt nähme auf (Regel: wo die Anruf-App gerade aufnimmt/ausgibt, sonst "
                     "Windows-Standard für Kommunikation):")
        lines.append(f"  {route['line']}")
        if not route.get("teams_running"):
            lines.append("  (Teams läuft nicht – Windows-Standardgeräte)")
    if d.get("errors"):
        lines.append("")
        lines.append("Fehler (Liste evtl. unvollständig): " + "; ".join(d["errors"]))
    return lines

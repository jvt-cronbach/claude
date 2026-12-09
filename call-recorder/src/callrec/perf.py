"""``callrec perf``: what costs CPU right now - CallRecorder's processes and the biggest others (0.4.4).

Runs during a call without extra tools: two samples ``seconds`` apart of the CPU times of every process
(psutil; between them it only sleeps), so it costs about two process listings. Reported per CallRecorder
process - the app (``pythonw.exe``), its WebView2 processes by type (browser, renderer, GPU, utility) and
every worker (``python.exe -m callrec.asr.worker`` = Transkription, ``callrec.speakers.worker`` =
Sprechertrennung) with its thread count - plus the app's loop counters (route guard, auto-stop, live
updates), whether the processing runs or is paused and why, and the power state. Task Manager shows the
app and the workers alike as "Python"; the PIDs printed here match its "Details" tab (column
"Befehlszeile" shows the module).
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# loop counters of the running app: name -> callable returning {counter: value} (registered by the loops)
COUNTERS: dict[str, Callable[[], dict[str, Any]]] = {}


def register(name: str, fn: Callable[[], dict[str, Any]]) -> None:
    COUNTERS[name] = fn


def loop_counters() -> dict[str, dict[str, Any]]:
    from callrec.audio.endpoints import FAMILY
    from callrec.audio.registry import API_COUNTER

    out: dict[str, dict[str, Any]] = {}
    for name, fn in list(COUNTERS.items()):
        try:
            out[name] = dict(fn())
        except Exception:  # noqa: BLE001 - a diagnostic, never an error
            continue
    out["Prozesslisten (Anruf-App)"] = {"listings": FAMILY.listings}
    out["Audio-API-Aufrufe"] = {"total": API_COUNTER.snapshot()["total"]}
    return out


@dataclass
class Proc:
    pid: int
    ppid: int
    name: str
    cmdline: list[str]
    cpu_s: float
    threads: int
    label: str = ""
    group: str = ""  # "app" | "webview" | "worker" | "other"
    cpu_pct: float = 0.0  # % of ONE logical core over the interval
    children: list[int] = field(default_factory=list)


def _snapshot() -> dict[int, Proc]:
    import psutil

    out: dict[int, Proc] = {}
    for p in psutil.process_iter(["pid", "ppid", "name", "cpu_times", "num_threads"]):
        info = p.info
        ct = info.get("cpu_times")
        if ct is None:
            continue
        out[int(info["pid"])] = Proc(int(info["pid"]), int(info.get("ppid") or 0), str(info.get("name") or ""), [],
                                     float(ct.user + ct.system), int(info.get("num_threads") or 0))
    return out


def _cmdline(pid: int) -> list[str]:
    try:
        import psutil

        return list(psutil.Process(pid).cmdline())
    except Exception:  # noqa: BLE001
        return []


def label_for(name: str, cmd: list[str]) -> tuple[str, str]:
    """(group, German label) of one process."""
    joined = " ".join(cmd)
    low = name.lower()
    if "msedgewebview2" in low:
        kind = next((a.split("=", 1)[1] for a in cmd if a.startswith("--type=")), "browser")
        what = {"renderer": "Seite", "gpu-process": "Grafik (GPU)", "utility": "Hilfsprozess",
                "crashpad-handler": "Absturzmelder", "browser": "Hauptprozess"}.get(kind, kind)
        return "webview", f"Oberfläche (WebView2, {what})"
    if "callrec.asr.worker" in joined:
        return "worker", "Transkriptions-Arbeitsprozess"
    if "callrec.speakers.worker" in joined:
        return "worker", "Sprechertrennungs-Arbeitsprozess"
    if "update_helper" in joined:
        return "worker", "Update-Helfer"
    if low.startswith("python") and "callrec" in joined:
        return "app", "CallRecorder (App)"
    return "other", name


def find_app(procs: dict[int, Proc], hint_pid: int = 0, cmdline: Callable[[int], list[str]] = _cmdline) -> int:
    """PID of the running CallRecorder app: the pid in audio-status.json if it is still a callrec python,
    else a python process whose command line runs callrec (tray)."""
    if hint_pid and hint_pid in procs and procs[hint_pid].name.lower().startswith("python"):
        return hint_pid
    me = os.getpid()
    for pid, p in procs.items():
        if pid == me or not p.name.lower().startswith("python"):
            continue
        cmd = cmdline(pid)
        joined = " ".join(cmd)
        if "callrec" in joined and not any(m in joined for m in ("asr.worker", "speakers.worker", " perf")):
            return pid
    return 0


def _descendants(procs: dict[int, Proc], root: int) -> list[int]:
    kids: dict[int, list[int]] = {}
    for pid, p in procs.items():
        kids.setdefault(p.ppid, []).append(pid)
    out, stack = [], [root]
    while stack:
        cur = stack.pop()
        for k in kids.get(cur, []):
            if k not in out and k != root:
                out.append(k)
                stack.append(k)
    return out


def _status() -> dict[str, Any]:
    try:
        from callrec.housekeeping import status_file

        return dict(json.loads(status_file().read_text(encoding="utf-8")))
    except Exception:  # noqa: BLE001
        return {}


def measure(seconds: float = 60.0, *, core: Any = None, snapshot: Callable[[], dict[int, Proc]] = _snapshot,
            cmdline: Callable[[int], list[str]] = _cmdline, sleep: Callable[[float], None] = time.sleep,
            clock: Callable[[], float] = time.monotonic, status: Callable[[], dict[str, Any]] = _status,
            power: Any = None, app_pid: int = 0) -> dict[str, Any]:
    """Two CPU samples ``seconds`` apart. ``core``: the web UI's core when run inside the app (counters and
    throttle state from memory instead of audio-status.json)."""
    own = None
    try:
        import psutil

        own = psutil.Process()
        own_cpu0 = sum(own.cpu_times()[:2])
    except Exception:  # noqa: BLE001
        own_cpu0 = 0.0
    st0 = status() if core is None else {}
    t0 = clock()
    a = snapshot()
    counters0 = loop_counters() if core is not None else (st0.get("loops") or {})
    sleep(seconds)
    b = snapshot()
    dt = max(0.001, clock() - t0)
    st1 = status() if core is None else {}
    counters1 = loop_counters() if core is not None else (st1.get("loops") or {})
    app = app_pid or (os.getpid() if core is not None else find_app(b, int(st1.get("pid") or 0), cmdline))
    family = (set(_descendants(b, app)) | {app}) if app else set()
    procs: list[Proc] = []
    for pid, p in b.items():
        if pid not in a:
            continue  # started during the measurement: no reference value
        p.cpu_pct = max(0.0, (p.cpu_s - a[pid].cpu_s) / dt * 100.0)
        if pid in family:
            p.cmdline = cmdline(pid)
            p.group, p.label = label_for(p.name, p.cmdline)
            if pid == app:
                p.group, p.label = "app", "CallRecorder (App)"
        else:
            p.group, p.label = "other", p.name
        procs.append(p)
    ours = sorted((p for p in procs if p.pid in family), key=lambda p: -p.cpu_pct)
    others: dict[str, float] = {}
    for p in procs:
        if p.pid not in family and p.pid != os.getpid() and p.name.lower() not in ("system idle process", "idle", ""):
            key = p.name.lower()
            others[key] = others.get(key, 0.0) + p.cpu_pct
    top_others = sorted(others.items(), key=lambda kv: -kv[1])[:5]
    logical = os.cpu_count() or 1
    if core is not None:
        from callrec import throttle

        thr = throttle.current(core.cfg.processing.during_call).to_dict()
    else:
        thr = dict(st1.get("throttle") or {})
    from callrec.power import power_state

    pw = power if power is not None else power_state()
    try:
        own_cpu = sum(own.cpu_times()[:2]) - own_cpu0 if own is not None else 0.0
    except Exception:  # noqa: BLE001
        own_cpu = 0.0
    # counters: from memory (in the app) or from two audio-status.json snapshots (written every 30 s)
    span = dt if core is not None else float(st1.get("at_epoch") or 0) - float(st0.get("at_epoch") or 0)
    rates: dict[str, dict[str, float]] = {}
    if span > 1.0:
        for name, c1 in counters1.items():
            c0 = counters0.get(name) or {}
            rates[name] = {k: round((float(v) - float(c0.get(k, 0))) / span * 3600.0, 1)
                           for k, v in c1.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    rep = {
        "seconds": round(dt, 1), "logical_cpus": logical, "app_pid": app,
        "ours": [{"pid": p.pid, "label": p.label, "group": p.group, "cpu_pct": round(p.cpu_pct, 1),
                  "threads": p.threads} for p in ours],
        "ours_total_pct": round(sum(p.cpu_pct for p in ours), 1),
        "others": [{"name": n, "cpu_pct": round(v, 1)} for n, v in top_others],
        "system_pct": round(sum(p.cpu_pct for p in procs if p.name.lower() not in ("system idle process", "idle"))
                            / logical, 1),
        "loops_per_hour": rates, "loops": counters1,
        "throttle": thr, "recording": bool(st1.get("recording")) if core is None else bool(core.controller.is_recording),
        "power": pw.to_dict() if hasattr(pw, "to_dict") else {},
        "self_cpu_s": round(own_cpu, 3),
    }
    rep["verdict"] = verdict(rep)
    return rep


def verdict(rep: dict[str, Any]) -> str:
    """One German sentence: where the load is."""
    ours = rep.get("ours") or []
    total = float(rep.get("ours_total_pct") or 0.0)
    others = rep.get("others") or []
    top_other = others[0] if others else None
    if not ours and not rep.get("app_pid"):
        return "CallRecorder läuft nicht (oder wurde nicht gefunden) – gemessen wurden nur die anderen Prozesse."
    if not ours or total < 25.0:
        if top_other is not None and float(top_other["cpu_pct"]) >= 25.0:
            return (f"CallRecorder verursacht wenig Last ({total:.0f} % eines Kerns); Hauptlast außerhalb: "
                    f"{top_other['name']} ({top_other['cpu_pct']:.0f} % eines Kerns).")
        return f"CallRecorder verursacht wenig Last ({total:.0f} % eines Kerns); der Rechner ist insgesamt wenig belastet."
    top = ours[0]
    thr = rep.get("throttle") or {}
    hint = ""
    if top["group"] == "worker" and thr.get("action") != "pause":
        hint = (" Tipp: Einstellungen › Verarbeitung › „Während eines Anrufs“ auf „Anhalten“ stellen."
                if thr.get("reason") else "")
    return f"Hauptlast: {top['label']} mit {top['threads']} Threads ({top['cpu_pct']:.0f} % eines Kerns).{hint}"


def format_report(rep: dict[str, Any]) -> str:
    lines = [f"CPU-Last über {rep['seconds']:.0f} s ({rep['logical_cpus']} logische Prozessoren; 100 % = ein Kern "
             f"voll ausgelastet; Rechner gesamt {rep['system_pct']:.0f} %)", ""]
    lines.append("CallRecorder:")
    if not rep["ours"]:
        lines.append("  (laufende App nicht gefunden)")
    for p in rep["ours"]:
        lines.append(f"  {p['cpu_pct']:6.1f} %  {p['threads']:3d} Threads  PID {p['pid']:<6d} {p['label']}")
    lines.append(f"  {rep['ours_total_pct']:6.1f} %  zusammen")
    lines.append("")
    lines.append("Größte andere Prozesse:")
    for o in rep["others"]:
        lines.append(f"  {o['cpu_pct']:6.1f} %  {o['name']}")
    thr = rep.get("throttle") or {}
    lines.append("")
    if thr:
        state = {"full": "läuft mit voller Kraft" if not thr.get("override") else "läuft trotz Call (von Hand)",
                 "pause": "pausiert", "gentle": "gedrosselt (Sparmodus)", "reduce": "halbe Kraft"}.get(
            str(thr.get("action")), str(thr.get("action")))
        why = f" – {thr['reason']}" if thr.get("reason") else " – kein Call, keine Aufnahme"
        lines.append(f"Verarbeitung: {state}{why} (Einstellung „{thr.get('mode')}“: {thr.get('rule')})")
    pw = rep.get("power") or {}
    if pw:
        bat = "kein Akku" if pw.get("on_battery") is None else ("Akkubetrieb" if pw.get("on_battery") else "Netzteil")
        saver = ", Energiesparmodus an" if pw.get("saver") else ""
        pct = f", {pw['percent']} %" if pw.get("percent") is not None else ""
        lines.append(f"Strom: {bat}{pct}{saver}. Temperatur: von Windows ohne Administratorrechte nicht lesbar.")
    rates = rep.get("loops_per_hour") or {}
    if rates:
        lines.append("")
        lines.append("Schleifen der App (hochgerechnet pro Stunde):")
        for name, vals in rates.items():
            if vals:
                lines.append(f"  {name}: " + ", ".join(f"{k} {v:g}" for k, v in vals.items()))
    lines.append("")
    lines.append(f"Ergebnis: {rep['verdict']}")
    lines.append(f"(Diese Messung selbst: {rep['self_cpu_s']:.2f} s CPU.)")
    return "\n".join(lines)


def main(seconds: float, as_json: bool = False, out: Any = None) -> int:
    out = out or sys.stdout
    print(f"Messe {seconds:.0f} s lang die CPU-Last … (währenddessen normal weiterarbeiten / telefonieren)", file=out,
          flush=True)
    rep = measure(seconds)
    print(json.dumps(rep, ensure_ascii=False, indent=2) if as_json else format_report(rep), file=out)
    return 0


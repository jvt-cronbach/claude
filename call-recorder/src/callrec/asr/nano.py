"""The Transcribe 2 Nano experiment (0.5): set up on request, self-test, remove - parent side.

Nothing of this is part of the normal installation or of an update. „Versuch: Transcribe 2 Nano
einrichten“ (settings) / ``callrec asr install nano``:

1. shows what will be downloaded (:func:`install_plan`);
2. checks with ``pip install --dry-run --report`` that the pinned packages of ``requirements-nano.txt``
   (with ``constraints-win.txt``) only ADD packages to the app's environment - an installed package
   would never be changed (otherwise: refused, nothing done);
3. installs them, downloads the model at a pinned revision (worker ``--nano-download``, the progress
   machinery of the Whisper download) and verifies the files (sizes and hashes known beforehand;
   hashes of all other files are recorded on this first download);
4. runs the self-test (worker ``--nano-selftest``): load, transcribe the German and English reference
   clips of the model repository, check the word timestamps, compare with Whisper, and run the app's
   own piece/row/timestamp path;
5. only then writes the state file - the engine becomes selectable.

Any failure removes what this run added (packages, model) - the installation is as before. „Versuch
entfernen“ uninstalls the packages it added (never one the app itself needs) and deletes the model.

The updater knows the optional requirements file: when the experiment is installed, an update that
changes the requirement files reinstalls ``requirements-nano.txt`` too (with the venv copy for the
rollback, :mod:`callrec.update_helper`); a changed file means the self-test must run again before the
engine is used (:func:`status`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from callrec import paths

log = logging.getLogger(__name__)

REPO = "CohereLabs/cohere-transcribe-2.0-nano"
# The revision and the expected files below are those pinned by the independent C implementation
# antirez/cohere-asr.c (models.json, commit 41d2e04, 2026-12-10) - huggingface.co itself could not be read
# while this was written. The download is checked against them AND against Hugging Face's own metadata;
# any difference fails the set-up.
REVISION = "5c711e69110b7a9759876fe2e1ad4d831ab7bdc8"
# path -> (size, hash): 64 hex = SHA-256 (files stored with LFS), 40 hex = git blob id
KNOWN_FILES: dict[str, tuple[int, str]] = {
    "model.safetensors": (912147414, "4b59b6cec716eb988ac7e2e519293d42c5ddd6c615f58914849508f6d2bedc14"),
    "config.json": (1936, "ed1cfecb6d0c82285e3c34eff01438c7fd34f3f2"),
    "generation_config.json": (250, "42c2b9b1b90418714b53765425d19b6ebef69ede"),
    "processor_config.json": (1187, "4a1748576c0244f653a3ca291a5f387b19f66460"),
    "tokenizer.json": (1816684, "16371a71ddd4380f565fff11ee3faed9a746fc43"),
    "alignment_tokenizer/tokenizer.json": (1639617, "6945f556ff731cf5188098aaefa083aac70f6ad3"),
    "tests/audio/de_de-1756__row_000453.wav": (320684, "ed737ddb7c2da00db9d7a5ba56dc83294387d7652900b87d02812ba5770fda1c"),
    "tests/audio/de_de-1919__row_000298.wav": (804524, "f53d0f3bb1cbf32cabe82d52607bf6b9091d0d0d6429ef6ac5f3beee673e55be"),
    "tests/audio/en_us-1671__row_000110.wav": (320684, "5463a41f2bee3e2283d053153f07f411d9c81f6c80528781a53027400e180afb"),
    "tests/audio/en_us-1852__row_000300.wav": (821804, "f9dbd1282c3e26246abb4b1e90c617fbfb2505561081b5acc872a2d698aa2039"),
}
SELFTEST_CLIPS = (("de_de-1756__row_000453.wav", "de"), ("de_de-1919__row_000298.wav", "de"),
                  ("en_us-1671__row_000110.wav", "en"), ("en_us-1852__row_000300.wav", "en"))
# the model, its tokenizers/configs (whatever else the processor needs: chat template, tokenizer config ...)
# and only the German and English reference clips
ALLOW_PATTERNS = ["*.json", "*.jinja", "*.txt", "*.model", "model.safetensors",
                  "tests/audio/de_de-*.wav", "tests/audio/en_us-*.wav"]
IGNORE_PATTERNS = ["*.onnx", "*.gguf", "*.bin", "*.pt", "*.pth", "*.msgpack", "*.h5"]
MODEL_BYTES = sum(size for size, _h in KNOWN_FILES.values())
# win_amd64 wheels of requirements-nano.txt for CPython 3.12 (pip download --platform win_amd64, 2026-12-11):
# (download MB, installed MB)
PACKAGE_SIZES_MB: dict[str, tuple[float, float]] = {
    "torch": (120.9, 461.7), "transformers": (13.4, 53.2), "sympy": (6.0, 25.6), "kernels": (2.5, 6.5),
    "networkx": (2.0, 7.0), "sentencepiece": (1.6, 3.5), "pygments": (1.2, 4.4), "setuptools": (0.8, 2.9),
    "mpmath": (0.5, 1.9), "safetensors": (0.3, 0.8), "torchaudio": (0.3, 1.2), "rich": (0.3, 1.2),
    "regex": (0.3, 1.2), "jinja2": (0.1, 0.5), "typer": (0.1, 0.5), "markdown-it-py": (0.1, 0.3),
}
HOSTS_PACKAGES = "pypi.org und files.pythonhosted.org (Python-Pakete)"
HOSTS_MODEL = "huggingface.co und dessen Download-Server (Modell)"
LICENSE = "Apache-2.0 (Modell CohereLabs/cohere-transcribe-2.0-nano; ebenso Transformers und PyTorch: BSD-3)"
STATE_VERSION = 1

ProgressFn = Callable[[float | None, str], None]


class NanoError(RuntimeError):
    """Plain-German reason why setting up / removing the experiment failed."""


def app_root() -> Path:
    return Path(__file__).resolve().parents[3]


def requirements_file() -> Path:
    return app_root() / "requirements-nano.txt"


def constraints_file() -> Path:
    return app_root() / "constraints-win.txt"


def model_root() -> Path:
    return paths.models_dir() / "nano"


def state_file() -> Path:
    return paths.data_dir() / "experiments" / "nano.json"


def attempt_file() -> Path:
    """Outcome of the last set-up attempt (informational only; the installation itself is unchanged)."""
    return paths.data_dir() / "experiments" / "nano_last_attempt.json"


def pending_file() -> Path:
    """Written before the set-up changes anything, removed once it is done or rolled back. Still there at the next
    start = the set-up was ended hard (app killed, PC off): it holds the packages present BEFORE, so that „Versuch
    entfernen“ and a new set-up know exactly what the experiment added."""
    return paths.data_dir() / "experiments" / "nano_pending.json"


def load_pending() -> dict[str, Any]:
    try:
        data = json.loads(pending_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and isinstance(data.get("before"), dict) else {}
    except (OSError, ValueError):
        return {}


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pinned_packages(path: Path | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        text = (path or requirements_file()).read_text(encoding="utf-8")
    except OSError:
        return out
    # a requirement may continue over several lines (``\``) with its ``--hash=sha256:...`` options
    for line in re.sub(r"\\\r?\n", " ", text).splitlines():
        line = re.sub(r"\s--hash=\S+", "", " " + line.split("#", 1)[0]).strip()
        m = re.fullmatch(r"([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.+\-]+)(\s*;.*)?", line)
        if m:
            out.append((norm(m.group(1)), m.group(2)))
    return out


def base_packages() -> set[str]:
    """Packages the app itself needs (never uninstalled by „Versuch entfernen“)."""
    names: set[str] = set()
    for f in ("requirements.txt", "constraints-win.txt", "requirements-cuda.txt", "requirements-dev.txt"):
        try:
            text = (app_root() / f).read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            m = re.match(r"\s*([A-Za-z0-9_.\-]+)\s*(==|>=|<=|~=|;|$)", line.split("#", 1)[0])
            if m and m.group(1):
                names.add(norm(m.group(1)))
    return names | {"pip", "callrec"} | installed_dependencies(names)


def installed_dependencies(roots: set[str]) -> set[str]:
    """Everything the installed packages ``roots`` depend on, transitively (markers evaluated on this PC).

    A package of the app's environment that no requirement file names - ``colorama``, which click and tqdm pull in
    on Windows only and which requirements-nano.txt pins as well - is never uninstalled by „Versuch entfernen“."""
    from importlib import metadata

    try:
        from packaging.requirements import Requirement
    except ImportError:  # pragma: no cover - packaging is part of the environment
        Requirement = None  # type: ignore[assignment,misc]  # noqa: N806
    seen: set[str] = set()
    todo = list(roots)
    while todo:
        try:
            reqs = metadata.distribution(todo.pop()).requires or []
        except Exception:  # noqa: BLE001 - not installed (e.g. the CUDA packages): nothing below it
            continue
        for r in reqs:
            dep = ""
            try:
                if Requirement is not None:
                    req = Requirement(r)
                    if req.marker is not None and not req.marker.evaluate({"extra": ""}):
                        continue
                    dep = norm(req.name)
            except Exception:  # noqa: BLE001 - unparsable: keep the name, to be safe
                dep = ""
            if not dep:
                m = re.match(r"\s*([A-Za-z0-9_.\-]+)", r)
                dep = norm(m.group(1)) if m else ""
            if dep and dep not in seen:
                seen.add(dep)
                todo.append(dep)
    return seen


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


# -- state -------------------------------------------------------------------------------------------
def load_state() -> dict[str, Any]:
    try:
        data = json.loads(state_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(data: dict[str, Any]) -> None:
    p = state_file()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(p)


def _packages_importable() -> bool:
    import importlib.util

    try:
        return all(importlib.util.find_spec(m) is not None for m in ("torch", "transformers", "torchaudio"))
    except (ImportError, ValueError):
        return False


@dataclass
class Status:
    state: str  # absent | ready | selftest_needed | broken
    text: str
    model_dir: str = ""
    selftest: dict[str, Any] = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def to_dict(self) -> dict[str, Any]:
        return {"state": self.state, "text": self.text, "ready": self.ready, "model_dir": self.model_dir,
                "selftest": self.selftest}


def status(state: dict[str, Any] | None = None, importable: Callable[[], bool] = _packages_importable) -> Status:
    """Is the engine selectable? Only after a passed self-test with the current requirement pins."""
    st = load_state() if state is None else state
    if not st:
        if state is None and load_pending():
            return Status("broken", "Eine Einrichtung wurde unterbrochen – „Versuch entfernen“ räumt auf (entfernt "
                                    "nur, was sie hinzugefügt hat).")
        return Status("absent", "Nicht eingerichtet.")
    model_dir = str(st.get("model_dir") or "")
    if not Path(model_dir, "model.safetensors").is_file():
        return Status("broken", "Das Modell fehlt – „Versuch entfernen“ und neu einrichten.", model_dir)
    if not importable():
        return Status("broken", "Die Pakete des Versuchs fehlen – „Versuch entfernen“ und neu einrichten.", model_dir)
    if st.get("requirements_sha256") != file_sha256(requirements_file()):
        return Status("selftest_needed", "Nach einem Update geänderte Paketversionen – bitte den Selbsttest "
                                         "wiederholen.", model_dir, dict(st.get("selftest") or {}))
    if not (st.get("selftest") or {}).get("ok"):
        return Status("selftest_needed", "Selbsttest nicht bestanden.", model_dir, dict(st.get("selftest") or {}))
    rtf = (st.get("selftest") or {}).get("rtf")
    extra = f" Selbsttest bestanden (Echtzeitfaktor {rtf:.2f}).".replace(".", ",", 1) if isinstance(rtf, float) else ""
    return Status("ready", "Eingerichtet." + extra, model_dir, dict(st.get("selftest") or {}))


_READY_CACHE: dict[str, Any] = {}


def is_ready() -> bool:
    """:func:`status` ``.ready``, cached while the state file is unchanged (the recording list asks per row)."""
    try:
        try:
            key: Any = (state_file().stat().st_mtime_ns, id(status))
        except OSError:
            key = (None, id(status))
        if _READY_CACHE.get("key") == key and time.monotonic() - float(_READY_CACHE.get("at", 0.0)) < 30.0:
            return bool(_READY_CACHE["value"])
        value = status().ready
        _READY_CACHE.update(key=key, value=value, at=time.monotonic())
        return value
    except Exception:  # noqa: BLE001 - never break a transcription over the experiment's status
        return False


def engine_spec(st: dict[str, Any] | None = None) -> dict[str, Any]:
    st = load_state() if st is None else st
    return {"model_dir": str(st.get("model_dir") or ""), "revision": str(st.get("revision") or REVISION),
            "batch_clips": 2}


# -- plan --------------------------------------------------------------------------------------------
def install_plan() -> dict[str, Any]:
    pins = pinned_packages()
    rows: list[dict[str, Any]] = []
    dl = inst = 0.0
    for name, version in pins:
        d, i = PACKAGE_SIZES_MB.get(name, (0.1, 0.2))
        dl, inst = dl + d, inst + i
        rows.append({"name": name, "version": version, "download_mb": d, "installed_mb": i})
    rows.sort(key=lambda r: -float(r["download_mb"]))
    return {"packages": rows, "download_mb": round(dl, 1), "installed_mb": round(inst, 1),
            "model_mb": round(MODEL_BYTES / 1e6, 1), "repo": REPO, "revision": REVISION,
            "hosts": [HOSTS_PACKAGES, HOSTS_MODEL], "license": LICENSE, "python": sys.version.split()[0],
            "platform_ok": sys.platform == "win32" and sys.version_info[:2] in ((3, 12), (3, 13))}


def _mb(x: float) -> str:
    return (f"{x / 1000:.2f} GB" if x >= 1000 else f"{x:.0f} MB").replace(".", ",")


def plan_text(plan: dict[str, Any] | None = None) -> str:
    p = plan or install_plan()
    big = [r for r in p["packages"] if r["download_mb"] >= 1.0]
    small = [r for r in p["packages"] if r["download_mb"] < 1.0]
    lines = [
        "Versuch: Transcribe 2 Nano (Cohere) als zweite Transkriptions-Engine einrichten.",
        "Whisper bleibt der Standard; Nano wird nie automatisch gewählt.",
        "",
        f"Python-Pakete (fest gepinnt, nur neu hinzugefügt – kein vorhandenes Paket wird verändert): "
        f"etwa {_mb(p['download_mb'])} Download, {_mb(p['installed_mb'])} auf der Festplatte:",
        *[f"  {r['name']} {r['version']} – {_mb(r['download_mb'])}" for r in big],
        f"  sowie {len(small)} kleine Pakete: " + ", ".join(f"{r['name']} {r['version']}" for r in small),
        f"Modell: {p['repo']} (Stand {p['revision'][:10]}) – etwa {_mb(p['model_mb'])}, Dateien werden geprüft.",
        f"Quellen: {p['hosts'][0]}; {p['hosts'][1]}.",
        f"Lizenz: {p['license']}.",
        "",
        "Danach läuft ein Selbsttest (Modell laden, zwei deutsche und zwei englische Beispielsätze aus dem "
        "Modell-Repository transkribieren, Wort-Zeitstempel prüfen, mit Whisper vergleichen). Erst dann ist "
        "Nano auswählbar. Schlägt ein Schritt fehl, wird alles Hinzugefügte wieder entfernt.",
        "Glossar und Zusatzkontext wirken bei Nano nicht (das Modell hat dafür keinen Mechanismus); die "
        "Korrekturliste gilt weiter.",
    ]
    if not p["platform_ok"]:
        lines.append(f"Hinweis: geprüft nur für Windows 64 Bit mit Python 3.12/3.13 (hier: Python {p['python']}, "
                     f"{sys.platform}).")
    return "\n".join(lines)


# -- running pip and workers ------------------------------------------------------------------------
def pip_install_args() -> list[str]:
    """``pip install`` arguments of the experiment (set-up and its dry run; the update helper uses the same): every
    package pinned with the SHA-256 of its files on PyPI (hash-checking mode), the app's pins as constraints."""
    return ["--require-hashes", "-r", str(requirements_file()), "-c", str(constraints_file())]


def _python() -> str:
    from callrec.asr.transcriber import console_python

    return console_python()


def run_pip(args: list[str], on_line: Callable[[str], None] = lambda s: None, timeout: float = 3600) -> tuple[int, str]:
    """``python -m pip ...`` in the app's environment (no console window); returns (code, last output)."""
    cmd = [_python(), "-m", "pip", "--disable-pip-version-check", "--no-input", *args]
    log.info("Versuch Nano: %s", " ".join(cmd))
    flags = 0x08000000 if sys.platform == "win32" else 0
    proc = subprocess.Popen(cmd, cwd=str(app_root()), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,  # noqa: S603
                            text=True, encoding="utf-8", errors="replace", creationflags=flags)
    tail: list[str] = []
    started = time.monotonic()
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            tail = (tail + [line])[-40:]
            on_line(line)
        if time.monotonic() - started > timeout:
            proc.kill()
            break
    rc = proc.wait()
    return rc, "\n".join(tail)


def installed_packages(pip: Callable[..., tuple[int, str]] = run_pip) -> dict[str, str]:
    lines: list[str] = []
    rc, out = pip(["list", "--format=json"], lines.append)
    if rc != 0:
        raise NanoError(f"Paketliste nicht lesbar (pip, Code {rc}).")
    text = "\n".join(lines) if lines else out
    try:
        start = text.index("[")
        return {norm(d["name"]): str(d["version"]) for d in json.loads(text[start:text.rindex("]") + 1])}
    except (ValueError, KeyError) as exc:
        raise NanoError("Paketliste nicht lesbar (pip).") from exc


def dry_run_changes(report: dict[str, Any], installed: dict[str, str]) -> tuple[list[str], list[str]]:
    """(added "name version", changed "name a -> b") from a ``pip install --dry-run --report`` report."""
    added, changed = [], []
    for item in report.get("install") or []:
        md = item.get("metadata") or {}
        name, version = norm(str(md.get("name", ""))), str(md.get("version", ""))
        if not name:
            continue
        if name in installed:
            if installed[name] != version:
                changed.append(f"{name} {installed[name]} → {version}")
        else:
            added.append(f"{name} {version}")
    return added, changed


def pip_line_text(line: str) -> str:
    """A short German progress text for a pip output line ("" = not interesting)."""
    m = re.match(r"\s*(Downloading|Collecting|Using cached)\s+(\S+)", line)
    if m:
        what = m.group(2).rsplit("/", 1)[-1].split("-")[0]
        return f"Pakete: {what} wird geladen" if m.group(1) != "Collecting" else f"Pakete: {what} wird geprüft"
    if line.startswith("Installing collected packages"):
        return "Pakete werden installiert (kann einige Minuten dauern) …"
    return ""


# -- set-up --------------------------------------------------------------------------------------------
WORKER_TIMEOUT_S = 30 * 60.0  # self-test / Whisper reference worker (normally 1-3 min)


def kill_after(proc: Any, seconds: float, flag: list[str], clock: Callable[[], float] = time.monotonic,
               sleep: Callable[[float], None] = time.sleep) -> bool:
    """Control thread of a worker: kill it after ``seconds``; appends a reason to ``flag``. True = killed."""
    end = clock() + seconds
    while proc.poll() is None:
        if clock() >= end:
            flag.append(f"Zeitlimit von {seconds / 60:.0f} min überschritten")
            try:
                proc.kill()
            except OSError:
                pass
            return True
        sleep(1.0)
    return False


@dataclass
class Installer:
    """One set-up run. The steps are injectable for tests (``pip``, ``worker``)."""

    whisper_model: str = "large-v3-turbo"
    whisper_root: str = ""
    threads: int = 0
    progress: ProgressFn = lambda f, m: None
    pip: Callable[..., tuple[int, str]] = run_pip
    worker: Callable[[list[str], Callable[[str], None]], int] | None = None
    cancelled: Callable[[], bool] = lambda: False
    log_lines: list[str] = field(default_factory=list)
    _timed_out: list[str] = field(default_factory=list)

    def _say(self, text: str, frac: float | None = None) -> None:
        self.log_lines.append(text)
        log.info("Versuch Nano: %s", text)
        self.progress(frac, text)

    def _check_cancel(self) -> None:
        if self.cancelled():
            raise NanoError("Abgebrochen.")

    def _run_worker(self, args: list[str], feed: Callable[[str], None]) -> int:
        if self.worker is not None:
            return self.worker(args, feed)
        from callrec.asr.transcriber import console_python, run_child

        cmd = [console_python(), "-m", "callrec.asr.worker", *args]
        # 0.5 review: a hung self-test (deadlock in a native runtime, a model that never finishes) must not keep
        # the set-up "running" forever - it is ended and the set-up rolled back; the download has its own
        # network timeouts and may take long on a slow line
        limit = None if "--nano-download" in args else WORKER_TIMEOUT_S
        timed_out = self._timed_out

        def control(proc: Any) -> None:
            if limit:
                kill_after(proc, limit, timed_out)

        return run_child(cmd, paths.log_dir() / "nano.log", feed, control=control if limit else None,
                         role="experiment")

    def run(self) -> dict[str, Any]:
        if load_state():
            raise NanoError("Der Versuch ist schon eingerichtet („Versuch entfernen“ setzt ihn zurück).")
        req = requirements_file()
        if not req.is_file():
            raise NanoError(f"{req.name} fehlt im Programmordner.")
        pending = load_pending()  # an earlier set-up was ended hard: its baseline still holds
        before_model = bool(pending.get("model_existed")) if pending else model_root().exists()
        before: dict[str, str] = {}
        added_pkgs: list[str] = []
        attempt: dict[str, Any] = {"at": datetime.now().astimezone().isoformat(timespec="seconds"), "ok": False}
        try:
            self._say("Prüfe die Python-Umgebung …", None)
            now_installed = installed_packages(self.pip)
            if pending:
                before = {str(k): str(v) for k, v in pending["before"].items()}
            else:
                before = now_installed
                p = pending_file()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({"before": before, "model_existed": before_model, "at": attempt["at"]}),
                             encoding="utf-8")
            with tempfile.TemporaryDirectory() as tmp:
                rep = Path(tmp) / "report.json"
                rc, out = self.pip(["install", "--dry-run", "--quiet", "--report", str(rep), *pip_install_args()])
                if rc != 0 or not rep.exists():
                    raise NanoError(f"Die Pakete lassen sich hier nicht installieren (pip, Code {rc}): {out[-300:]}")
                report = json.loads(rep.read_text(encoding="utf-8"))
            added, changed = dry_run_changes(report, now_installed)
            if changed:
                raise NanoError("Die Einrichtung würde vorhandene Pakete verändern – abgebrochen, nichts installiert: "
                                + ", ".join(changed))
            self._check_cancel()
            self._say(f"Installiere {len(added)} Pakete (etwa {_mb(install_plan()['download_mb'])}) …", 0.02)

            def on_line(line: str) -> None:
                text = pip_line_text(line)
                if text:
                    self.progress(None, text)

            rc, out = self.pip(["install", *pip_install_args()], on_line)
            after = installed_packages(self.pip)
            added_pkgs = sorted(n for n in after if n not in before)
            if rc != 0:
                raise NanoError(f"Installation der Pakete fehlgeschlagen (pip, Code {rc}): {out[-300:]}")
            changed_now = [n for n in before if n in after and after[n] != before[n]]
            if changed_now:
                raise NanoError("Vorhandene Pakete wurden verändert: " + ", ".join(changed_now))
            self._check_cancel()
            model_dir, files = self._download()
            self._check_cancel()
            selftest = self._selftest(model_dir)
            attempt["selftest"] = selftest
            if not selftest.get("ok"):
                failed = [f"{c['name']}: {c.get('detail', '')}" for c in selftest.get("checks") or [] if not c.get("ok")]
                raise NanoError("Selbsttest nicht bestanden – " + ("; ".join(failed[:4]) or "keine Prüfung lief"))
            state = {"version": STATE_VERSION, "installed_at": attempt["at"], "repo": REPO, "revision": REVISION,
                     "model_dir": model_dir, "files": files, "packages": [f"{n}=={after[n]}" for n in added_pkgs],
                     "requirements_sha256": file_sha256(req), "selftest": selftest,
                     "python": sys.version.split()[0]}
            save_state(state)
            pending_file().unlink(missing_ok=True)
            attempt["ok"] = True
            self._say("Eingerichtet: Transcribe 2 Nano ist jetzt als Versuch auswählbar.", 1.0)
            return state
        except BaseException as exc:
            attempt["error"] = str(exc)
            self._say(f"Einrichtung fehlgeschlagen: {exc} – stelle den vorherigen Stand her …", None)
            self._rollback(before, added_pkgs, before_model)
            raise
        finally:
            try:
                p = attempt_file()
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps({**attempt, "log": self.log_lines[-30:]}, ensure_ascii=False, indent=1),
                             encoding="utf-8")
            except OSError:
                pass

    def _rollback(self, before: dict[str, str], added: list[str], model_existed: bool) -> None:
        complete = bool(before)  # without the baseline nothing certain can be said: the marker stays
        try:
            now = installed_packages(self.pip) if before else {}
        except NanoError:
            now, complete = {}, False
        new = sorted(set(added) | {n for n in now if before and n not in before})
        new = [n for n in new if n not in base_packages()]
        if new:
            rc, out = self.pip(["uninstall", "-y", *new])
            if rc != 0:
                complete = False
                log.warning("Versuch Nano: Pakete nicht vollständig entfernt (%s): %s", rc, out[-300:])
        if not model_existed:
            shutil.rmtree(model_root(), ignore_errors=True)
        state_file().unlink(missing_ok=True)
        if complete:  # else „Versuch entfernen“ (status "broken") finishes the job with the marker's baseline
            pending_file().unlink(missing_ok=True)

    def _download(self) -> tuple[str, dict[str, str]]:
        from callrec.asr.download import DownloadDisplay

        self._say(f"Lade das Modell (etwa {_mb(MODEL_BYTES / 1e6)}) …", None)
        display = DownloadDisplay()
        result: dict[str, Any] = {}

        def feed(line: str) -> None:
            parts = line.strip().split()
            if not parts:
                return
            if parts[0] in ("DOWNLOAD", "DOWNLOADDISK"):
                text = display.feed(parts)
                if text:
                    self.progress(display.frac, text)
            elif parts[0] == "NANOFILES":
                try:
                    result.update(json.loads(line.split(" ", 1)[1]))
                except ValueError:
                    pass
            elif parts[0] == "FAILED":
                result["error"] = line.split(" ", 1)[-1]

        rc = self._run_worker(["--nano-download", "--download-root", str(model_root()),
                               "--out", str(model_root() / "download_result.json")], feed)
        res_path = model_root() / "download_result.json"
        if res_path.exists():
            try:
                result.update(json.loads(res_path.read_text(encoding="utf-8")))
            finally:
                res_path.unlink(missing_ok=True)
        if rc != 0 or not result.get("model_dir"):
            raise NanoError(f"Modell-Download fehlgeschlagen: {result.get('error') or f'Code {rc}'} "
                            f"(Details: {paths.log_dir() / 'nano.log'})")
        return str(result["model_dir"]), dict(result.get("files") or {})

    def _selftest(self, model_dir: str) -> dict[str, Any]:
        self._say("Selbsttest läuft (Modell laden, Beispielsätze transkribieren) …", None)
        with tempfile.TemporaryDirectory() as tmp:
            job = {"model_dir": model_dir, "threads": self.threads,
                   "clips": [{"name": name.split("__")[0], "path": str(Path(model_dir, "tests", "audio", name)),
                              "language": lang} for name, lang in SELFTEST_CLIPS],
                   "whisper": {"model": self.whisper_model, "download_root": self.whisper_root}}
            job_path, out_path = Path(tmp) / "job.json", Path(tmp) / "result.json"
            refs_path = Path(tmp) / "references.json"

            def feed(line: str) -> None:
                if line.startswith("SELFTEST "):
                    self.progress(None, f"Selbsttest: {line.split(' ', 1)[1].strip()}")

            # Whisper's words first, in a process of its own: CTranslate2 and PyTorch each bring an Intel OpenMP
            # runtime and must not compute in one process
            job_path.write_text(json.dumps(job), encoding="utf-8")
            if self._run_worker(["--nano-references", str(job_path), "--out", str(refs_path)], feed) == 0 \
                    and refs_path.exists():
                job["references"] = json.loads(refs_path.read_text(encoding="utf-8"))
            job_path.write_text(json.dumps(job), encoding="utf-8")
            rc = self._run_worker(["--nano-selftest", str(job_path), "--out", str(out_path)], feed)
            if out_path.exists():
                res = json.loads(out_path.read_text(encoding="utf-8"))
            else:
                why = f"{self._timed_out[-1]}, " if self._timed_out else ""
                res = {"ok": False, "checks": [{"name": "Selbsttest", "ok": False,
                                                "detail": f"{why}Prozess endete mit Code {rc} "
                                                          f"(Details: {paths.log_dir() / 'nano.log'})"}]}
        res["at"] = datetime.now().astimezone().isoformat(timespec="seconds")
        return dict(res)


def rerun_selftest(installer: Installer) -> dict[str, Any]:
    """„Selbsttest wiederholen“ (after an update changed the pins): the state keeps everything else."""
    st = load_state()
    if not st:
        raise NanoError("Der Versuch ist nicht eingerichtet.")
    res = installer._selftest(str(st.get("model_dir") or ""))
    st["selftest"] = res
    if res.get("ok"):
        st["requirements_sha256"] = file_sha256(requirements_file())
    save_state(st)
    return res


def selftest_lines(res: dict[str, Any]) -> list[str]:
    out = []
    for c in res.get("checks") or []:
        mark = "übersprungen" if c.get("skipped") else ("ok" if c.get("ok") else "FEHLER")
        out.append(f"{mark}: {c.get('name', '')}" + (f" – {c['detail']}" if c.get("detail") else ""))
    if isinstance(res.get("rtf"), float):
        out.append(f"Echtzeitfaktor im Selbsttest: {res['rtf']:.2f}".replace(".", ","))
    return out


def engine_choice_error(old_engine: str, new_engine: str) -> str:
    """Why the settings may not switch to Nano now ("" = fine): only after a passed self-test."""
    if new_engine != "nano" or old_engine == "nano":
        return ""
    st = status()
    if st.ready:
        return ""
    return f"Transcribe 2 Nano ist nicht auswählbar: {st.text} Zuerst „Versuch: Transcribe 2 Nano einrichten“."


def reset_engine_setting() -> bool:
    """After the removal: ``transcription.engine = "nano"`` in config.toml goes back to Whisper (True = changed)."""
    from callrec.config import load_config, save_config

    cfg = load_config(preset="")
    if cfg.transcription.engine != "nano":
        return False
    cfg.transcription.engine = "whisper"
    save_config(cfg)
    return True


def installer_for(cfg: Any, progress: ProgressFn = lambda f, m: None,
                  cancelled: Callable[[], bool] = lambda: False) -> Installer:
    """An :class:`Installer` with this PC's Whisper model for the self-test comparison."""
    from callrec.asr.transcriber import WhisperSubprocessTranscriber

    tr = WhisperSubprocessTranscriber(cfg.transcription, paths.models_dir() / "whisper")
    return Installer(whisper_model=tr.plan().model_for("cpu"), whisper_root=str(paths.models_dir() / "whisper"),
                     progress=progress, cancelled=cancelled)


# -- removal -----------------------------------------------------------------------------------------
def busy_reason() -> str:
    from callrec.asr.transcriber import _ACTIVE, _ACTIVE_LOCK

    with _ACTIVE_LOCK:
        running = bool(_ACTIVE)
    return "Gerade läuft eine Transkription oder Messung – bitte danach." if running else ""


def remove(pip: Callable[..., tuple[int, str]] = run_pip, progress: ProgressFn = lambda f, m: None) -> list[str]:
    """Uninstall the packages the experiment added (none the app needs) and delete the model. Returns what
    was done (German lines)."""
    st = load_state()
    done: list[str] = []
    keep = base_packages()
    names = {norm(p.split("==")[0]) for p in st.get("packages") or []}
    pending = load_pending()
    if not st:  # a set-up that was interrupted hard
        try:
            inst = installed_packages(pip)
        except NanoError:
            inst = {}
        if pending:  # exactly what was added since it started
            names = {n for n in inst if n not in pending["before"]}
        else:  # no record at all: the pins of the file that are installed now (never what the app needs, below)
            names = {n for n, _v in pinned_packages() if n in inst}
    names = {n for n in names if n not in keep}
    if names:
        progress(None, f"Entferne {len(names)} Pakete …")
        rc, out = pip(["uninstall", "-y", *sorted(names)])
        if rc != 0:
            raise NanoError(f"Pakete nicht entfernt (pip, Code {rc}): {out[-300:]}")
        done.append(f"{len(names)} Pakete entfernt ({', '.join(sorted(names))}).")
    root = model_root()
    if root.exists():
        progress(None, "Lösche das Modell …")
        shutil.rmtree(root, ignore_errors=True)
        done.append(f"Modell gelöscht ({root}).")
    state_file().unlink(missing_ok=True)
    pending_file().unlink(missing_ok=True)
    done.append("Versuch entfernt – transkribiert wird wieder nur mit Whisper.")
    return done

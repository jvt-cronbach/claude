"""Child processes of CallRecorder: marked at the start, tracked while running, reaped when left over.

Parent side
  * :func:`child_env` adds markers to every worker's environment: ``CALLREC_CHILD_ROLE``
    (transcription | speakers | benchmark | download | update), ``CALLREC_PARENT_PID`` and
    ``CALLREC_INSTALL`` (the installation's program folder). Together with the module name in the
    command line (``-m callrec.asr.worker`` …) and the interpreter path of this installation's venv
    they identify OUR workers - an unrelated python process never matches all three.
  * :data:`ACTIVE` - the children a thread of this process is waiting for right now.
  * :func:`reap_idle` - when the processing queue is empty: every marked child of this process that
    nobody waits for (or a transcription/speaker worker although nothing is processed) is logged
    with what it was and terminated.
  * :func:`reap_orphans` - at the app start: marked workers of THIS installation whose parent is
    gone (a crashed or killed earlier instance) are terminated.

Worker side
  * :class:`WorkerGuard` - ends the worker when its parent process is gone, when the parent's
    heartbeat on stdin stops (the parent forgot it), or when writing to the parent blocks for long.
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

ROLE_ENV, PARENT_ENV, INSTALL_ENV, HEARTBEAT_ENV = ("CALLREC_CHILD_ROLE", "CALLREC_PARENT_PID", "CALLREC_INSTALL",
                                                     "CALLREC_HEARTBEAT_S")
ROLES = ("transcription", "speakers", "benchmark", "download", "update")
ROLE_TEXT = {"transcription": "Transkription", "speakers": "Sprechertrennung", "benchmark": "Geschwindigkeitsmessung",
             "download": "Modell-Download", "update": "Update-Helfer", "experiment": "Versuch Transcribe 2 Nano"}
WORKER_MODULES = ("callrec.asr.worker", "callrec.speakers.worker")
HEARTBEAT_S = 30.0
UPDATE_MAX_AGE_S = 6 * 3600.0  # the update helper outlives the app on purpose; only a hung one is ended
GRACE_S = 30.0  # a worker that was just started may not be registered yet


def install_root() -> str:
    """The program folder of this installation (``.../call-recorder``)."""
    return str(Path(__file__).resolve().parents[2])


def child_env(role: str, base: dict[str, str] | None = None, heartbeat: bool = False) -> dict[str, str]:
    env = dict(os.environ if base is None else base)
    env[ROLE_ENV] = role
    env[PARENT_ENV] = str(os.getpid())
    env[INSTALL_ENV] = install_root()
    if heartbeat:
        env[HEARTBEAT_ENV] = str(int(HEARTBEAT_S))
    else:
        env.pop(HEARTBEAT_ENV, None)
    return env


def role_for(cmd: list[str]) -> str:
    joined = " ".join(cmd)
    if "--benchmark" in cmd or "--benchmark-engines" in cmd:
        return "benchmark"
    if "--nano-selftest" in cmd or "--nano-download" in cmd or "--nano-references" in cmd:
        return "experiment"
    if "--download-only" in cmd:
        return "download"
    if "callrec.speakers.worker" in joined:
        return "speakers"
    if "update_helper" in joined:
        return "update"
    return "transcription"


# ---------------------------------------------------------------------------
# registry of children this process waits for
# ---------------------------------------------------------------------------
@dataclass
class Child:
    pid: int
    role: str
    started: float
    cmd: str
    proc: Any = None

    def describe(self, now: float | None = None) -> str:
        age = int((time.time() if now is None else now) - self.started)
        return f"{ROLE_TEXT.get(self.role, self.role)} (PID {self.pid}, seit {age} s)"


@dataclass
class ChildRegistry:
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _children: dict[int, Child] = field(default_factory=dict)
    reaped: list[str] = field(default_factory=list)

    def add(self, proc: Any, role: str, cmd: list[str]) -> None:
        with self._lock:
            self._children[int(proc.pid)] = Child(int(proc.pid), role, time.time(), " ".join(cmd)[:300], proc)

    def remove(self, proc: Any) -> None:
        with self._lock:
            self._children.pop(int(proc.pid), None)

    def active(self) -> list[Child]:
        with self._lock:
            return list(self._children.values())

    def pids(self) -> set[int]:
        with self._lock:
            return set(self._children)


ACTIVE = ChildRegistry()

_WRITE_LOCKS: dict[int, threading.Lock] = {}


def write_line(proc: Any, line: str) -> bool:
    """Write one control line to a worker's stdin (heartbeat and LANES may come from two threads)."""
    lock = _WRITE_LOCKS.setdefault(id(proc), threading.Lock())
    with lock:
        try:
            proc.stdin.write(line if line.endswith("\n") else line + "\n")
            proc.stdin.flush()
            return True
        except (OSError, ValueError, AttributeError):
            return False


def start_heartbeat(proc: Any, interval: float = HEARTBEAT_S) -> threading.Thread:
    """Parent: write ``PING`` to the worker every ``interval`` s while it runs (stops with it)."""

    def run() -> None:
        while proc.poll() is None:
            _sleep_until(proc, interval)
            if proc.poll() is not None or not write_line(proc, "PING"):
                break
        _WRITE_LOCKS.pop(id(proc), None)

    t = threading.Thread(target=run, name="worker-heartbeat", daemon=True)
    t.start()
    return t


def _sleep_until(proc: Any, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end and proc.poll() is None:
        time.sleep(min(0.5, seconds))


# ---------------------------------------------------------------------------
# finding our children (psutil; no audio API)
# ---------------------------------------------------------------------------
@dataclass
class ProcInfo:
    pid: int
    ppid: int
    name: str
    exe: str
    cmdline: list[str]
    environ: dict[str, str] | None  # None = not readable
    create_time: float
    handle: Any = None

    @property
    def role(self) -> str:
        env = self.environ or {}
        if env.get(ROLE_ENV) in ROLES:
            return str(env[ROLE_ENV])
        return role_for(self.cmdline)


def _info(p: Any) -> ProcInfo | None:
    try:
        with p.oneshot():
            try:
                environ = dict(p.environ())
            except Exception:
                environ = None
            try:
                exe = p.exe()
            except Exception:
                exe = ""
            return ProcInfo(p.pid, p.ppid(), p.name(), exe, list(p.cmdline()), environ, p.create_time(), p)
    except Exception:
        return None


def is_our_worker(info: ProcInfo, root: str | None = None, venv_dir: str | None = None) -> bool:
    """Marker + module + installation: a worker of THIS installation (never an unrelated python)."""
    root = root or install_root()
    env = info.environ
    if not env or env.get(INSTALL_ENV) != root or env.get(ROLE_ENV) not in ROLES:
        return False
    cmd = " ".join(info.cmdline)
    if env.get(ROLE_ENV) == "update":
        return "callrec_update_helper.py" in cmd
    if not any(m in cmd for m in WORKER_MODULES):
        return False
    if venv_dir and info.exe:
        try:
            if Path(info.exe).resolve().parent != Path(venv_dir).resolve():
                return False
        except OSError:
            return False
    return True


def _venv_dir() -> str:
    return str(Path(sys.executable).resolve().parent)


def own_children(lister: Callable[[], Iterable[ProcInfo]] | None = None) -> list[ProcInfo]:
    """Direct children of this process that carry our marker."""
    if lister is None:
        import psutil

        def lister() -> list[ProcInfo]:
            out = []
            for p in psutil.Process().children(recursive=False):
                try:
                    if not p.name().lower().startswith("python"):
                        continue  # WebView2, conhost ...: never ours to judge (and their environment is not read)
                except Exception:
                    continue
                i = _info(p)
                if i is not None:
                    out.append(i)
            return out
    me = os.getpid()
    return [i for i in lister() if i.ppid == me and is_our_worker(i, venv_dir=None)]


def _terminate(info: ProcInfo) -> None:
    p = info.handle
    if p is None:
        import psutil

        p = psutil.Process(info.pid)
    try:
        p.terminate()
        p.wait(timeout=5)
    except Exception:
        try:
            p.kill()
        except Exception:
            log.debug("Prozess %s nicht beendbar", info.pid, exc_info=True)


def reap_idle(queue_idle: bool, *, registry: ChildRegistry = ACTIVE, now: float | None = None,
              lister: Callable[[], Iterable[ProcInfo]] | None = None,
              kill: Callable[[ProcInfo], None] = _terminate) -> list[str]:
    """Terminate leftover workers of this process. Returns what was ended (German, for the log/UI).

    Left over = a marked child that no thread waits for (not in ``registry``), or a transcription /
    speaker worker while the processing queue is empty. A benchmark or a model download that a
    thread waits for is legitimate; the update helper only when older than 6 h."""
    now = time.time() if now is None else now
    waited = registry.pids()
    out = []
    for info in own_children(lister):
        age = now - info.create_time
        if age < GRACE_S:
            continue
        role = info.role
        if role == "update":
            if age < UPDATE_MAX_AGE_S:
                continue
        elif info.pid in waited and not (queue_idle and role in ("transcription", "speakers")):
            continue
        # the command line (paths of recording folders = meeting titles) only goes to the log, not into
        # the returned/kept texts (they end up in audio-status.json and the diagnostics)
        text = f"{ROLE_TEXT.get(role, role)} (PID {info.pid}, seit {int(age)} s)"
        log.warning("Übrig gebliebener Arbeitsprozess wird beendet: %s: %s", text, " ".join(info.cmdline)[:200])
        kill(info)
        out.append(text)
    registry.reaped.extend(out)
    return out


def reap_orphans(*, lister: Callable[[], Iterable[ProcInfo]] | None = None,
                 alive: Callable[[int, float], bool] | None = None,
                 kill: Callable[[ProcInfo], None] = _terminate, root: str | None = None,
                 venv_dir: str | None = None) -> list[str]:
    """App start: end workers of THIS installation whose parent is gone (earlier instance crashed).

    ``alive(ppid, child_create_time)``: the parent still exists and is older than the child (a PID
    reused by a newer process does not count). A worker whose parent lives - e.g. a ``callrec
    process`` running in a console - is never touched."""
    if lister is None:
        import psutil

        def lister() -> list[ProcInfo]:
            out = []
            for p in psutil.process_iter():
                try:
                    name = p.name().lower()
                except Exception:
                    continue
                if not name.startswith("python"):
                    continue
                i = _info(p)
                if i is not None:
                    out.append(i)
            return out
    if alive is None:
        def alive(ppid: int, created: float) -> bool:
            import psutil

            try:
                return bool(psutil.Process(ppid).create_time() <= created)
            except Exception:
                return False
    me = os.getpid()
    out = []
    for info in lister():
        if info.pid == me or not is_our_worker(info, root, venv_dir if venv_dir is not None else _venv_dir()):
            continue
        if info.role == "update" or alive(info.ppid, info.create_time):
            continue
        text = f"{ROLE_TEXT.get(info.role, info.role)} (PID {info.pid}, Elternprozess {info.ppid} beendet)"
        log.warning("Verwaister Arbeitsprozess einer früheren Sitzung wird beendet: %s: %s", text,
                    " ".join(info.cmdline)[:200])
        kill(info)
        out.append(text)
    ACTIVE.reaped.extend(out)
    return out


def describe_children(lister: Callable[[], Iterable[ProcInfo]] | None = None) -> list[dict[str, Any]]:
    """For the diagnostics: our marked children with role and age."""
    now = time.time()
    waited = ACTIVE.pids()
    try:
        kids = own_children(lister)
    except Exception:
        log.debug("Kindprozesse nicht lesbar", exc_info=True)
        kids = []
    return [{"pid": i.pid, "role": i.role, "role_text": ROLE_TEXT.get(i.role, i.role),
             "age_s": int(now - i.create_time), "waited_for": i.pid in waited} for i in kids]


# ---------------------------------------------------------------------------
# worker side
# ---------------------------------------------------------------------------
class WorkerGuard:
    """Ends this worker (``os._exit``) when it is no longer wanted:

    * the parent process (``CALLREC_PARENT_PID``) is gone;
    * heartbeats were expected (stdin control channel, ``CALLREC_HEARTBEAT_S``) and none arrived for
      10 intervals - the parent forgot the worker;
    * a write to the parent (stdout) blocks for ``write_timeout_s`` - nobody reads it anymore."""

    def __init__(self, env: dict[str, str] | None = None, check_s: float = 10.0, write_timeout_s: float = 600.0,
                 exit_fn: Callable[[int], None] = os._exit, parent_alive: Callable[[int], bool] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        env = dict(os.environ if env is None else env)
        try:
            self.parent = int(env.get(PARENT_ENV) or 0)
        except ValueError:
            self.parent = 0
        try:
            self.heartbeat_s = float(env.get(HEARTBEAT_ENV) or 0)
        except ValueError:
            self.heartbeat_s = 0.0
        self.check_s = check_s
        self.write_timeout_s = write_timeout_s
        self.exit_fn = exit_fn
        self.parent_alive = parent_alive or _pid_alive
        self.clock = clock
        self.expect_heartbeat = False
        self.last_beat = clock()
        self._last_check = self.last_beat
        self._writing_since: float | None = None
        self._thread: threading.Thread | None = None

    def beat(self) -> None:
        self.last_beat = self.clock()

    def heartbeats_expected(self) -> None:
        """The worker reads stdin now (only then do PINGs arrive)."""
        self.expect_heartbeat = self.heartbeat_s > 0
        self.beat()

    def writing(self, on: bool) -> None:
        self._writing_since = self.clock() if on else None

    def reason(self) -> str:
        """Why the worker should end now ("" = keep running)."""
        if self.parent and not self.parent_alive(self.parent):
            return "App beendet (Elternprozess fehlt)"
        if self.expect_heartbeat and self.clock() - self.last_beat > 10 * self.heartbeat_s:
            return "App meldet sich nicht mehr (kein Lebenszeichen)"
        if self._writing_since is not None and self.clock() - self._writing_since > self.write_timeout_s:
            return "App liest die Ausgabe nicht mehr"
        return ""

    def check(self) -> str:
        """One periodic check (the guard thread). A gap much longer than ``check_s`` since the last
        check means this process or the whole PC was suspended (sleep/hibernate: ``time.monotonic``
        is ``GetTickCount64`` on Python 3.12 and counts the time asleep). The parent could not ping or
        read meanwhile either - the heartbeat and the blocked-write timers start over instead of
        ending a healthy worker right after the PC wakes up (the parent's next PING follows at once)."""
        now = self.clock()
        gap, self._last_check = now - self._last_check, now
        if gap > max(3 * self.check_s, 30.0):
            self.last_beat = now
            if self._writing_since is not None:
                self._writing_since = now
            if self.parent and not self.parent_alive(self.parent):
                return "App beendet (Elternprozess fehlt)"
            return ""
        return self.reason()

    def start(self) -> WorkerGuard:
        def run() -> None:
            while True:
                time.sleep(self.check_s)
                why = self.check()
                if why:
                    print(f"{why} - Arbeitsprozess wird beendet", file=sys.stderr, flush=True)
                    self.exit_fn(4)
                    return

        if self.parent or self.heartbeat_s:
            self._thread = threading.Thread(target=run, name="worker-guard", daemon=True)
            self._thread.start()
        return self


def _pid_alive(pid: int) -> bool:
    try:
        import psutil

        return bool(psutil.pid_exists(pid))
    except Exception:
        return True


GUARD: WorkerGuard | None = None


def worker_guard() -> WorkerGuard:
    """The guard of this worker process (started once)."""
    global GUARD
    if GUARD is None:
        GUARD = WorkerGuard().start()
    return GUARD

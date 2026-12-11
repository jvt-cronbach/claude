"""Regression tests of the independent 0.5.0 review (one or more per fixed defect)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from callrec import throttle as th
from callrec.asr import nano

ROOT = Path(__file__).resolve().parents[1]
RELEASE_044 = "912a46e"


# -- 1. the Whisper path is the 0.4.4 path (differential test against the 0.4.4 tree from git) ---------------------
@pytest.fixture(scope="module")
def tree_044(tmp_path_factory) -> Path:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git fehlt")
    top = subprocess.run([git, "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True)
    if top.returncode != 0:
        pytest.skip("kein Git-Arbeitsverzeichnis")
    out = tmp_path_factory.mktemp("v044")
    arch = subprocess.run([git, "archive", RELEASE_044, "call-recorder/src"], cwd=top.stdout.strip(),
                          capture_output=True)
    if arch.returncode != 0:
        pytest.skip(f"Commit {RELEASE_044} (0.4.4) nicht im Repository")
    (out / "a.tar").write_bytes(arch.stdout)
    shutil.unpack_archive(str(out / "a.tar"), str(out), "tar", filter="data")
    return out / "call-recorder" / "src"


def _drive(src: Path, seed: int, out: Path, *extra: str) -> dict[str, Any]:
    subprocess.run([sys.executable, str(ROOT / "tests" / "whisper044_driver.py"), str(src), str(seed), str(out),
                    *extra], check=True, cwd=str(out.parent))
    return json.loads(out.read_text(encoding="utf-8"))


def _norm(r: dict[str, Any]) -> dict[str, Any]:
    r = json.loads(json.dumps(r))
    if r.get("result"):
        assert r["result"].pop("engine", {"engine": "whisper"}).get("engine") == "whisper"
    for f in (r.get("files") or {}).values():
        assert f.pop("engine", "whisper") == "whisper"
    r.pop("lines_ordered_progress", None)  # holds the load time
    if r.get("lanes", 1) > 1:  # progress lines of parallel lanes interleave with thread timing
        r["lines"] = [x for x in r["lines"] if not x.startswith("PROGRESS")]
    return r


@pytest.mark.parametrize("seed", [3, 7, 11, 21, 35, 58])
def test_whisper_session_is_identical_to_044_and_resumes_its_checkpoints(tree_044: Path, tmp_path: Path, seed: int):
    """Words, times, segment data, faster-whisper arguments, model arguments, protocol lines, checkpoint files:
    identical to 0.4.4 (only the additive ``engine`` record is new). A 0.4.4 checkpoint (a job paused at update
    time) resumes in 0.5 without repeating finished pieces, to the same result."""
    new_src = ROOT / "src"
    old = _norm(_drive(tree_044, seed, tmp_path / "old.json"))
    new = _norm(_drive(new_src, seed, tmp_path / "new.json"))
    assert new == old
    k = max(1, len(old["calls"]) // 2)
    ck = tmp_path / "ckpt"
    first = _drive(tree_044, seed, tmp_path / "a.json", f"stop:{k}", str(ck))
    assert first["killed"]
    second = _norm(_drive(new_src, seed, tmp_path / "b.json", "", str(ck)))
    assert second["files"] == old["files"]
    assert len(second["calls"]) < len(old["calls"]) or len(old["calls"]) == 1  # finished pieces not redone
    assert {k2: v for k2, v in second["result"].items() if k2 != "resumed_pieces"} == old["result"]


# -- 2./3. the installer: hashes, interrupted set-up, never uninstalling what the app needs ------------------------
def test_requirements_nano_pins_every_package_with_hashes():
    text = nano.requirements_file().read_text(encoding="utf-8")
    pins = nano.pinned_packages()
    assert len(pins) >= 20 and dict(pins)["torch"] == "2.15.0"
    blocks = [b for b in text.replace("\\\n", " ").splitlines() if b.strip() and not b.lstrip().startswith("#")]
    assert len(blocks) == len(pins)
    for b in blocks:
        assert "--hash=sha256:" in b, b
    assert nano.pip_install_args()[0] == "--require-hashes"


def test_update_helper_installs_the_nano_pins_in_hash_checking_mode(tmp_path: Path):
    from callrec import update_helper as uh

    ran: list[list[str]] = []
    h = uh.Helper({"log": str(tmp_path / "u.log"), "venv_python": "py", "app_root": str(nano.app_root()),
                   "with_nano": True})
    h.run = lambda args, cwd=None, timeout=1800, git=False: ran.append(args) or ""  # type: ignore[method-assign]
    h.install_requirements()
    nano_cmd = next(a for a in ran if "requirements-nano.txt" in a)
    assert "--require-hashes" in nano_cmd


class Pip:
    def __init__(self, installed: dict[str, str], new: dict[str, str]) -> None:
        self.installed = dict(installed)
        self.new = new
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], on_line=lambda s: None, timeout: float = 0) -> tuple[int, str]:
        self.calls.append(list(args))
        if args[0] == "list":
            on_line(json.dumps([{"name": k, "version": v} for k, v in self.installed.items()]))
            return 0, ""
        if args[0] == "install" and "--dry-run" in args:
            rep = Path(args[args.index("--report") + 1])
            items = [{"metadata": {"name": k, "version": v}} for k, v in self.new.items() if k not in self.installed]
            rep.write_text(json.dumps({"install": items}), encoding="utf-8")
            return 0, ""
        if args[0] == "install":
            self.installed.update(self.new)
            return 0, ""
        if args[0] == "uninstall":
            for n in args[2:]:
                self.installed.pop(n, None)
            return 0, ""
        raise AssertionError(args)


class Killed(BaseException):
    pass


class FakeProc:
    def __init__(self, args: list[str], killed: list[str], tag: str) -> None:
        self.args, self._killed, self._tag = args, killed, tag

    def kill(self) -> None:
        self._killed.append(self._tag)


BASE = {"numpy": "2.5.5", "faster-whisper": "1.2.1", "pip": "25.0", "colorama": "0.4.6"}
NEW = {"torch": "2.15.0", "transformers": "5.27.1", "torchaudio": "2.11.1", "colorama": "0.4.6"}


def test_a_set_up_ended_hard_is_found_and_removed_exactly(tmp_path: Path, monkeypatch):
    """The app is killed during the model download: the next start shows it, a new set-up keeps the original
    baseline (so its state lists torch & co.), and „Versuch entfernen“ removes exactly what was added."""
    pip = Pip(BASE, NEW)

    def die(self):  # the process ends here: no rollback runs
        raise Killed()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(nano.Installer, "_download", die)
        mp.setattr(nano.Installer, "_rollback", lambda self, *a: None)
        with pytest.raises(Killed):
            nano.Installer(pip=pip, worker=lambda a, f: 0).run()
    assert "torch" in pip.installed and not nano.state_file().exists()
    st = nano.status()
    assert st.state == "broken" and "unterbrochen" in st.text
    # „Versuch entfernen“ now: exactly the added packages; colorama (there before, pinned too) stays
    done = nano.remove(pip=pip)
    assert pip.installed == BASE and not nano.pending_file().exists()
    assert any("3 Pakete" in d for d in done)


def test_a_new_set_up_after_a_hard_end_records_the_packages_of_the_first_attempt(tmp_path: Path, monkeypatch):
    pip = Pip(BASE, NEW)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(nano.Installer, "_download", lambda self: (_ for _ in ()).throw(Killed()))
        mp.setattr(nano.Installer, "_rollback", lambda self, *a: None)
        with pytest.raises(Killed):
            nano.Installer(pip=pip, worker=lambda a, f: 0).run()
    model = tmp_path / "snap"
    model.mkdir()
    (model / "model.safetensors").write_bytes(b"w")
    monkeypatch.setattr(nano.Installer, "_download", lambda self: (str(model), {"model.safetensors": "x"}))
    monkeypatch.setattr(nano.Installer, "_selftest", lambda self, d: {"ok": True, "checks": []})
    state = nano.Installer(pip=pip, worker=lambda a, f: 0).run()
    assert sorted(p.split("==")[0] for p in state["packages"]) == ["torch", "torchaudio", "transformers"]
    assert not nano.pending_file().exists()


def test_failed_set_up_still_rolls_back_and_clears_the_marker(tmp_path: Path, monkeypatch):
    pip = Pip(BASE, NEW)
    monkeypatch.setattr(nano.Installer, "_download", lambda self: (_ for _ in ()).throw(nano.NanoError("Netz weg")))
    with pytest.raises(nano.NanoError):
        nano.Installer(pip=pip, worker=lambda a, f: 0).run()
    assert pip.installed == BASE and not nano.pending_file().exists() and nano.status().state == "absent"


def test_removal_without_any_record_never_uninstalls_a_dependency_of_the_app(monkeypatch):
    """No state, no marker: the pins of requirements-nano.txt that are installed - minus everything the app's own
    packages depend on (colorama comes with click/tqdm on Windows and is pinned by the experiment as well)."""
    pip = Pip({**BASE, "torch": "2.15.0"}, {})
    real = nano.installed_dependencies
    monkeypatch.setattr(nano, "installed_dependencies", lambda roots: real(roots) | {"colorama"})
    nano.remove(pip=pip)
    assert "torch" not in pip.installed and pip.installed["colorama"] == "0.4.6"


def test_installed_dependencies_follow_the_real_metadata():
    deps = nano.installed_dependencies({"requests"})
    assert {"urllib3", "idna", "certifi"} <= deps
    assert "requests" not in nano.installed_dependencies({"urllib3"})


def test_self_test_worker_is_ended_after_its_time_limit():
    killed: list[bool] = []
    t = [0.0]
    proc = SimpleNamespace(poll=lambda: None if not killed else -9, kill=lambda: killed.append(True))
    flag: list[str] = []
    assert nano.kill_after(proc, 60.0, flag, clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert killed and "Zeitlimit" in flag[0]
    done = SimpleNamespace(poll=lambda: 0, kill=lambda: killed.append(True))
    assert not nano.kill_after(done, 60.0, [], clock=lambda: 0.0, sleep=lambda s: None)


# -- 3./5. no step of the experiment during a recording, a call or a processing (both settings UIs) -----------------
@pytest.mark.parametrize("action", ["install", "selftest", "compare", "remove"])
def test_experiment_refuses_every_step_during_a_recording_call_or_processing(action: str, monkeypatch):
    from callrec.asr import transcriber
    from callrec.speakers import threads
    from callrec.ui.nanoexp import NanoExperiment

    exp = NanoExperiment(lambda: None, lambda d: None)  # the classic dialog passes no busy check of its own
    started: list[str] = []
    monkeypatch.setattr(exp, "_work", lambda a: started.append(a))
    try:
        threads.set_recording_active(True)
        assert "Aufnahme" in exp.start(action)["error"]
        threads.set_recording_active(False)
        threads.set_call_active(True)
        assert "Teams" in exp.start(action)["error"]
    finally:
        threads.set_recording_active(False)
        threads.set_call_active(False)
    fake = object()
    with transcriber._ACTIVE_LOCK:
        transcriber._ACTIVE.add(fake)
    try:
        assert "Transkription" in exp.start(action)["error"]
    finally:
        with transcriber._ACTIVE_LOCK:
            transcriber._ACTIVE.discard(fake)
    assert not started
    assert exp.start(action) == {"ok": True}


def test_engine_comparison_worker_is_ended_when_a_call_starts():
    from callrec.asr import benchmark as bm
    from callrec.asr import transcriber

    killed: list[str] = []
    cmp_proc = FakeProc(["py", "-m", "callrec.asr.worker", "--benchmark-engines", "j"], killed, "cmp")
    other = FakeProc(["py", "-m", "callrec.asr.worker", "--session", "j"], killed, "x")
    with transcriber._ACTIVE_LOCK:
        transcriber._ACTIVE.update({cmp_proc, other})
    try:
        reason = ["", "", "Teams-Anruf läuft"]
        w = bm.CallWatch(poll_s=0.01, reason=lambda: reason.pop(0) if len(reason) > 1 else reason[0])
        w._thread.join(timeout=5)
        assert killed == ["cmp"] and w.why == "Teams-Anruf läuft"
    finally:
        with transcriber._ACTIVE_LOCK:
            transcriber._ACTIVE.difference_update({cmp_proc, other})


def test_stale_comparison_words_are_deleted():
    from callrec.asr import benchmark as bm

    p = bm.engines_file().with_name("engine_words_nano.json")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"results": [{"words": ["geheim"]}]}', encoding="utf-8")
    bm.cleanup_engine_words()
    assert not p.exists()


# -- 4. runtime safety of the Nano worker ---------------------------------------------------------------------------
class _Proc:
    def __init__(self) -> None:
        self.killed = False

    def poll(self) -> int | None:
        return -9 if self.killed else None

    def kill(self) -> None:
        self.killed = True


def test_hung_nano_worker_is_killed_and_reported_as_engine_failure():
    from callrec.asr.transcriber import WorkerOutput, nano_stall_watch

    t = [0.0]
    out = WorkerOutput(lambda *a: None)
    out.last_line_at = 0.0
    proc = _Proc()
    ctl = SimpleNamespace(sent="LANES 1")
    assert nano_stall_watch(proc, ctl, out, stall_s=600, poll_s=5, clock=lambda: t[0],
                            sleep=lambda s: t.__setitem__(0, t[0] + s))
    assert proc.killed and "keine Rückmeldung" in out.engine_failed and t[0] == pytest.approx(600, abs=6)


def test_paused_or_talking_nano_worker_is_never_killed():
    from callrec.asr.transcriber import WorkerOutput, nano_stall_watch

    t = [0.0]
    out = WorkerOutput(lambda *a: None)
    proc = _Proc()
    ctl = SimpleNamespace(sent="LANES 0")  # paused for a call: silence is expected

    def sleep(s: float) -> None:
        t[0] += s
        if t[0] >= 3000:
            ctl.sent = "LANES 1"
        if 3000 <= t[0] < 3500 and int(t[0]) % 100 == 0:
            out.feed("PROGRESS 0.5")  # alive: prints progress
        if t[0] > 5500:
            proc.killed = True  # the worker ends by itself

    assert not nano_stall_watch(proc, ctl, out, stall_s=2600, poll_s=5, clock=lambda: t[0], sleep=sleep)


def test_nano_engine_reports_progress_after_every_batch():
    from callrec.asr.session import Piece
    from tests import test_engines_050 as te
    from tests import test_session_truth as tt

    rng = __import__("random").Random(5)
    samples, _words, chunks = tt.make_track(rng, 400, 1, {}, max_chunk_s=25.0)
    eng = te.nano_factory()({}, 2)
    seen: list[float] = []
    eng.transcribe_piece(0, samples, Piece("mic", chunks), "de", seen.append, lambda: None)
    rows = sum(c["n"] for c in eng.processor.calls)
    assert len(seen) == len(eng.processor.calls) and rows >= 4
    assert seen == sorted(seen) and seen[-1] == pytest.approx(1.0)


def test_nano_model_is_loaded_without_remote_code_and_only_from_safetensors(tmp_path: Path, monkeypatch):
    import importlib

    from callrec.asr import nano_engine as ne

    seen: dict[str, dict[str, Any]] = {}

    class Auto:
        def __init__(self, name: str) -> None:
            self.name = name

        def from_pretrained(self, path: str, **kw: Any) -> Any:
            seen[self.name] = kw
            return SimpleNamespace(eval=lambda: None)

    torch = SimpleNamespace(float32="f32", set_num_threads=lambda n: None, set_num_interop_threads=lambda n: None)
    transformers = SimpleNamespace(AutoModelForSpeechSeq2Seq=Auto("model"), AutoProcessor=Auto("processor"))
    real = importlib.import_module
    monkeypatch.setattr(importlib, "import_module",
                        lambda n, *a: {"torch": torch, "transformers": transformers}.get(n) or real(n, *a))
    (tmp_path / "model.safetensors").write_bytes(b"x")
    ne.load(str(tmp_path), 4)
    assert seen["processor"]["trust_remote_code"] is False and seen["processor"]["local_files_only"] is True
    assert seen["model"]["trust_remote_code"] is False and seen["model"]["use_safetensors"] is True


def test_the_glossary_note_is_where_the_engine_is_chosen_per_recording():
    from callrec.asr.engines import ENGINE_HELP, NANO

    assert "Glossar" in ENGINE_HELP[NANO]


# -- 4./6. throttle: "reduce" on a one-lane engine, the gentle-started worker ---------------------------------------
def _t(action: str, backlog: str = "") -> th.Throttle:
    return th.Throttle(action, "Teams-Anruf läuft", "auto", th.PAUSE, "", backlog=backlog)


def _lanes_over(ctl: th.WorkerThrottle, t: th.Throttle, now: list[float], seconds: int = 600) -> float:
    on = 0
    for s in range(seconds):
        now[0] = float(s)
        on += ctl.wanted(t) != "LANES 0"
    return on / seconds


def test_reduce_halves_a_nano_worker_and_a_one_lane_whisper_kept_working_by_the_retention_rule():
    now = [0.0]
    nano_ctl = th.WorkerThrottle(lambda: "auto", lanes=1, lane_threads=8, whole_engine=True, clock=lambda: now[0])
    assert _lanes_over(nano_ctl, _t(th.REDUCE), now) == pytest.approx(0.5, abs=0.02)
    one_lane = th.WorkerThrottle(lambda: "auto", lanes=1, lane_threads=8, clock=lambda: now[0])
    assert _lanes_over(one_lane, _t(th.REDUCE, th.RETENTION_REASON), now) == pytest.approx(0.5, abs=0.02)
    # unchanged from 0.4.4: "reduce" chosen by the user on a 1-lane Whisper, and several lanes (one keeps working)
    assert _lanes_over(one_lane, _t(th.REDUCE), now) == 1.0
    two = th.WorkerThrottle(lambda: "auto", lanes=2, lane_threads=4, clock=lambda: now[0])
    assert {two.wanted(_t(th.REDUCE, th.RETENTION_REASON)) for _ in range(3)} == {"LANES 1"}
    assert _lanes_over(two, _t(th.FULL), now) == 1.0


def test_worker_started_in_the_gentle_mode_is_restarted_with_all_threads_after_the_call():
    now = [0.0]
    cur = [_t(th.GENTLE)]
    ctl = th.WorkerThrottle(lambda: "auto", lanes=1, lane_threads=2, clock=lambda: now[0], set_eff=lambda p, o: True,
                            current_fn=lambda m: cur[0], restart_when_full_s=180.0)
    ended: list[bool] = []
    for s in range(0, 3600, 2):  # an hour of call: never restarted
        now[0] = float(s)
        assert ctl.step(1, lambda line: True, lambda: ended.append(True))
    cur[0] = th.Throttle(th.FULL, "", "auto", th.PAUSE, "")
    steps = 0
    while ctl.step(1, lambda line: True, lambda: ended.append(True)):
        now[0] += 2.0
        steps += 1
        cur[0] = cur[0] if steps != 30 else _t(th.GENTLE)  # a short call in between starts the wait again
        if steps == 31:
            cur[0] = th.Throttle(th.FULL, "", "auto", th.PAUSE, "")
    assert ctl.restarted and ended and not ctl.unloaded
    assert now[0] >= 3600 + 60 + 180
    plain = th.WorkerThrottle(lambda: "auto", lanes=2, lane_threads=4, clock=lambda: now[0], set_eff=lambda p, o: True,
                              current_fn=lambda m: th.Throttle(th.FULL, "", "auto", th.PAUSE, ""))
    for _ in range(1000):
        now[0] += 2.0
        assert plain.step(1, lambda line: True, lambda: None)


def test_transcriber_restarts_only_a_worker_with_the_gentle_plan():
    import inspect

    from callrec.asr import transcriber

    src = inspect.getsource(transcriber.WhisperSubprocessTranscriber.transcribe_session)
    assert 'plan.source == "Sparmodus"' in src and "restart_when_full_s=restart_s" in src
    assert transcriber.GENTLE_RESTART_S >= 120


def test_weeksim_gentle_restart_never_makes_the_week_worse():
    from tests import weeksim as ws

    kw = {"lid_after_last_call": True, "backlog_limit_h": 12.0}
    with_fix = [ws.week(seed, **kw) for seed in range(4)]
    without = [ws.week(seed, gentle_restart=False, **kw) for seed in range(4)]
    assert sum(r["restarts"] for r in with_fix) > 0
    assert max(r["worst_delay_h"] for r in with_fix) <= max(r["worst_delay_h"] for r in without) + 0.01
    assert all(not r["never"] and not r["retention_risk"] for r in with_fix)

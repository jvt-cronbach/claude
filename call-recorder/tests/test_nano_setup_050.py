"""0.5: setting up / removing the Transcribe 2 Nano experiment, the fallback to Whisper, the comparison."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from callrec.asr import nano


# -- requirement pins, plan --------------------------------------------------------------------------------------
def test_requirements_nano_pins_every_package_exactly_and_only_adds():
    pins = nano.pinned_packages()
    names = [n for n, _v in pins]
    assert {"transformers", "torch", "torchaudio"} <= set(names)
    assert dict(pins)["transformers"] == "5.27.1" and dict(pins)["torch"] == "2.15.0"
    assert len(names) == len(set(names))
    # nothing of the normal installation is pinned again here (the experiment only adds packages)
    base = set()
    for f in ("requirements.txt", "constraints-win.txt"):
        base |= {nano.norm(n) for n, _v in nano.pinned_packages(nano.app_root() / f)}
    assert not (set(names) & base), set(names) & base
    # every big package has a measured size for the plan
    assert {"torch", "transformers", "sympy"} <= set(nano.PACKAGE_SIZES_MB)


def test_plan_text_names_sizes_hosts_and_licence():
    p = nano.install_plan()
    assert 140 < p["download_mb"] < 170 and p["model_mb"] > 900
    text = nano.plan_text(p)
    for part in ("torch 2.15.0", "transformers 5.27.1", "huggingface.co", "pypi.org", "Apache-2.0", "Selbsttest",
                 "Glossar", "kein vorhandenes Paket"):
        assert part in text, part


def test_updater_knows_the_optional_requirements_file(monkeypatch, tmp_path: Path):
    from callrec import updater

    assert "call-recorder/requirements-nano.txt" in updater.REQUIREMENT_FILES
    check = SimpleNamespace(repo_root=str(tmp_path), installed_commit="a" * 40, installed_version="0.4.4",
                            requirements_changed=True)
    assert updater.helper_plan(check, "b" * 40, "0.5.0")["with_nano"] is False
    nano.save_state({"model_dir": str(tmp_path)})
    assert updater.helper_plan(check, "b" * 40, "0.5.0")["with_nano"] is True


def test_update_helper_reinstalls_the_nano_pins_only_when_installed(tmp_path: Path):
    from callrec import update_helper as uh

    for with_nano, expect in ((False, 0), (True, 1)):
        ran: list[list[str]] = []
        h = uh.Helper({"log": str(tmp_path / "u.log"), "venv_python": "py", "app_root": str(nano.app_root()),
                       "with_nano": with_nano})
        h.run = lambda args, cwd=None, timeout=1800, git=False, ran=ran: ran.append(args) or ""  # type: ignore[method-assign]
        h.install_requirements()
        assert sum(1 for a in ran if "requirements-nano.txt" in a) == expect


# -- status --------------------------------------------------------------------------------------------------------
def _ready_state(tmp_path: Path, **extra: Any) -> dict:
    (tmp_path / "m").mkdir(exist_ok=True)
    (tmp_path / "m" / "model.safetensors").write_bytes(b"x")
    return {"model_dir": str(tmp_path / "m"), "requirements_sha256": nano.file_sha256(nano.requirements_file()),
            "selftest": {"ok": True, "rtf": 0.08}, **extra}


def test_status_is_ready_only_after_a_passed_selftest_with_the_current_pins(tmp_path: Path):
    assert nano.status({}).state == "absent"
    st = _ready_state(tmp_path)
    assert nano.status(st, importable=lambda: True).ready
    assert "0,08" in nano.status(st, importable=lambda: True).text
    assert nano.status(st, importable=lambda: False).state == "broken"
    assert nano.status({**st, "selftest": {"ok": False}}, importable=lambda: True).state == "selftest_needed"
    assert nano.status({**st, "requirements_sha256": "old"}, importable=lambda: True).state == "selftest_needed"
    (tmp_path / "m" / "model.safetensors").unlink()
    assert nano.status(st, importable=lambda: True).state == "broken"
    assert nano.is_ready() is False


# -- set-up: fake pip and worker -----------------------------------------------------------------------------------
class FakePip:
    def __init__(self, installed: dict[str, str], new: dict[str, str], fail_install: bool = False,
                 change: dict[str, str] | None = None) -> None:
        self.installed = dict(installed)
        self.new = new
        self.fail_install = fail_install
        self.change = change or {}
        self.calls: list[list[str]] = []

    def __call__(self, args: list[str], on_line=lambda s: None, timeout: float = 0) -> tuple[int, str]:
        self.calls.append(list(args))
        if args[0] == "list":
            on_line(json.dumps([{"name": k, "version": v} for k, v in self.installed.items()]))
            return 0, ""
        if args[0] == "install" and "--dry-run" in args:
            rep = Path(args[args.index("--report") + 1])
            items = [{"metadata": {"name": k, "version": v}} for k, v in {**self.new, **self.change}.items()]
            rep.write_text(json.dumps({"install": items}), encoding="utf-8")
            return 0, ""
        if args[0] == "install":
            on_line("Downloading torch-2.15.0-cp312-cp312-win_amd64.whl (120.9 MB)")
            self.installed.update(self.new)
            if self.fail_install:
                return 1, "ERROR: broken wheel"
            return 0, ""
        if args[0] == "uninstall":
            for n in args[2:]:
                self.installed.pop(n, None)
            return 0, ""
        raise AssertionError(args)


def fake_worker(tmp_path: Path, selftest_ok: bool = True, download_ok: bool = True):
    calls: list[list[str]] = []

    def run(args: list[str], feed) -> int:
        calls.append(args)
        if "--nano-download" in args:
            root = Path(args[args.index("--download-root") + 1])
            snap = root / "snap"
            snap.mkdir(parents=True, exist_ok=True)
            (snap / "model.safetensors").write_bytes(b"weights")
            feed("DOWNLOAD 10 100 10")
            if not download_ok:
                feed("FAILED Modelldateien nicht wie erwartet: model.safetensors: Prüfsumme weicht ab")
                return 3
            Path(args[args.index("--out") + 1]).write_text(json.dumps({"model_dir": str(snap),
                                                                       "files": {"model.safetensors": "ab"}}))
            return 0
        if "--nano-references" in args:
            Path(args[args.index("--out") + 1]).write_text(json.dumps({"de_de-1756": ["Guten", "Tag"]}))
            return 0
        if "--nano-selftest" in args:
            feed("SELFTEST de_de-1756")
            job = json.loads(Path(args[args.index("--nano-selftest") + 1]).read_text(encoding="utf-8"))
            assert len(job["clips"]) == 4 and job["whisper"]["model"]
            assert job["references"] == {"de_de-1756": ["Guten", "Tag"]}
            Path(args[args.index("--out") + 1]).write_text(json.dumps(
                {"ok": selftest_ok, "rtf": 0.07, "checks": [{"name": "Modell laden", "ok": True},
                                                             {"name": "de: Wörter erkannt", "ok": selftest_ok,
                                                              "detail": "0 Wörter"}]}))
            return 0 if selftest_ok else 6
        raise AssertionError(args)

    run.calls = calls  # type: ignore[attr-defined]
    return run


BASE = {"numpy": "2.5.5", "faster-whisper": "1.2.1", "pip": "25.0"}
NEW = {"torch": "2.15.0", "transformers": "5.27.1", "torchaudio": "2.11.1", "sympy": "1.14.0"}


def test_install_success_writes_the_state_and_records_what_was_added(tmp_path: Path):
    pip = FakePip(BASE, NEW)
    progress: list[str] = []
    st = nano.Installer(progress=lambda f, m: progress.append(m), pip=pip, worker=fake_worker(tmp_path)).run()
    assert sorted(p.split("==")[0] for p in st["packages"]) == sorted(NEW)
    assert st["revision"] == nano.REVISION and st["selftest"]["ok"]
    assert nano.load_state()["model_dir"].endswith("snap")
    assert any("torch wird geladen" in m for m in progress)
    assert ["install", "-r", str(nano.requirements_file()), "-c", str(nano.constraints_file())] in pip.calls
    assert json.loads(nano.attempt_file().read_text(encoding="utf-8"))["ok"] is True
    with pytest.raises(nano.NanoError, match="schon eingerichtet"):
        nano.Installer(pip=pip, worker=fake_worker(tmp_path)).run()


def test_install_is_refused_when_it_would_change_an_installed_package(tmp_path: Path):
    pip = FakePip(BASE, NEW, change={"numpy": "2.6.0"})
    with pytest.raises(nano.NanoError, match="numpy 2.5.5 → 2.6.0"):
        nano.Installer(pip=pip, worker=fake_worker(tmp_path)).run()
    assert not any(c[0] == "install" and "--dry-run" not in c for c in pip.calls)  # nothing installed
    assert pip.installed == BASE and not nano.state_file().exists()


@pytest.mark.parametrize("where", ["pip", "download", "selftest"])
def test_any_failure_leaves_the_installation_as_before(tmp_path: Path, where: str):
    pip = FakePip(BASE, NEW, fail_install=where == "pip")
    worker = fake_worker(tmp_path, selftest_ok=where != "selftest", download_ok=where != "download")
    with pytest.raises(nano.NanoError):
        nano.Installer(pip=pip, worker=worker).run()
    assert pip.installed == BASE  # every added package uninstalled again
    assert not nano.state_file().exists() and not nano.model_root().exists()
    att = json.loads(nano.attempt_file().read_text(encoding="utf-8"))
    assert att["ok"] is False and att["error"]


def test_remove_uninstalls_only_what_the_experiment_added(tmp_path: Path):
    pip = FakePip({**BASE, **NEW, "jinja2": "3.1.6"}, {})
    nano.model_root().mkdir(parents=True)
    (nano.model_root() / "x").write_text("m")
    # jinja2 was added by the experiment, but say a later app version needs "numpy": never removed
    nano.save_state({"packages": ["torch==2.15.0", "transformers==5.27.1", "numpy==2.5.5"]})
    done = nano.remove(pip=pip)
    assert pip.installed.keys() == {*BASE, "torchaudio", "sympy", "jinja2"}
    assert not nano.model_root().exists() and not nano.state_file().exists()
    assert any("Whisper" in line for line in done)


def test_remove_after_an_interrupted_setup_uses_the_pins(tmp_path: Path):
    pip = FakePip({**BASE, "torch": "2.15.0"}, {})
    nano.remove(pip=pip)
    assert "torch" not in pip.installed and "numpy" in pip.installed


def test_engine_choice_error_and_reset(tmp_path: Path, monkeypatch):
    from callrec.config import load_config, save_config

    assert nano.engine_choice_error("whisper", "whisper") == ""
    assert "nicht auswählbar" in nano.engine_choice_error("whisper", "nano")
    assert nano.engine_choice_error("nano", "nano") == ""  # never blocks saving other settings
    monkeypatch.setattr(nano, "status", lambda: nano.Status("ready", "ok"))
    assert nano.engine_choice_error("whisper", "nano") == ""
    cfg = load_config(preset="")
    cfg.transcription.engine = "nano"
    save_config(cfg)
    assert nano.reset_engine_setting() and load_config(preset="").transcription.engine == "whisper"
    assert not nano.reset_engine_setting()


def test_dry_run_changes_and_pip_line_texts():
    added, changed = nano.dry_run_changes({"install": [{"metadata": {"name": "Torch", "version": "2.15.0"}},
                                                       {"metadata": {"name": "numpy", "version": "2.5.5"}}]},
                                          {"numpy": "2.5.5"})
    assert added == ["torch 2.15.0"] and changed == []
    assert nano.pip_line_text("Collecting transformers==5.27.1").endswith("wird geprüft")
    assert nano.pip_line_text("Downloading torch-2.15.0-cp312-cp312-win_amd64.whl (120 MB)") == \
        "Pakete: torch wird geladen"
    assert nano.pip_line_text("Installing collected packages: torch").startswith("Pakete werden installiert")
    assert nano.pip_line_text("Requirement already satisfied") == ""


# -- download verification (worker --nano-download) ---------------------------------------------------------------
def _known(monkeypatch, tmp_path: Path) -> Path:
    from callrec.asr.download import git_blob_sha1

    src = tmp_path / "src"
    (src / "tests" / "audio").mkdir(parents=True)
    (src / "model.safetensors").write_bytes(b"weights" * 100)
    (src / "config.json").write_text('{"model_type": "cohere_asr_v2"}', encoding="utf-8")
    (src / "chat_template.jinja").write_text("{{ x }}", encoding="utf-8")
    known = {"model.safetensors": ((src / "model.safetensors").stat().st_size,
                                   hashlib.sha256((src / "model.safetensors").read_bytes()).hexdigest()),
             "config.json": ((src / "config.json").stat().st_size, git_blob_sha1(src / "config.json"))}
    monkeypatch.setattr(nano, "KNOWN_FILES", known)
    return src


def test_verify_checks_pinned_hashes_and_hugging_face_metadata(tmp_path: Path, monkeypatch):
    from callrec.asr import worker
    from callrec.asr.download import ModelIncomplete, git_blob_sha1

    src = _known(monkeypatch, tmp_path)
    files = worker.verify_nano_files(src, {})
    assert set(files) == {"model.safetensors", "config.json", "chat_template.jinja"}  # all recorded (TOFU)
    meta = {"config.json": {"size": (src / "config.json").stat().st_size, "blob_id": git_blob_sha1(src / "config.json")},
            "model.safetensors": {"size": 700, "sha256": files["model.safetensors"]}}
    assert worker.verify_nano_files(src, meta) == files
    with pytest.raises(ModelIncomplete, match="chat_template.jinja: Prüfsumme weicht von Hugging Face ab"):
        worker.verify_nano_files(src, {**meta, "chat_template.jinja": {"size": 7, "blob_id": "0" * 40}})
    (src / "model.safetensors").write_bytes(b"weightz" * 100)  # same size, other content
    with pytest.raises(ModelIncomplete, match="model.safetensors: Prüfsumme weicht ab"):
        worker.verify_nano_files(src, {})
    (src / "config.json").unlink()
    with pytest.raises(ModelIncomplete, match="config.json fehlt"):
        worker.verify_nano_files(src, {})


def test_nano_download_uses_the_pinned_revision_and_reports(tmp_path: Path, monkeypatch, capsys):
    import shutil

    from callrec.asr import worker

    src = _known(monkeypatch, tmp_path)
    seen: dict[str, Any] = {}

    def snapshot_download(repo: str, **kw: Any) -> str:
        seen.update(repo=repo, **kw)
        dst = Path(kw["cache_dir"]) / "snap"
        shutil.copytree(src, dst)
        return str(dst)

    out = tmp_path / "res.json"
    rc = worker.nano_download(str(tmp_path / "models"), str(out), downloader=snapshot_download,
                              metadata=lambda r, v: {})
    assert rc == 0 and seen["repo"] == nano.REPO and seen["revision"] == nano.REVISION
    assert "tests/audio/de_de-*.wav" in seen["allow_patterns"] and "*.onnx" in seen["ignore_patterns"]
    res = json.loads(out.read_text(encoding="utf-8"))
    assert res["model_dir"].endswith("snap") and "model.safetensors" in res["files"]
    assert "DOWNLOADED" in capsys.readouterr().out
    # a tampered file: FAILED, exit 3, no result
    shutil.rmtree(tmp_path / "models")
    (src / "model.safetensors").write_bytes(b"x")
    out.unlink()
    assert worker.nano_download(str(tmp_path / "models"), str(out), downloader=snapshot_download,
                                metadata=lambda r, v: {}) == 3
    assert not out.exists() and "FAILED" in capsys.readouterr().out


def test_worker_roles_of_the_experiment_are_not_reaped_as_transcriptions():
    from callrec import children

    assert children.role_for(["py", "-m", "callrec.asr.worker", "--nano-selftest", "j"]) == "experiment"
    assert children.role_for(["py", "-m", "callrec.asr.worker", "--nano-download"]) == "experiment"
    assert children.role_for(["py", "-m", "callrec.asr.worker", "--benchmark-engines", "j"]) == "benchmark"


# -- parent: EngineFailedError and the fallback to Whisper ----------------------------------------------------------
FAKE_NANO_WORKER = r'''
import json, sys, os
args = sys.argv[1:]
job = json.load(open(args[args.index("--session") + 1], encoding="utf-8"))
if job.get("engine") == "nano":
    print("STAGE load", flush=True)
    print("ENGINEFAILED Spur mic: kein einziges Wort bei 120 s Sprache", flush=True)
    sys.exit(5)
'''


def test_transcribe_session_raises_engine_failed_and_never_retries_another_device(tmp_path: Path, monkeypatch):
    from callrec.asr.transcriber import EngineFailedError, WhisperSubprocessTranscriber
    from callrec.config import TranscriptionConfig

    script = tmp_path / "w.py"
    script.write_text(FAKE_NANO_WORKER, encoding="utf-8")
    monkeypatch.setattr(nano, "engine_spec", lambda: {"model_dir": "m", "batch_clips": 2})
    t = WhisperSubprocessTranscriber(TranscriptionConfig(device="cuda"), tmp_path / "models", [sys.executable, str(script)])
    tracks = {"mic": tmp_path / "mic.flac", "remote": tmp_path / "remote.flac"}
    with pytest.raises(EngineFailedError, match="kein einziges Wort") as ei:
        t.transcribe_session(tracks, {k: tmp_path / f"asr_{k}.json" for k in tracks}, language={"mode": "forced"},
                             work_dir=tmp_path / "w", busy=lambda: False, engine="nano")
    assert ei.value.engine == "nano"
    job = json.loads((tmp_path / "w" / "session_job.json").read_text(encoding="utf-8"))
    assert job["engine"] == "nano" and job["device"] == "cpu" and job["lanes"] == 1
    assert job["options"]["hotwords"] == "" and job["options"]["initial_prompt"] == ""
    assert job["engine_spec"] == {"model_dir": "m", "batch_clips": 2}
    assert job["language"]["mode"] == "forced"


FAKE_DETECT_AND_SESSION = r'''
import json, sys
args = sys.argv[1:]
out = args[args.index("--out") + 1]
if "--detect-language" in args:
    w = [{"start": 10.0 * i, "speech_s": 30.0, "top": "en", "top_prob": 0.97, "probs": {"en": 0.97, "de": 0.03}}
         for i in range(3)]
    json.dump({"multilingual_model": True, "tracks": {"mic": {"windows": w}, "remote": {"windows": w}}, "detect_s": 2.0},
              open(out, "w", encoding="utf-8"))
    sys.exit(0)
job = json.load(open(args[args.index("--session") + 1], encoding="utf-8"))
assert job["engine"] == "nano" and job["language"]["mode"] == "forced", job["language"]
for t, spec in job["tracks"].items():
    json.dump({"language": job["language"]["decision"]["tracks"][t]["language"], "duration": 6.0, "engine": "nano",
               "model": "nano", "device": "cpu", "compute_type": "float32",
               "segments": [{"start": 0, "end": 1, "text": "hello", "words": [{"start": 0, "end": 1, "text": " hello", "probability": 1.0}]}]},
              open(spec["out"], "w", encoding="utf-8"))
json.dump({"language_detection": job["language"]["decision"], "tracks": {}, "timing": {}, "decoding": job["decoding"],
           "pieces": 1, "engine": {"engine": "nano"}}, open(out, "w", encoding="utf-8"))
'''


def test_language_for_nano_is_detected_by_whisper_in_its_own_process(tmp_path: Path, monkeypatch):
    from callrec.asr.transcriber import WhisperSubprocessTranscriber
    from callrec.config import TranscriptionConfig

    script = tmp_path / "w.py"
    script.write_text(FAKE_DETECT_AND_SESSION, encoding="utf-8")
    monkeypatch.setattr(nano, "engine_spec", lambda: {"model_dir": "m", "batch_clips": 2})
    t = WhisperSubprocessTranscriber(TranscriptionConfig(device="cpu"), tmp_path / "models", [sys.executable, str(script)])
    tracks = {"mic": tmp_path / "mic.flac", "remote": tmp_path / "remote.flac"}
    res = t.transcribe_session(tracks, {k: tmp_path / f"asr_{k}.json" for k in tracks},
                               language={"mode": "auto", "candidates": ["de", "en"], "threshold": 0.75,
                                         "min_speech_s": 20.0}, work_dir=tmp_path / "w", busy=lambda: False,
                               engine="nano")
    assert res.decision["language"] == "en" and res.asr["mic"].language == "en" and res.asr["mic"].engine == "nano"


class NanoThenWhisper:
    """Session transcriber stand-in: Nano fails (or works), Whisper works."""

    selection_note = ""

    def __init__(self, nano_fails: bool = True) -> None:
        self.nano_fails = nano_fails
        self.engines: list[str] = []
        self.hotwords: list[str] = []

    def transcribe_session(self, tracks, outs, *, language, work_dir, initial_prompt="", hotwords="",
                           progress=lambda f, m="": None, profile=None, reserve_threads=0, during_call="auto",
                           unload_after_s=0.0, engine="whisper"):
        from callrec.asr.transcriber import EngineFailedError
        from tests.test_speed import FakeSession

        self.engines.append(engine)
        self.hotwords.append(hotwords)
        if engine == "nano" and self.nano_fails:
            raise EngineFailedError("Spur remote: nur 3 Wörter bei 300 s Sprache – unplausibel wenig")
        res = FakeSession().transcribe_session(tracks, outs, language=language, work_dir=work_dir, profile=profile)
        res.stats["engine"] = {"engine": engine, "model": "nano" if engine == "nano" else "large-v3-turbo"}
        return res


def _pipeline(tmp_path: Path, tr: Any):
    from tests.test_speed import _rec, _session_pipeline

    pipeline, _ = _session_pipeline(tmp_path)
    pipeline.c.transcriber_factory = lambda: tr
    pipeline.cfg.processing.parallel_diarization = "off"
    return pipeline, _rec(tmp_path)


def test_failed_nano_is_transcribed_with_whisper_and_says_so(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nano, "status", lambda: nano.Status("ready", "Eingerichtet."))
    tr = NanoThenWhisper()
    pipeline, rec = _pipeline(tmp_path, tr)
    result = pipeline.run(rec, engine="nano")
    assert tr.engines == ["nano", "whisper"]
    t = rec.load_meta()["processing"]["transcription"]
    assert t["engine"]["requested"] == "nano" and t["engine"]["used"] == "whisper"
    assert "unplausibel wenig" in t["engine"]["fallback_reason"]
    assert any("mit Whisper transkribiert" in m for m in result.messages)
    assert rec.load_meta()["processing"]["status"] == "done"
    md = (rec.folder / "transcript.md").read_text(encoding="utf-8")
    assert "Whisper hat übernommen" in md


def test_working_nano_records_the_engine_and_the_glossary_note(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(nano, "status", lambda: nano.Status("ready", "Eingerichtet."))
    tr = NanoThenWhisper(nano_fails=False)
    pipeline, rec = _pipeline(tmp_path, tr)
    pipeline.c.glossary = ["Projekt Phoenix"]
    result = pipeline.run(rec, engine="nano")
    assert tr.engines == ["nano"]
    t = rec.load_meta()["processing"]["transcription"]
    assert t["engine"]["used"] == "nano" and t["engine"]["info"]["engine"] == "nano"
    assert any("Glossar und Zusatzkontext wirken bei Transcribe 2 Nano nicht" in m for m in result.messages)
    assert "Transcribe 2 Nano (Versuch)" in (rec.folder / "transcript.md").read_text(encoding="utf-8")


def test_nano_not_ready_falls_back_before_starting(tmp_path: Path):
    tr = NanoThenWhisper(nano_fails=False)
    pipeline, rec = _pipeline(tmp_path, tr)
    pipeline.cfg.transcription.engine = "nano"
    result = pipeline.run(rec)
    assert tr.engines == ["whisper"]
    assert any("nicht nutzbar" in m for m in result.messages)
    assert rec.load_meta()["processing"]["transcription"]["engine"]["requested"] == "nano"


def test_whisper_default_is_unchanged(tmp_path: Path):
    tr = NanoThenWhisper()
    pipeline, rec = _pipeline(tmp_path, tr)
    pipeline.run(rec)
    assert tr.engines == ["whisper"]
    assert rec.load_meta()["processing"]["transcription"]["engine"] == {
        "requested": "whisper", "used": "whisper", "info": {"engine": "whisper", "model": "large-v3-turbo"}}


def test_retranscribe_with_nano_goes_through_the_queue(tmp_path: Path, monkeypatch):
    from callrec.jobs import ProcessingQueue

    seen: list[dict] = []

    class P:
        def run(self, rec, steps, progress, language=None, should_cancel=None, profile=None, engine=None):
            seen.append({"engine": engine, "steps": set(steps)})

    q = ProcessingQueue(lambda **kw: P())
    import threading

    done = threading.Event()
    q.submit(SimpleNamespace(folder=tmp_path, duration=lambda: 0.0), {"transcribe", "render"},
             on_done=lambda *a: done.set(), engine="nano")
    assert done.wait(10)
    assert seen == [{"engine": "nano", "steps": {"transcribe", "render"}}]


def test_settings_page_offers_the_engine_and_rejects_nano_before_the_setup(monkeypatch):
    from callrec.config import Config
    from callrec.ui import settingsmodel as sm

    ids = {f["id"]: f for p in sm.schema(Config()) for f in p["fields"]}
    assert ids["transcription.engine"]["choices"] == [["whisper", "Whisper (Standard)"],
                                                      ["nano", "Transcribe 2 Nano (Versuch)"]]
    assert ids["processing.backlog_max_wait_hours"]["value"] == 12.0
    assert "nano" in next(p for p in sm.schema(Config()) if p["key"] == "transcription")["extras"]
    res = sm.save(Config(), {"transcription.engine": "nano"}, [], lambda c: None)
    assert "nicht auswählbar" in res["error"]
    monkeypatch.setattr(nano, "status", lambda: nano.Status("ready", "ok"))
    saved: list = []
    assert sm.save(Config(), {"transcription.engine": "nano", "processing.backlog_max_wait_hours": "6"}, [],
                   saved.append) == {"ok": True}
    assert saved[0].transcription.engine == "nano" and saved[0].processing.backlog_max_wait_hours == 6.0


def test_config_validates_engine_and_backlog_limit():
    from callrec.config import Config, ConfigError, config_from_dict

    assert Config().transcription.engine == "whisper" and Config().processing.backlog_max_wait_hours == 12.0
    with pytest.raises(ConfigError):
        config_from_dict({"transcription": {"engine": "parakeet"}})
    with pytest.raises(ConfigError):
        config_from_dict({"processing": {"backlog_max_wait_hours": -1}})
    assert config_from_dict({"processing": {"backlog_max_wait_hours": 0}}).processing.backlog_max_wait_hours == 0


def test_default_config_template_has_the_new_settings():
    import tomllib

    from callrec.config import DEFAULT_CONFIG_TEMPLATE

    data = tomllib.loads(DEFAULT_CONFIG_TEMPLATE)
    assert data["transcription"]["engine"] == "whisper" and data["processing"]["backlog_max_wait_hours"] == 12


# -- engine comparison --------------------------------------------------------------------------------------------
def test_differences_and_verdict():
    from callrec.asr import benchmark as bm

    a = ["Herr", "Müller", "hat", "am", "12.", "März", "äh", "das", "Projekt", "Phoenix", "vorgestellt"]
    b = ["Herr", "Miller", "hat", "am", "zwölften", "März", "das", "Projekt", "Fönix", "vorgestellt"]
    rows, cats = bm.differences(a, b)
    assert [r["whisper"] for r in rows] == ["Müller", "12.", "äh", "Phoenix"]
    assert rows[0]["before"] == "Herr" and rows[-1]["after"] == "vorgestellt"
    assert cats["names"] == 4 and cats["numbers"] == 1 and cats["fillers"] == 1 and cats["other"] == 1
    cmp = {"whisper": {"rtf": 0.31}, "nano": {"rtf": 0.05, "repetitions": 0, "empty": 0}, "agreement": 0.93,
           "categories": cats}
    v = bm.engine_verdict(cmp)
    assert v.startswith("Nano ist auf diesem PC 6,2-mal schneller; 93 % gleiche Wörter; Abweichungen vor allem bei "
                        "Namen"), v
    assert "langsamer" in bm.engine_verdict({**cmp, "nano": {"rtf": 0.62}})
    assert "unvollständig" in bm.engine_verdict({"whisper": {}, "nano": {}})


def test_engine_comparison_end_to_end_keeps_no_text_on_disk(tmp_path: Path, monkeypatch):
    """Both worker runs in-process on synthetic recordings: counts in benchmark.json, words nowhere on disk."""
    pytest.importorskip("faster_whisper")
    import contextlib
    import random

    from callrec import paths
    from callrec.asr import benchmark as bm
    from callrec.asr import nano_engine as ne
    from callrec.asr import worker
    from callrec.config import Config
    from tests import test_engines_050 as te
    from tests import test_session_truth as tt
    from tests.conftest import make_recording

    rng = random.Random(2)
    lang_of: dict[int, str] = {}
    tt.TruthWhisper.lang_of = lang_of
    audio: dict[str, Any] = {}
    chunks: dict[str, Any] = {}
    folders = []
    for i in range(2):
        rec = make_recording(tmp_path / f"r{i}")
        from callrec.audio.finalize import finalize_recording

        finalize_recording(rec.folder, "flac", False, False)
        folders.append(rec.folder)
        from callrec.audio.finalize import find_audio

        fa = find_audio(rec.folder)
        assert fa is not None
        for path in (fa.mic, fa.remote):
            s, _w, c = tt.make_track(rng, 120, 1 + 1000 * len(audio), lang_of)
            audio[str(path)], chunks[str(path)] = s, c
    monkeypatch.setattr(worker, "_decode_track", lambda p: audio[str(p)])
    def vad(x: Any, params: Any) -> list[dict[str, int]]:
        for k, a in audio.items():
            if a is x:
                return [dict(c) for c in chunks[k]]
        return [{"start": 0, "end": len(x)}]  # an excerpt: one chunk

    monkeypatch.setattr(worker, "_vad_chunks", vad)
    monkeypatch.setattr(nano, "status", lambda: nano.Status("ready", "ok", "m"))

    def nano_engine(job: dict, threads: int) -> Any:
        return ne.NanoEngine("m", threads, loader=te.fake_loader(), inference_mode=contextlib.nullcontext)

    def runner(cmd: list[str], feed) -> int:
        job, out = cmd[cmd.index("--benchmark-engines") + 1], cmd[cmd.index("--out") + 1]
        assert json.loads(Path(job).read_text(encoding="utf-8")).get("engine") in ("whisper", "nano")
        return bm.engines_worker_main(job, out, model_factory=tt.TruthWhisper, engine_factory=nano_engine)

    monkeypatch.setattr(sys.modules["callrec.asr.benchmark"], "busy_reason", lambda: "")
    monkeypatch.setattr(sys.modules["callrec.asr.benchmark"], "engines_worker_main", bm.engines_worker_main)
    import importlib

    torch_stub = SimpleNamespace(set_num_threads=lambda n: None)
    real_import = importlib.import_module
    monkeypatch.setattr(importlib, "import_module", lambda name, *a: torch_stub if name == "torch" else
                        real_import(name, *a))
    cmp = bm.run_engine_comparison(Config(), folders, 60.0, runner=runner)
    assert len(cmp["excerpts"]) == 4 and {e["track"] for e in cmp["excerpts"]} == {"mic", "remote"}
    assert cmp["agreement"] == 1.0 and cmp["nano"]["thread_runs"] and cmp["verdict"]
    assert all(e["language"] == "de" for e in cmp["excerpts"])
    assert cmp["differences"] and all(d["rows"] == [] for d in cmp["differences"])
    stored = json.loads(bm.result_file().read_text(encoding="utf-8"))["engines"]
    assert "differences" not in stored and stored["agreement"] == 1.0
    text = json.dumps(stored)
    assert '"w1' not in text and "words" not in json.dumps(stored["excerpts"][0]).replace("_words", "")
    # no word files left behind; the lines read well
    assert not list((paths.data_dir() / "benchmark").glob("engine_words*"))
    assert not list((paths.data_dir() / "benchmark").glob("engines_*.json"))
    lines = bm.engine_report_lines(cmp)
    assert any("gleiche Wörter" in line for line in lines)
    # a later speed measurement keeps the comparison
    data = json.loads(bm.result_file().read_text(encoding="utf-8"))
    assert bm.speed_overview(Config())["engine_lines"] and "engines" in data

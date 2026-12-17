"""Command line interface (``callrec ...``). Without arguments the tray app starts."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from callrec import __version__, paths
from callrec.config import ConfigError, load_config, write_default_config
from callrec.pipeline import ALL_STEPS, STEP_PRESETS, STEPS

log = logging.getLogger(__name__)

PRESETS = STEP_PRESETS


def _steps(value: str) -> set[str]:
    if value in PRESETS:
        return set(PRESETS[value])
    steps = {s.strip() for s in value.split(",") if s.strip()}
    unknown = steps - ALL_STEPS
    if unknown:
        raise argparse.ArgumentTypeError(f"Unbekannte Schritte: {', '.join(sorted(unknown))}")
    return steps


def _recording(path: str):  # type: ignore[no-untyped-def]
    from callrec.recording import Recording

    rec = Recording(Path(path))
    if not rec.exists():
        raise SystemExit(f"Keine Aufnahme gefunden (meta.json fehlt): {path}")
    return rec


def _print_progress(step: str, frac: float, msg: str) -> None:
    """Pipeline progress: one line updated in place on a terminal, rate-limited otherwise."""
    from callrec.console import default_status
    from callrec.jobs import status_text

    default_status().update(status_text(step, frac, msg))


def _say(text: str) -> None:
    from callrec.console import default_status

    default_status().message(text)


def cmd_process(args: argparse.Namespace) -> int:
    from callrec.factory import build_pipeline

    cfg = load_config(preset=getattr(args, "preset", None))
    if args.model:
        cfg.transcription.model = args.model
    if args.device:
        cfg.transcription.device = args.device
    language = (args.language or "").strip().lower() or None
    if language and language != "auto" and not re.fullmatch(r"[a-z]{2,3}", language):
        raise SystemExit(f"Ungültige Sprache {args.language!r}: Sprachcode wie de oder en, oder auto")
    rec = _recording(args.folder)
    if "summarize" in args.steps and not _cloud_consent_ok(cfg, rec, getattr(args, "confirm_anthropic", False)):
        return 1
    from callrec.asr.transcriber import TranscriptionCancelled

    try:
        pipeline = build_pipeline(cfg)
        kwargs: dict[str, Any] = {}
        if language:
            kwargs["language"] = language
        if getattr(args, "profile", None):
            kwargs["profile"] = args.profile
        if getattr(args, "engine", None):
            kwargs["engine"] = args.engine
            if args.engine == "nano":
                from callrec.asr import nano

                st = nano.status()
                if not st.ready:
                    print(f"Transcribe 2 Nano ist nicht nutzbar: {st.text} (callrec asr install nano)")
                    return 1
        result = pipeline.run(rec, args.steps, _print_progress, **kwargs)
    except (KeyboardInterrupt, TranscriptionCancelled):
        _say("Abgebrochen. Ein erneuter Aufruf setzt fort (bereits geladene Modelldateien bleiben erhalten).")
        return 130
    from callrec.console import default_status

    default_status().finish()
    for m in result.messages:
        print(m)
    if result.unassigned_speakers:
        print(f"{result.unassigned_speakers} Sprecher noch nicht zugeordnet: callrec speakers \"{rec.folder}\"")
    print(f"Fertig: {rec.folder}")
    if cfg.active_preset:
        print(f"(Preset: {cfg.active_preset})")
    return 0


def _cloud_consent_ok(cfg, rec, confirm: bool) -> bool:  # type: ignore[no-untyped-def]
    """Recording made before Anthropic was selected: send its transcript only after a typed 'ja'."""
    from callrec.consent import (
        LATER_STATEMENT_ANTHROPIC,
        ConsentError,
        cloud_summary_covered,
        later_confirmation,
        record_later_confirmation,
    )

    provider = cfg.summary.provider if cfg.summary.enabled else ""
    if cloud_summary_covered(rec.load_meta(), provider):
        return True
    if not confirm:
        print("Die Einwilligung dieser Aufnahme erwähnt die Übertragung an Anthropic nicht. Mit "
              "--confirm-anthropic können Sie die Zustimmung aller Teilnehmenden nachträglich bestätigen.")
        return False
    if sys.stdin is None or not sys.stdin.isatty():
        print("Die Bestätigung muss in einem Konsolenfenster eingetippt werden.")
        return False
    print(LATER_STATEMENT_ANTHROPIC)
    answer = input("Bitte 'ja' eingeben, um zu bestätigen: ").strip().lower()
    me = (rec.load_meta().get("self") or {}).get("name") or "Benutzer"
    try:
        record_later_confirmation(rec, later_confirmation(str(me), "cli", answer == "ja"))
    except ConsentError as exc:
        print(exc)
        return False
    return True


def cmd_speakers_report(args: argparse.Namespace) -> int:
    """0.5.2: why were questions still asked? Aggregate over the last N recordings, anonymised export."""
    from callrec.factory import build_pipeline, profile_store
    from callrec.speakers import report

    cfg = load_config()
    store = profile_store()
    data = report.build(cfg.recordings_path(), store, cfg, last=int(args.last), include_names=bool(args.names),
                        pipeline=build_pipeline(cfg, store))
    for line in report.text_lines(data):
        print(line)
    out = report.export(data, Path(args.out) if args.out else report.default_path())
    print(f"\n{'Auswertung mit Namen' if args.names else 'Anonymisierte Auswertung'} gespeichert (ohne Ton, Text, "
          f"Stimmmerkmale{'' if args.names else ', Namen als „Person n“'}): {out}")
    return 0


def cmd_speakers_rebind(args: argparse.Namespace) -> int:
    """0.5.2: recordings of the stale-calendar days: the right event, then the speaker recognition again."""
    from datetime import date

    from callrec.factory import build_calendar_service, build_pipeline, profile_store
    from callrec.recording import list_recordings
    from callrec.review import archive_speakers
    from callrec.speakers import rebind

    cfg = load_config()
    try:
        start = date.fromisoformat(args.date_from)
        end = date.fromisoformat(args.date_to or args.date_from)
    except (TypeError, ValueError):
        print("Zeitraum angeben: --from JJJJ-MM-TT [--to JJJJ-MM-TT]")
        return 2
    cal = build_calendar_service(cfg)
    if cal.source is None:
        print("Kein Microsoft-Kalender verbunden – erst „callrec login“.")
        return 1
    rp = rebind.plan(list_recordings(cfg.recordings_path()), cal, start, end)
    for line in rp.lines():
        print(line)
    if not args.apply:
        print("\nNur Vorschau. Übernehmen mit --apply (vorher wird eine Sicherung angelegt).")
        return 0
    store = profile_store()
    pipeline = build_pipeline(cfg, store)

    def rerun(rec: Any) -> None:
        archive_speakers(rec)
        pipeline.run(rec, {"identify", "render"})

    for line in rebind.apply(store, rp, rerun):
        print(line)
    return 0


def cmd_speakers(args: argparse.Namespace) -> int:
    from callrec.factory import profile_store
    from callrec.review import name_choices, self_overview, speaker_overview
    from callrec.transcript import fmt_ts

    if args.folder == "report":
        return cmd_speakers_report(args)
    if args.folder == "rebind":
        return cmd_speakers_rebind(args)
    cfg = load_config()
    rec = _recording(args.folder)
    me = self_overview(rec)
    print(f"ME   Ich – {me.name} (Mikrofonspur, immer Sie): {me.utterances} Beiträge, {fmt_ts(me.talk_time_s)} Sprechzeit")
    from callrec.speakers.identify import explain_lines

    decisions = (((rec.load_meta().get("processing") or {}).get("identification") or {}).get("decisions") or {})
    for ov in speaker_overview(rec):
        state = f"= {ov.name}" + (f" (automatisch, {ov.score:.2f})" if ov.source == "auto" and ov.score is not None else "") if ov.name else "(nicht zugeordnet)"
        if not ov.name and ov.preselect_name:
            state += f" – Vorschlag: {ov.preselect_name}" + (f" ({ov.preselect_score:.2f})" if ov.preselect_score is not None else "")
        print(f"{ov.id:<4} {ov.label:<12} {fmt_ts(ov.talk_time_s)}  {state}")
        if ov.note and (not ov.name or getattr(args, "explain", False)):
            print(f"      {ov.note}")
        if getattr(args, "explain", False):
            for line in explain_lines(decisions.get(ov.id), ov.name, ov.source):
                print(f"      · {line}")
        if ov.sample_text:
            print(f"      „{ov.sample_text}“")
    choices = name_choices(rec, profile_store(), all_profiles=cfg.speakers.match_scope == "all_profiles")
    if choices:
        print("\nMögliche Namen: " + ", ".join(choices))
    print('\nZuordnen mit: callrec assign "<Ordner>" S1="Vorname Nachname" ...')
    return 0


def cmd_assign(args: argparse.Namespace) -> int:
    from callrec.factory import build_pipeline, profile_store
    from callrec.review import apply_assignments, parse_cli_assignments

    cfg = load_config()
    rec = _recording(args.folder)
    profiles = profile_store()
    pipeline = build_pipeline(cfg, profiles)
    msgs = apply_assignments(rec, parse_cli_assignments(args.assignments, args.no_profile), profiles,
                             lambda: pipeline.run(rec, {"render"}), min_learn_speech_s=cfg.speakers.min_learn_speech_s)
    for m in msgs:
        print(m)
    if args.resummarize:
        pipeline.run(rec, {"summarize"}, _print_progress)
    print(f"Transkript aktualisiert: {rec.transcript_path}")
    return 0


def cmd_review(args: argparse.Namespace) -> int:
    import tkinter as tk

    from callrec.factory import build_pipeline, profile_store
    from callrec.ui.dialogs import review_speakers

    cfg = load_config()
    rec = _recording(args.folder)
    profiles = profile_store()
    pipeline = build_pipeline(cfg, profiles)
    root = tk.Tk()
    root.withdraw()
    review_speakers(root, rec, profiles, lambda: pipeline.run(rec, {"render"}),
                    lambda: pipeline.run(rec, {"summarize"}, _print_progress), speaker_cfg=cfg.speakers)
    root.destroy()
    return 0


def cmd_profiles(args: argparse.Namespace) -> int:
    from callrec.factory import profile_store

    store = profile_store()
    if args.action == "list":
        profs = store.all_profiles()
        if not profs:
            print("Keine Stimmprofile gespeichert.")
        for p in profs:
            print(f"{p.id[:8]}  {p.name:<28} {p.email:<30} Proben: {p.samples:<3} Modell: {p.model_id}  ({p.updated_at})")
        return 0
    if args.action == "stats":
        from callrec.speakers.stats import profile_stats, stats_lines

        k = (args.key or "").strip().casefold()
        profs = [p for p in store.all_profiles() if not k or k in (p.id.casefold(), p.id[:8].casefold(),
                                                                    p.name.casefold(), p.email.casefold())]
        if not profs:
            print("Keine Stimmprofile gefunden.")
            return 1
        for p in profs:
            print("\n".join(stats_lines(profile_stats(p))))
        return 0
    if args.action in ("never", "always", "normal"):
        if not args.key:
            raise SystemExit("Bitte Name, E-Mail oder ID angeben")
        k = args.key.strip().casefold()
        profs = [p for p in store.all_profiles() if k in (p.id.casefold(), p.id[:8].casefold(), p.name.casefold(),
                                                          p.email.casefold())]
        for p in profs:
            store.set_mode(p.id, "" if args.action == "normal" else args.action)
            print(f"{p.name}: " + {"never": "nie automatisch zuordnen", "always": "immer erkennen, auch ohne Einladung",
                                   "normal": "normal (nur als Teilnehmende/r)"}[args.action])
        return 0 if profs else 1
    if args.action == "repair":
        from callrec.speakers import repair

        rp = repair.plan(store, load_config().recordings_path())
        print("\n".join(rp.lines()))
        if rp.empty:
            repair.mark_done("nothing")
            return 0
        if not args.yes and input("Übernehmen? (ja/nein) ").strip().lower() != "ja":
            print("Nichts geändert.")
            return 1
        print("\n".join(repair.apply(store, rp)))
        return 0
    if args.action == "restore":
        from callrec.speakers import backup

        latest = backup.latest()
        print(backup.describe(latest))
        if latest is None:
            return 1
        if not args.yes and input("Wiederherstellen? (ja/nein) ").strip().lower() != "ja":
            print("Nichts geändert.")
            return 1
        n, folders = backup.restore(store, latest)
        from callrec.factory import build_pipeline
        from callrec.recording import Recording
        from callrec.review import mark_summary_outdated

        pipeline = build_pipeline(load_config(), store)
        for folder in folders:
            rec = Recording(folder)
            mark_summary_outdated(rec, {}, rec.load_speakers())
            pipeline.run(rec, {"render"})
        print(f"{n} Stimmprofil(e) und die Sprecherdaten von {len(folders)} Aufnahme(n) wiederhergestellt.")
        return 0
    if args.action == "delete":
        if not args.key:
            raise SystemExit("Bitte Name, E-Mail oder ID angeben")
        deleted = store.delete(args.key)
        if not deleted:
            print(f"Kein Profil für {args.key!r} gefunden.")
            return 1
        for p in deleted:
            print(f"Gelöscht: {p.name} ({p.id[:8]})")
        return 0
    if args.action == "delete-all":
        if not args.yes and input("ALLE Stimmprofile löschen? (ja/nein) ").strip().lower() != "ja":
            print("Abgebrochen.")
            return 1
        print(f"{store.delete_all()} Profil(e) gelöscht.")
        return 0
    if args.action in ("show", "reset", "rebuild"):
        if not args.key:
            raise SystemExit("Bitte Name, E-Mail oder ID angeben")
        k = args.key.strip().casefold()
        found = [p for p in store.all_profiles() if k in (p.id.casefold(), p.id[:8].casefold(), p.name.casefold(),
                                                          p.email.casefold())]
        if not found:
            print(f"Kein Profil für {args.key!r} gefunden.")
            return 1
        from callrec.review import SOURCE_TEXT

        for p in found:
            if args.action == "reset":
                from callrec.speakers.profiles import only_legacy_unconfirmed

                left = store.reset_to_confirmed(p.id)
                if left is not None and only_legacy_unconfirmed(left):
                    print(f"{p.name}: nur Einträge einer früheren Version - unverändert (rebuild oder delete)")
                    continue
                print(f"{p.name}: nur Bestätigtes behalten" + ("" if left else " - nichts bestätigt, Profil gelöscht"))
                continue
            if args.action == "rebuild":
                from callrec.review import rebuild_profile

                print(rebuild_profile(store, p.id, load_config().recordings_path()))
                continue
            print(f"{p.name} <{p.email}> ({p.id[:8]}), Modell {p.model_id}, gelernt aus:")
            for i, c in enumerate(p.contributions):
                where = f"{c.folder or c.recording[:8]} {c.speaker}" if c.recording else "–"
                print(f"  [{i}] {SOURCE_TEXT.get(c.source, c.source):<38} {where:<50} {c.seconds:5.0f} s  {c.at}")
        return 0
    return 2


def _version_string() -> str:
    try:
        from callrec.updater import read_install_info

        commit = str(read_install_info().get("commit") or "")
    except Exception:  # noqa: BLE001 - --version must always work
        commit = ""
    return f"callrec {__version__}" + (f" ({commit[:10]})" if commit else "")


def cmd_postinstall(args: argparse.Namespace) -> int:
    """After setup.ps1 / an update: Start-menu shortcut, autostart entry, GPU check, install record."""
    from callrec.autostart import Autostart
    from callrec.updater import record_install

    if sys.platform == "win32":
        try:
            create_start_menu_shortcut()
        except Exception as exc:  # noqa: BLE001
            print(f"Startmenü-Verknüpfung nicht erstellt: {exc}")
        try:
            print(Autostart.for_this_pc().repair_if_stale() or "Autostart unverändert.")
        except Exception as exc:  # noqa: BLE001
            print(f"Autostart nicht geprüft: {exc}")
        try:
            from callrec.asr.gpu import gpu_status

            print(gpu_status(force=True).describe())
        except Exception as exc:  # noqa: BLE001
            print(f"GPU-Prüfung fehlgeschlagen: {exc}")
    info = record_install()
    print(f"Installiert: CallRecorder {info.get('version')} ({str(info.get('commit') or 'kein Git-Stand')[:10]})")
    return 0


def ps_quote(text: str) -> str:
    """A PowerShell single-quoted literal (a path like C:\\Users\\O'Brien must not end the string)."""
    return "'" + text.replace("'", "''") + "'"


def create_start_menu_shortcut() -> None:  # pragma: no cover - Windows only
    import subprocess

    from callrec.autostart import pythonw_for
    from callrec.ui.appid import icon_path, shortcut_script
    from callrec.updater import app_root

    # target, icon and the AppUserModelID of the running app: a pinned taskbar button starts CallRecorder
    script = shortcut_script(str(pythonw_for()), "-m callrec tray", str(app_root()), str(icon_path()))
    subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], check=True,  # noqa: S603, S607
                   capture_output=True, timeout=60)


def cmd_update(args: argparse.Namespace) -> int:
    """Check for / install the released version (``check`` only reads)."""
    from callrec.updater import (
        UpdateError,
        Updater,
        helper_plan,
        launch_helper,
        read_install_info,
        restore_check,
    )

    cfg = load_config()
    try:
        up = Updater(cfg.update.repo_url, cfg.update.branch)
        if args.action == "restore":
            info = read_install_info()
            res = restore_check(up, str(info.get("previous_commit") or ""), str(info.get("previous_version") or ""))
            if not _app_closed():
                return 1
            plan = helper_plan(res, str(info["previous_commit"]), str(info.get("previous_version") or ""), "restore")
            plan["restart"] = []  # app_pid = this console process: the helper waits until it has exited
            launch_helper(plan)
            print("Wiederherstellung gestartet – Protokoll: " + plan["log"])
            return 0
        res = up.check()
    except UpdateError as exc:
        print(f"Update nicht möglich: {exc}")
        return 1
    print(res.message)
    if res.release is not None and res.release.notes:
        print("Neu:\n" + "\n".join(f"  - {n}" for n in res.release.notes))
    if args.action == "check":
        return 0
    if not res.available or res.release is None:
        return 0
    if up.local_changes():
        print("Im Programmordner gibt es lokale Änderungen – Update abgelehnt.")
        return 1
    if not _app_closed():
        return 1
    plan = helper_plan(res, res.release.commit, res.release.version)
    plan["restart"] = []  # app_pid = this console process: the helper waits until it has exited
    launch_helper(plan)
    print("Update-Helfer gestartet – Fortschritt im eigenen Fenster, Protokoll: " + plan["log"])
    return 0


def _app_closed() -> bool:
    """From the console: the tray app must not run while its program folder and venv are replaced."""
    from callrec.ui.app import acquire_single_instance

    if acquire_single_instance():  # held until this process exits (the helper waits for that)
        return True
    print("CallRecorder läuft noch – bitte zuerst beenden (Infobereich: Rechtsklick > Beenden) oder in der App "
          "Hilfe > Nach Updates suchen verwenden.")
    return False


def cmd_recheck(args: argparse.Namespace) -> int:
    """ "Sprecherzuordnung neu prüfen" for one recording (automatic assignments only)."""
    from callrec.factory import build_pipeline, profile_store
    from callrec.review import archive_speakers, foreign_old_assignments, reset_speakers

    cfg = load_config()
    rec = _recording(args.folder)
    store = profile_store()
    pipeline = build_pipeline(cfg, store)
    foreign = foreign_old_assignments(rec, pipeline._participants(rec))
    if foreign:
        print("Frühere Zuordnungen zu Nicht-Teilnehmenden (womöglich ungeprüft übernommen):")
        for _sid, label, name in foreign:
            print(f"  {label}: {name}")
        if args.reset_foreign:
            archive_speakers(rec)
            reset_speakers(rec, [sid for sid, _l, _n in foreign], store)
            print("Zurückgesetzt.")
        else:
            print("Mit --reset-foreign zurücksetzen.")
    changes = pipeline.preview_identification(rec)
    if not changes:
        print("Keine Änderung nach der aktuellen Regel. Manuelle Zuordnungen werden nie geändert.")
        return 0
    for label, before, after in changes:
        print(f"{label}: {before} -> {after}")
    if not args.yes and input("Übernehmen? (ja/nein) ").strip().lower() != "ja":
        print("Nichts geändert.")
        return 1
    from callrec.review import legacy_profile_updates

    sharpened = [n for n in legacy_profile_updates(rec) if any(before == n for _l, before, _a in changes)]
    archive_speakers(rec)
    pipeline.run(rec, {"identify", "render"}, _print_progress)
    print(f"Transkript aktualisiert: {rec.transcript_path}")
    if sharpened:
        print("Die frühere Version hat diese Stimmprofile mit der Aufnahme nachgeschärft: " + ", ".join(sharpened)
              + ". Waren die Zuordnungen falsch: callrec profiles rebuild \"<Name>\"")
    return 0


def cmd_reidentify(args: argparse.Namespace) -> int:
    """ "Sprecher neu erkennen": the identification again with the current rules and profiles, for
    recordings that still have speaker data. Your own assignments are never changed."""
    from callrec.factory import build_pipeline, profile_store
    from callrec.recording import list_recordings
    from callrec.review import archive_speakers

    cfg = load_config()
    recs = list_recordings(cfg.recordings_path()) if args.all else [_recording(f) for f in args.folders]
    if not recs:
        raise SystemExit("Bitte Ordner angeben oder --all")
    from callrec.speakers import backup

    store = profile_store()
    pipeline = build_pipeline(cfg, store)
    recs = [r for r in recs if r.speakers_path.exists() and r.embeddings_path.exists()]
    b = backup.create(store, recs, f"Sprecher neu erkennen ({len(recs)} Aufnahmen)")
    print(f"Sicherung: {b} ('callrec profiles restore' stellt sie wieder her)")
    done = 0
    for rec in recs:
        before = {sid: s.display for sid, s in rec.load_speakers().items()}
        archive_speakers(rec)
        pipeline.run(rec, {"identify", "render"})
        after = rec.load_speakers()
        changed = [f"{s.label}: {before.get(sid, s.label)} -> {s.display}" for sid, s in after.items()
                   if sid != "ME" and before.get(sid) != s.display]
        done += 1
        print(f"{rec.folder.name}: " + ("; ".join(changed) if changed else "unverändert"))
    print(f"{done} Aufnahme(n) neu erkannt (manuelle Zuordnungen unverändert).")
    return 0


def cmd_diagnostics(args: argparse.Namespace) -> int:
    """Anonymised diagnostics of the speaker recognition of one recording (numbers and rules only)."""
    from callrec.speakers import diagnostics

    cfg = load_config()
    rec = _recording(args.folder)
    out = Path(args.out) if args.out else diagnostics.default_path(rec)
    diagnostics.export(rec, out, cfg, include_names=args.names)
    print(f"Diagnose gespeichert: {out}" + ("" if args.names else " (ohne Namen)"))
    return 0


def cmd_purge_voiceprints(args: argparse.Namespace) -> int:
    """Delete the per-recording speaker embeddings (biometric data) of one or all recordings."""
    from callrec.recording import list_recordings

    if args.all:
        recs = list_recordings(load_config().recordings_path())
    elif args.folder:
        recs = [_recording(args.folder)]
    else:
        raise SystemExit("Ordner oder --all angeben")
    n = sum(1 for r in recs if r.delete_embeddings())
    print(f"Stimm-Embeddings in {n} Aufnahme(n) gelöscht. (Neue Sprecherzuordnung danach nur nach 'callrec process <Ordner> --steps rediarize'.)")
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    """Hand over the SUMMARY (only) of one recording to SharePoint - explicit action."""
    from callrec.factory import perform_handoff
    from callrec.handoff import HANDOFF_WARNING, HandoffError, build_summary_document, last_handoff

    cfg = load_config()
    rec = _recording(args.folder)
    try:
        doc = build_summary_document(rec, cfg.handoff.include_participant_emails)
    except HandoffError as exc:
        print(exc)
        return 1
    target = cfg.handoff.folder if cfg.handoff.mode == "folder" else f"Graph-Upload ({cfg.handoff.graph_folder or '/'})"
    print(HANDOFF_WARNING)
    print(f"\nZiel: {target}\nDatei: {doc.filename}\n" + "-" * 60)
    print(doc.markdown)
    print("-" * 60)
    prev = last_handoff(rec)
    if prev:
        print(f"Zuletzt übergeben: {prev.get('at')} -> {prev.get('location')}"
              + (" (identischer Inhalt)" if prev.get("sha256") == doc.sha256 else ""))
    if not args.yes and input("Jetzt übergeben? (ja/nein) ").strip().lower() != "ja":
        print("Abgebrochen.")
        return 1
    try:
        entry = perform_handoff(cfg, rec, doc.sha256)  # exactly what was shown above
    except Exception as exc:
        print(f"Übergabe fehlgeschlagen: {exc}")
        return 1
    print(f"Übergeben: {entry['location']}")
    return 0


def cmd_llm(args: argparse.Namespace) -> int:
    from callrec.llm import OLLAMA_UPDATE_HINT, LlmUnavailable, make_provider

    cfg = load_config()
    try:
        p = make_provider(cfg.summary)
        if args.action == "models":
            for m in p.list_models():
                print(("* " if m == cfg.summary.model else "  ") + m)
        elif args.action == "version":
            v = p.version()
            print(f"{p.name} {v or '(Version nicht abfragbar)'} unter {p.base_url}")
            print(OLLAMA_UPDATE_HINT)
        elif args.action == "pull":
            model = args.model or cfg.summary.model

            def progress(status: str, frac: float | None) -> None:
                sys.stdout.write(f"\r{status:<50} {'' if frac is None else f'{frac * 100:5.1f} %'}")
                sys.stdout.flush()

            p.pull(model, progress)
            print(f"\nModell {model} ist aktuell.")
    except (LlmUnavailable, ValueError) as exc:
        print(exc)
        return 1
    return 0


def cmd_preset(args: argparse.Namespace) -> int:
    from callrec.config import list_presets, save_preset

    if args.action == "list":
        active = load_config(preset="").general.preset
        for n in list_presets():
            print(("* " if n == active else "  ") + n)
        return 0
    if not args.name:
        raise SystemExit("Bitte Preset-Namen angeben")
    if args.action == "save":
        print(save_preset(load_config(), args.name))
        return 0
    path = paths.presets_dir() / f"{args.name}.toml"
    print(path.read_text(encoding="utf-8") if path.exists() else f"Preset {args.name!r} nicht gefunden")
    return 0


def cmd_versions(args: argparse.Namespace) -> int:
    from callrec.versions import list_versions

    rec = _recording(args.folder)
    for kind in ("transcript", "summary"):
        print(f"{kind}:")
        for v in list_versions(rec, kind):
            st = v.get("settings") or {}
            t = st.get("transcription") or {}
            extra = f"Modell {t.get('model', '?')}, Preset {st.get('preset') or '-'}" if kind == "transcript" else \
                f"LLM {(st.get('llm') or {}).get('model', '?')}, aus Transkript v{st.get('transcript_version')}"
            print(f"  v{v['version']}  {v.get('created', '')}  {v.get('file', '')}  ({extra})")
    return 0


def cmd_login(args: argparse.Namespace) -> int:
    from callrec.calendar.graph import GraphClient
    from callrec.factory import graph_auth

    cfg = load_config()
    if not cfg.calendar.client_id.strip():
        raise SystemExit(f"calendar.client_id ist leer - bitte in {paths.config_file()} eintragen (siehe README).")
    auth = graph_auth(cfg)
    if args.action == "logout":
        auth.logout()
        print("Abgemeldet, Token-Cache geleert.")
        return 0
    if args.action == "login":
        auth.login_interactive()
    from callrec.calendar.graph import GraphError

    try:
        token = auth.token_silent()
    except GraphError as exc:  # 0.5.1: expired/revoked sign-in or no connection - said, not a traceback
        print(f"{exc}\nBitte: callrec login" if getattr(exc, "kind", "") == "signin" else str(exc))
        return 1
    if not token:
        print("Nicht angemeldet. Bitte: callrec login")
        return 1
    me = GraphClient(lambda: token, timeout=cfg.calendar.request_timeout_s).get_me()
    print(f"Angemeldet als {me.name} <{me.email}>")
    return 0


def cmd_event(args: argparse.Namespace) -> int:
    from callrec.factory import build_calendar_service

    cfg = load_config()
    svc = build_calendar_service(cfg)
    if getattr(args, "debug", False):
        return _event_debug(svc)
    s = svc.suggest_from_ics(Path(args.ics)) if args.ics else svc.suggest()
    if s.message:
        print(s.message)
    if s.event is None:
        print("Kein Termin ausgewählt.")
        return 1
    ev = s.event
    from callrec.naming import recording_basename

    print(f"Termin:   {ev.subject}  ({ev.start.astimezone():%d.%m.%Y %H:%M}–{ev.end.astimezone():%H:%M}, online={ev.is_online})")
    print("Personen: " + ", ".join(p.display for p in s.participants))
    print(f"Ordner:   {recording_basename(ev.start.astimezone(), ev.subject)}")
    return 0


def _event_debug(svc: Any) -> int:
    """``callrec event --debug``: what the calendar side knows (no tokens) - before and after one refresh now.
    To send back when the event list is wrong."""
    from callrec.calendar.service import diagnostics_lines

    print("Kalender-Diagnose – Stand vor dem Abruf (Zwischenspeicher der App):")
    for line in diagnostics_lines(svc.diagnostics()):
        print("  " + line)
    view = svc.refresh("callrec event --debug")
    print("\nAbruf jetzt: " + ("erfolgreich" if view.ok else f"FEHLGESCHLAGEN – {view.status.reason}"))
    for line in diagnostics_lines(svc.diagnostics()):
        print("  " + line)
    events = svc.ranked(view)
    print(f"\nTermine für {view.day:%d.%m.%Y} ({len(events)}):")
    for ev in events:
        print(f"  {ev.start.astimezone():%H:%M}–{ev.end.astimezone():%H:%M}  {ev.subject}"
              + ("  [online]" if ev.is_online else "") + (f"  ({len(ev.participants())} Personen)"))
    s = svc.suggest()
    print("\nFür eine neue Aufnahme jetzt: " + (f"„{s.event.subject}“" if s.event else "ohne Termin")
          + (f" – {s.message}" if s.message else ""))
    return 0 if view.ok else 1


def cmd_devices(args: argparse.Namespace) -> int:
    from callrec.audio.devices import describe
    from callrec.audio.wasapi import WasapiBackend

    cfg = load_config()
    with WasapiBackend(cfg.detection.teams_processes) as b:
        print("Mikrofone (WASAPI):")
        for d in b.capture_devices():
            print(f"  [{d.id}] {describe(d)}")
        print("Ausgabegeräte (Loopback):")
        for d in b.loopback_devices():
            print(f"  [{d.id}] {describe(d)}")
        mic, loop = b.resolve_devices(cfg.audio.mic_device, cfg.audio.loopback_device)
        print(f"\nAktuelle Auswahl:\n  Mikrofon:   {describe(mic)}\n  Gegenseite: {describe(loop)}")
    return 0


def cmd_perf(args: argparse.Namespace) -> int:
    from callrec import perf

    return perf.main(max(5.0, float(args.seconds)), bool(args.json))


def cmd_audio_status(args: argparse.Namespace) -> int:
    """What the running app holds and does with the audio devices (from its status file), optionally
    with a live, read-only listing of the endpoints and sessions."""
    from callrec import audiodiag
    from callrec.detection import remembered_endpoints
    from callrec.housekeeping import status_file

    if getattr(args, "forget_endpoints", False):
        remembered_endpoints().forget_all()
        print("Gemerkte Teams-Geräte vergessen (die Erkennung fragt wieder nur das Kommunikationsgerät ab).")
    p = status_file()
    st: dict[str, Any] | None
    try:
        st = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        st = None
    live = None
    if args.live:
        try:
            names = list(load_config().detection.teams_processes)
        except Exception:  # noqa: BLE001 - a broken config.toml must not hide the device listing
            names = ["ms-teams.exe", "Teams.exe"]
        live = audiodiag.live_listing(process_names=names)
    if args.json:
        print(json.dumps({"status": st, "listing": live}, ensure_ascii=False, indent=2))
        return 0
    if st is None:
        print(f"Kein Status der laufenden App gefunden ({p}). Läuft CallRecorder? Er wird alle 30 s geschrieben.")
    else:
        try:
            import time as _t

            age = _t.time() - p.stat().st_mtime
            if age > 120:
                print(f"Hinweis: Der Status ist {int(age)} s alt – die App läuft vermutlich nicht mehr.\n")
        except OSError:
            pass
        print("\n".join(audiodiag.status_lines(st)))
    remembered = remembered_endpoints().load()
    print("\nGemerkte Teams-Geräte (werden zusätzlich abgefragt): " +
          (", ".join(f"{r.get('name') or r.get('id')} (zuletzt {r.get('seen_at', '')[:16]})" for r in remembered)
           or "keine"))
    if live is not None:
        print()
        print("\n".join(audiodiag.listing_lines(live)))
    elif sys.platform == "win32":
        print("\nLive-Liste der Geräte und Sitzungen: callrec audio-status --live")
    return 0


def cmd_record(args: argparse.Namespace) -> int:
    """Console recording (useful for a first test on Windows)."""
    from callrec.audio.wasapi import WasapiBackend
    from callrec.calendar.service import Suggestion
    from callrec.consent import ConsentError, cli_confirm
    from callrec.controller import Controller, StartDecision
    from callrec.factory import build_calendar_service, build_pipeline
    from callrec.jobs import ProcessingQueue
    from callrec.people import parse_participants_text
    from callrec.ui.app import MeProvider

    cfg = load_config()
    calendar = build_calendar_service(cfg)

    class ConsoleUi:
        def ask_start(self, suggestion: Suggestion, me):  # type: ignore[no-untyped-def]
            title = args.title or (suggestion.event.subject if suggestion.event else "") or input("Titel: ").strip() or "Anruf"
            people = parse_participants_text(args.participants) if args.participants else suggestion.participants
            if suggestion.message:
                print(suggestion.message)
            try:
                from callrec.consent import active_summary_provider, cli_start
                from callrec.ui.startflow import consent_mode

                tty = sys.stdin is not None and sys.stdin.isatty()
                # mode "ask": one question "Aufnehmen? [j/N]" with the reminder; "confirm": typed "ja"
                ask = cli_start if consent_mode(cfg) == "ask" else cli_confirm
                consent = ask(input, print, me.display, people, interactive=tty,
                              summary_provider=active_summary_provider(cfg.summary))
            except ConsentError as exc:
                print(exc)
                return None
            return StartDecision(title, people, suggestion.event, consent)

        def ask_record_prompt(self, prompt):  # type: ignore[no-untyped-def]
            return False

        def notify(self, title: str, message: str) -> None:
            _say(f"[{title}] {message}")

        def set_recording_state(self, recording: bool, title: str) -> None:
            pass

        def set_status(self, text: str) -> None:
            status(text)

        def open_review(self, rec) -> None:  # type: ignore[no-untyped-def]
            print(f'Sprecher zuordnen: callrec speakers "{rec.folder}"')

    from callrec.console import default_status

    def status(text: str) -> None:
        if text:
            default_status().update(text)
        else:
            default_status().finish()

    queue = ProcessingQueue(lambda: build_pipeline(cfg), status=status)
    ctl = Controller(cfg, ConsoleUi(), lambda: WasapiBackend(cfg.detection.teams_processes), calendar, queue, MeProvider(cfg))
    suggestion = calendar.suggest_from_ics(Path(args.ics)) if args.ics else (Suggestion(None) if args.no_calendar else None)
    if not ctl.start(suggestion):
        return 1
    try:
        input("Aufnahme läuft. Enter drücken zum Beenden ...")
    except (KeyboardInterrupt, EOFError):
        pass
    if args.no_process:
        def no_processing(*_a: Any, **_k: Any) -> None:
            return None

        ctl.process = no_processing  # type: ignore[method-assign]
    rec = ctl.stop()
    if rec is not None and not args.no_process:
        queue.stop()
        queue.join()
    return 0


_DOWNLOADS: set[Any] = set()  # running download workers (killed when the tray app exits)


def cancel_model_downloads() -> int:
    """Stop model downloads started with :func:`run_whisper_download` (app exit)."""
    procs = list(_DOWNLOADS)
    for proc in procs:
        try:
            proc.kill()
        except OSError:
            pass
    return len(procs)


def run_whisper_download(model: str, download_root: Path, out: Callable[[str], None] = print,
                         command_prefix: Sequence[str] | None = None, status: Any = None) -> int:
    """Download a Whisper model in a child process with progress; Ctrl+C stops it.

    Returns 0 only if the worker verified the complete model afterwards (``DOWNLOADED`` line).
    """
    import subprocess

    from callrec.asr.download import DownloadDisplay
    from callrec.asr.transcriber import console_python
    from callrec.console import ConsoleStatus

    status = status or ConsoleStatus()
    cmd = [*(command_prefix or [console_python(), "-m", "callrec.asr.worker"]),
           "--download-only", "--model", model, "--download-root", str(download_root)]
    from callrec import children

    env = children.child_env("download", dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1"))
    from callrec.asr.transcriber import CREATE_NO_WINDOW

    # no console window flashing up when started from the main window (pythonw.exe)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", env=env,  # noqa: S603
                            creationflags=CREATE_NO_WINDOW if sys.platform == "win32" else 0)
    assert proc.stdout is not None
    _DOWNLOADS.add(proc)
    children.ACTIVE.add(proc, "download", cmd)
    display = DownloadDisplay()
    failure = ""
    try:
        for line in proc.stdout:
            parts = line.split()
            if parts[:2] == ["STAGE", "download"]:
                status.message("Download läuft (Abbrechen mit Strg+C; ein erneuter Aufruf setzt fort) ...")
            elif parts[:1] == ["FAILED"]:
                failure = line.strip()[len("FAILED"):].strip()
            elif parts[:1] in (["DOWNLOAD"], ["DOWNLOADDISK"], ["DOWNLOADED"]):
                text = display.feed(parts)
                if text and parts[0] != "DOWNLOADED":
                    status.update(text)
        rc = proc.wait()
    except KeyboardInterrupt:
        proc.kill()
        proc.wait()
        status.message("Download abgebrochen. Erneut starten mit: callrec models --whisper")
        return 130
    finally:
        _DOWNLOADS.discard(proc)
        children.ACTIVE.remove(proc)
    status.finish()
    if rc == 0 and display.final:
        out(display.final)
        return 0
    if failure:
        out(f"FEHLER: {failure}")
    return rc or 3


def _whisper_root() -> Path:
    return paths.models_dir() / "whisper"


def _selected_whisper_model(cfg: Any) -> tuple[str, str]:
    from callrec.asr.gpu import gpu_status, plan_asr

    usable = gpu_status().usable if cfg.transcription.device == "auto" else None
    plan = plan_asr(cfg.transcription, usable)
    return plan.model_for(plan.devices[0]), plan.note


def cmd_models(args: argparse.Namespace) -> int:
    from callrec.asr.download import fmt_bytes
    from callrec.asr.modelcache import find_model, installed_models, remove_model

    cfg = load_config()
    root = _whisper_root()
    if args.action == "list":
        models = installed_models(root)
        current, _note = _selected_whisper_model(cfg)
        if not models:
            print(f"Keine Whisper-Modelle in {root}.")
        for m in models:
            print(("* " if current in (m.name, m.repo) else "  ") + m.describe())
        if models:
            print(f"\nGesamt: {fmt_bytes(sum(m.size for m in models))} in {root}")
            print(f"* = wird verwendet ({current}). Entfernen: callrec models remove <Name>")
        return 0
    if args.action == "remove":
        if not args.name:
            raise SystemExit("Bitte den Modellnamen angeben (siehe: callrec models list)")
        found = find_model(root, args.name)
        if found is None:
            print(f"Modell {args.name!r} ist nicht installiert (callrec models list).")
            return 1
        m = found
        current, _note = _selected_whisper_model(cfg)
        if current in (m.name, m.repo):
            print(f"Achtung: {m.name} ist das Modell, das die Transkription verwendet - es wird bei der nächsten "
                  "Transkription erneut heruntergeladen.")
        if not args.yes and input(f"{m.name} ({fmt_bytes(m.size)}) löschen? (ja/nein) ").strip().lower() != "ja":
            print("Abgebrochen.")
            return 1
        try:
            freed = remove_model(m, root)
        except OSError as exc:
            print(f"Löschen fehlgeschlagen (wird das Modell gerade verwendet?): {exc}")
            return 1
        print(f"Gelöscht: {m.name}, {fmt_bytes(freed)} frei.")
        return 0

    from callrec.speakers.modelstore import SEGMENTATION, embedding_model, ensure_model

    print("Lade Diarisierungsmodelle ...")
    print(" ", ensure_model(SEGMENTATION, paths.models_dir()))
    print(" ", ensure_model(embedding_model(cfg.diarization.embedding_model), paths.models_dir()))
    if args.whisper:
        model = args.model or args.name
        if not model:
            model, note = _selected_whisper_model(cfg)
            if note:
                print(note)
        print(f"Lade Whisper-Modell {model} (je nach Modell 1,5-3 GB) ...")
        rc = run_whisper_download(model, root)
        if rc != 0:
            if rc != 130:
                print(f"Download fehlgeschlagen (Exit-Code {rc}) - das Modell ist NICHT vollständig. "
                      "Erneut versuchen: callrec models --whisper; Details: callrec -v models --whisper")
            return rc
        got = find_model(root, model)
        if got is not None and not got.complete:
            print(f"FEHLER: Modell {model} ist nicht vollständig im Modellordner.")
            return 3
    print("Fertig.")
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    """Measure the transcription speed on this PC and store the fastest layout (see callrec.asr.benchmark)."""
    from callrec.asr.benchmark import load_result, measure_now, report_lines, run_benchmark
    from callrec.console import default_status

    cfg = load_config()
    if args.show:
        from callrec.asr.benchmark import engine_report_lines

        last = load_result()
        print("\n".join(report_lines(last)) if last and last.get("runs") else
              "Noch keine Messung auf diesem PC (callrec benchmark).")
        if last and isinstance(last.get("engines"), dict):
            print("\n".join(engine_report_lines(last["engines"])))
        return 0
    if args.engines:
        return _benchmark_engines(cfg, args)
    print("Messung der Transkriptionsgeschwindigkeit – dauert einige Minuten, der Prozessor ist dabei voll "
          "ausgelastet. Bitte währenddessen nicht aufnehmen.")

    def progress(f: float, msg: str) -> None:
        default_status().update(f"Messung: {msg}" if f < 0 else f"Messung {int(f * 100)} %" + (f" ({msg})" if msg else ""))

    try:
        if args.folder or args.seconds:
            from callrec.factory import diarize_timer

            res = run_benchmark(cfg, Path(args.folder) if args.folder else None, float(args.seconds or 90), progress,
                                diarize=diarize_timer(cfg) if cfg.diarization.enabled and not args.no_diarization else None)
        else:
            res = measure_now(cfg, progress)
    except (FileNotFoundError, RuntimeError) as exc:
        default_status().finish()
        print(f"Messung nicht möglich: {exc}")
        return 1
    default_status().finish()
    print("\n".join(report_lines(res)))
    print("Gespeichert – bei automatischen Einstellungen nutzt CallRecorder ab jetzt diese Werte.")
    return 0


def cmd_asr(args: argparse.Namespace) -> int:
    """0.5: the Transcribe 2 Nano experiment - status | install | selftest | remove (see callrec.asr.nano)."""
    from callrec.asr import nano
    from callrec.console import default_status

    cfg = load_config()

    def progress(f: float | None, msg: str) -> None:
        default_status().update(msg if f is None else f"{msg} ({int(f * 100)} %)")

    def confirm(question: str) -> bool:
        if args.yes:
            return True
        if sys.stdin is None or not sys.stdin.isatty():
            print("Bitte in einem Konsolenfenster bestätigen oder --yes angeben.")
            return False
        return input(f"{question} [ja/nein]: ").strip().lower() in ("ja", "j", "yes", "y")

    if args.action == "status":
        st = nano.status()
        print(f"Transcribe 2 Nano (Versuch): {st.text}")
        for line in nano.selftest_lines(st.selftest):
            print(f"  {line}")
        print(f"Eingestellte Erkennung: {cfg.transcription.engine}")
        if st.state == "absent":
            print("Einrichten: callrec asr install nano")
        return 0
    if args.action == "install":
        print(nano.plan_text())
        if not confirm("Jetzt einrichten?"):
            return 1
        try:
            nano.installer_for(cfg, progress).run()
        except (nano.NanoError, OSError, RuntimeError, ValueError) as exc:
            default_status().finish()
            print(f"Nicht eingerichtet: {exc}")
            print("Der vorherige Stand wurde wiederhergestellt.")
            return 1
        default_status().finish()
        print("\n".join(nano.selftest_lines(nano.load_state().get("selftest") or {})))
        print("Eingerichtet. Auswählen: Einstellungen → Transkription → Erkennung, einzelne Aufnahme: "
              "callrec retranscribe ORDNER --engine nano; Vergleich: callrec benchmark --engines")
        return 0
    if args.action == "selftest":
        try:
            res = nano.rerun_selftest(nano.installer_for(cfg, progress))
        except nano.NanoError as exc:
            default_status().finish()
            print(exc)
            return 1
        default_status().finish()
        print("\n".join(nano.selftest_lines(res)))
        return 0 if res.get("ok") else 1
    # remove
    why = nano.busy_reason()
    if why:
        print(why)
        return 1
    if not confirm("Versuch Transcribe 2 Nano entfernen (Pakete und Modell)?"):
        return 1
    try:
        done = nano.remove(progress=progress)
    except nano.NanoError as exc:
        default_status().finish()
        print(exc)
        return 1
    default_status().finish()
    if nano.reset_engine_setting():
        done.append("Erkennung in den Einstellungen wieder auf Whisper gestellt.")
    print("\n".join(done))
    return 0


def _benchmark_engines(cfg: Any, args: argparse.Namespace) -> int:
    """``callrec benchmark --engines``: Whisper and Transcribe 2 Nano on excerpts of the own recordings."""
    from callrec.asr.benchmark import difference_lines, engine_report_lines, run_engine_comparison
    from callrec.console import default_status

    print("Vergleich Whisper / Transcribe 2 Nano auf Ausschnitten eigener Aufnahmen – dauert einige Minuten, der "
          "Prozessor ist dabei voll ausgelastet. Die Texte werden nur hier angezeigt und nirgends gespeichert.")

    def progress(f: float, msg: str) -> None:
        default_status().update(f"Vergleich: {msg}" if f < 0 else f"Vergleich {int(f * 100)} %" + (f" ({msg})" if msg else ""))

    folders = [Path(f) for f in (args.folder.split(";") if args.folder else [])] or None
    try:
        res = run_engine_comparison(cfg, folders, float(args.seconds or 60), progress)
    except (FileNotFoundError, RuntimeError) as exc:
        default_status().finish()
        print(f"Vergleich nicht möglich: {exc}")
        return 1
    default_status().finish()
    print("\n".join(engine_report_lines(res)))
    if args.show_differences:
        print("Unterschiede (nur hier angezeigt):")
        print("\n".join(difference_lines(res)) or "  keine")
    else:
        print("Unterschiede Wort für Wort: callrec benchmark --engines --show-differences")
    return 0


def cmd_gpu(args: argparse.Namespace) -> int:
    """Show (and with --recheck re-test) whether an NVIDIA GPU is usable, and what transcription will use."""
    from callrec.asr.gpu import describe_effective, gpu_status

    cfg = load_config()
    status = gpu_status(force=args.recheck)
    print(status.describe() + (f" – geprüft {status.checked_at}" if status.checked_at else ""))
    print(describe_effective(cfg.transcription, status))
    return 0


def cmd_anthropic(args: argparse.Namespace) -> int:
    """Claude (Anthropic API) as summary provider: key, opt-in, connection test."""
    import getpass

    from callrec import apikey
    from callrec.config import save_config
    from callrec.llm_anthropic import ANTHROPIC_SETTINGS_WARNING, AnthropicError

    if args.action == "set-key":
        if sys.stdin is not None and sys.stdin.isatty():
            key = getpass.getpass("Anthropic-API-Schlüssel (Eingabe unsichtbar): ")
        else:
            key = sys.stdin.readline() if sys.stdin is not None else ""
        try:
            apikey.store_key(key)
        except apikey.ApiKeyError as exc:
            print(exc)
            return 1
        print(f"Schlüssel gespeichert ({apikey.mask(key.strip())}) in {apikey.key_file()} (Windows-DPAPI-verschlüsselt).")
        return 0
    if args.action == "delete-key":
        print("Schlüssel gelöscht." if apikey.delete_key() else "Kein gespeicherter Schlüssel vorhanden.")
        return 0
    base = load_config(preset="")
    if args.action == "status":
        key, source = apikey.load_key()
        s = base.summary
        print(f"Anbieter: {s.provider}" + (" (Claude über die Anthropic-API)" if s.provider == "anthropic" else ""))
        print(f"Übertragung an Anthropic bestätigt: {'ja' if s.anthropic_transcripts_leave_this_computer_confirmed else 'nein'}")
        print(f"Modell: {s.anthropic_model}, Denktiefe (effort): {s.anthropic_effort or '-'}")
        print(f"API-Schlüssel: {apikey.mask(key) + ' – ' + source if key else 'nicht hinterlegt'}")
        return 0
    if args.action == "enable":
        print(ANTHROPIC_SETTINGS_WARNING)
        if sys.stdin is None or not sys.stdin.isatty():
            print("Die Bestätigung muss in einem Konsolenfenster eingetippt werden.")
            return 1
        if input("Bitte 'ja' eingeben, um Claude (Anthropic) zu aktivieren: ").strip().lower() != "ja":
            print("Abgebrochen - nichts geändert.")
            return 1
        base.summary.provider = "anthropic"
        base.summary.anthropic_transcripts_leave_this_computer_confirmed = True
        if args.model:
            base.summary.anthropic_model = args.model
        save_config(base)
        print(f"Aktiviert (Modell {base.summary.anthropic_model}). Gilt für neue Aufnahmen; die Einwilligungsabfrage "
              "nennt jetzt die Übertragung an Anthropic.")
        if not apikey.load_key()[0]:
            print("Noch kein API-Schlüssel: callrec anthropic set-key")
        return 0
    if args.action == "disable":
        base.summary.provider = "ollama" if base.summary.provider == "anthropic" else base.summary.provider
        base.summary.anthropic_transcripts_leave_this_computer_confirmed = False
        save_config(base)
        print(f"Claude (Anthropic) deaktiviert. Anbieter jetzt: {base.summary.provider}.")
        return 0
    if args.action == "test":
        from callrec.llm import make_provider

        cfg = base.summary
        cfg.provider, cfg.anthropic_transcripts_leave_this_computer_confirmed = "anthropic", True  # test only, not saved
        if args.model:
            cfg.anthropic_model = args.model
        try:
            print(make_provider(cfg).test_connection())  # type: ignore[attr-defined]
        except AnthropicError as exc:
            print(exc)
            return 1
        return 0
    return 2


def cmd_list(args: argparse.Namespace) -> int:
    from callrec.library import RecordingIndex, info_lines

    cfg = load_config()
    for info in RecordingIndex(cfg.recordings_path()).scan():  # same data as the main window's list
        print(info_lines(info))
    return 0


def cmd_retention(args: argparse.Namespace, out: Callable[[str], None] = print) -> int:
    """``callrec retention status|run|pin <Ordner>|unpin <Ordner>``."""
    from datetime import datetime

    from callrec import retention
    from callrec.config import load_config

    cfg = load_config()
    root = cfg.recordings_path()
    if args.action in ("pin", "unpin"):
        if not args.folder:
            out("Bitte den Aufnahmeordner angeben.")
            return 2
        try:
            rec = retention.resolve_folder(root, args.folder)
        except retention.RetentionError as exc:
            out(str(exc))
            return 1
        retention.set_pinned(rec, args.action == "pin")
        out(f"{rec.folder.name}: " + ("Behalten – wird nie automatisch gelöscht." if args.action == "pin"
                                      else "wird wieder automatisch gelöscht, sobald sie alt genug ist."))
        return 0
    now = datetime.now().astimezone()
    rt = cfg.retention
    if args.action == "status":
        plan = retention.plan(root, cfg, now)
        out(f"Automatisches Löschen: {'an' if rt.enabled else 'aus'} – nach {rt.max_age_days} Tagen "
            f"{retention.SCOPE_TEXT.get(rt.scope, rt.scope)}, {'endgültig' if rt.delete_mode == 'permanent' else 'Papierkorb'}.")
        for title, items in (("Beim nächsten Lauf", plan.removable), ("Zurückgehalten", plan.waiting),
                             ("Demnächst", plan.upcoming)):
            for i in items:
                out(f"  {title}: {i.id} – {i.when_text(now)}" + (f" ({i.warning})" if i.warning else ""))
        if plan.blocked:
            out(f"Rückfrage nötig: {plan.blocked_text} („callrec retention run --yes“ löscht wie eingestellt.)")
        return 0
    from callrec.ui.app import acquire_single_instance

    if not acquire_single_instance():
        out("CallRecorder läuft – dort wird automatisch gelöscht (beim Start und täglich).")
        return 1
    res = retention.run(root, cfg, lambda rec, scope, mode: retention.remove(
        rec, root, scope, mode, by="cli", reason=f"älter als {rt.max_age_days} Tage"), now=now, confirmed=args.yes)
    if res.blocked:
        out(f"Nichts gelöscht: {res.blocked_text}" + ("" if res.blocked == "future" else
                                                     " Mit --yes wie eingestellt löschen."))
        return 1
    for rid in res.removed:
        out(f"Gelöscht: {rid}")
    for rid, err in res.failed:
        out(f"Fehlgeschlagen: {rid}: {err}")
    out(f"{len(res.removed)} Aufnahme(n) gelöscht.")
    return 0 if not res.failed else 1


def cmd_config(args: argparse.Namespace) -> int:
    from callrec.userfiles import ensure_user_files

    path = write_default_config()
    print(path)
    if args.action == "files":
        for f in ensure_user_files():
            print(f)
        print(paths.presets_dir())
    if args.action == "check":
        cfg = load_config()
        for w in cfg.warnings:
            print("Warnung:", w)
        print("Konfiguration ist gültig.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="callrec", description="Lokaler Gesprächsrekorder mit Transkript und Zusammenfassung")
    p.add_argument("--version", action="version", version=_version_string())
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    t = sub.add_parser("tray", help="Tray-Anwendung starten (Standard)")
    t.add_argument("--minimized", action="store_true", help="nur im Infobereich starten (Autostart mit Windows)")
    t.add_argument("--ui", choices=("web", "classic"), help="Oberfläche wählen und in config.toml merken: "
                   "web = neue Oberfläche (Vorschau), classic = klassisches Fenster")
    t.add_argument("--once", action="store_true", help="mit --ui: nur für diesen Start, nicht merken")

    r = sub.add_parser("record", help="Aufnahme in der Konsole (Test)")
    r.add_argument("--title")
    r.add_argument("--participants", help='z.B. "Anna Beispiel <anna@firma.de>; Bernd"')
    r.add_argument("--ics", help="Einladung als .ics")
    r.add_argument("--no-calendar", action="store_true")
    r.add_argument("--no-process", action="store_true")
    r.set_defaults(func=cmd_record)

    pr = sub.add_parser("process", help="Aufnahme (erneut) verarbeiten")
    pr.add_argument("folder")
    pr.add_argument("--steps", type=_steps, default=set(STEPS),
                    help=f"Kommagetrennt aus {','.join(STEPS)} oder Preset: {', '.join(PRESETS)}")
    pr.add_argument("--model")
    pr.add_argument("--device", choices=["auto", "cuda", "cpu"])
    pr.add_argument("--language", help="Sprache für diese Verarbeitung: de, en … oder auto (neu erkennen)")
    pr.add_argument("--preset", help="Preset für diese Verarbeitung (überschreibt general.preset)")
    pr.add_argument("--profile", choices=["schnell", "ausgewogen", "genau"],
                    help="Tempo/Genauigkeit der Transkription für diese Verarbeitung")
    pr.add_argument("--engine", choices=["whisper", "nano"],
                    help="Erkennung für diese Verarbeitung (nano = Versuch Transcribe 2 Nano)")
    pr.set_defaults(func=cmd_process)

    pr.add_argument("--confirm-anthropic", action="store_true", help=argparse.SUPPRESS)
    for name, preset, helptext in (
        ("summarize", "resummarize", "Zusammenfassung neu erstellen"),
        ("retranscribe", "retranscribe", "Neu transkribieren"),
        ("repair", "finalize", "Unterbrochene Aufnahme reparieren/abschließen"),
    ):
        sp = sub.add_parser(name, help=helptext)
        sp.add_argument("folder")
        sp.add_argument("--preset")
        sp.add_argument("--confirm-anthropic", action="store_true",
                        help="ältere Aufnahme: Zustimmung zur Übertragung an Anthropic nachträglich bestätigen")
        if name == "retranscribe":
            sp.add_argument("--language", help="Sprache für diese Neu-Transkription: de, en … oder auto (neu erkennen)")
            sp.add_argument("--profile", choices=["schnell", "ausgewogen", "genau"],
                            help="Tempo/Genauigkeit für diese Neu-Transkription")
            sp.add_argument("--engine", choices=["whisper", "nano"],
                            help="Erkennung für diese Neu-Transkription (nano = Versuch Transcribe 2 Nano, als "
                                 "neue Version)")
        sp.set_defaults(func=cmd_process, steps=_steps(preset), model=None, device=None)
        if name != "retranscribe":
            sp.set_defaults(language=None, profile=None, engine=None)

    s = sub.add_parser("speakers", help="Sprecher einer Aufnahme anzeigen; „report“: Auswertung, warum nachgefragt "
                                        "wurde; „rebind“: Termine eines Zeitraums neu zuordnen")
    s.add_argument("folder", help="Aufnahmeordner, oder report / rebind")
    s.add_argument("--explain", action="store_true", help="je Stimme: Kandidaten, Werte, entscheidende Regel")
    s.add_argument("--last", default=50, type=int, help="report: so viele letzte Aufnahmen (0 = alle)")
    s.add_argument("--names", action="store_true", help="report: Namen einschließen (sonst Person 1, Person 2 ...)")
    s.add_argument("--out", help="report: Zieldatei (Standard: %%LOCALAPPDATA%%\\CallRecorder\\diagnostics)")
    s.add_argument("--from", dest="date_from", help="rebind: erster Tag (JJJJ-MM-TT)")
    s.add_argument("--to", dest="date_to", help="rebind: letzter Tag (JJJJ-MM-TT)")
    s.add_argument("--apply", action="store_true", help="rebind: übernehmen (sonst nur Vorschau)")
    s.set_defaults(func=cmd_speakers)

    ri = sub.add_parser("reidentify", help="Sprecher neu erkennen (aktuelle Regeln; eigene Zuordnungen bleiben)")
    ri.add_argument("folders", nargs="*")
    ri.add_argument("--all", action="store_true", help="alle Aufnahmen mit Sprecherdaten")
    ri.set_defaults(func=cmd_reidentify)

    dg = sub.add_parser("diagnostics", help="Anonymisierte Diagnose der Sprechererkennung einer Aufnahme exportieren")
    dg.add_argument("folder")
    dg.add_argument("--names", action="store_true", help="Namen einschließen (sonst Person 1, Person 2 ...)")
    dg.add_argument("--out", help="Zieldatei (Standard: %%LOCALAPPDATA%%\\CallRecorder\\diagnostics)")
    dg.set_defaults(func=cmd_diagnostics)

    a = sub.add_parser("assign", help='Sprecher zuordnen: S1="Anna Beispiel"')
    a.add_argument("folder")
    a.add_argument("assignments", nargs="+")
    a.add_argument("--no-profile", action="store_true", help="kein Stimmprofil speichern")
    a.add_argument("--resummarize", action="store_true")
    a.set_defaults(func=cmd_assign)

    rv = sub.add_parser("review", help="Sprecher-Zuordnungsdialog öffnen")
    rv.add_argument("folder")
    rv.set_defaults(func=cmd_review)

    pf = sub.add_parser("profiles", help="Stimmprofile anzeigen/löschen")
    pf.add_argument("action", choices=["list", "show", "stats", "reset", "rebuild", "never", "always", "normal",
                                       "repair", "restore", "delete", "delete-all"])
    pf.add_argument("key", nargs="?")
    pf.add_argument("--yes", action="store_true")
    pf.set_defaults(func=cmd_profiles)

    pi = sub.add_parser("postinstall", help="Nach Installation/Update: Verknüpfung, Autostart, GPU, Versionsstand")
    pi.set_defaults(func=cmd_postinstall)

    up = sub.add_parser("update", help="Updates: check | install | restore (vorherige Version)")
    up.add_argument("action", choices=["check", "install", "restore"])
    up.set_defaults(func=cmd_update)

    rc = sub.add_parser("recheck", help="Sprecherzuordnung neu prüfen (nur automatische, nach Teilnehmenden)")
    rc.add_argument("folder")
    rc.add_argument("--yes", action="store_true")
    rc.add_argument("--reset-foreign", action="store_true", help="frühere Zuordnungen zu Nicht-Teilnehmenden zurücksetzen")
    rc.set_defaults(func=cmd_recheck)

    ho = sub.add_parser("handoff", help="Zusammenfassung (nur diese!) an SharePoint übergeben")
    ho.add_argument("folder")
    ho.add_argument("--yes", action="store_true", help="ohne Rückfrage")
    ho.set_defaults(func=cmd_handoff)

    lm = sub.add_parser("llm", help="KI-Modelle für die Zusammenfassung: models | version | pull [Modell]")
    lm.add_argument("action", choices=["models", "version", "pull"])
    lm.add_argument("model", nargs="?")
    lm.set_defaults(func=cmd_llm)

    ps = sub.add_parser("preset", help="Presets: list | save <Name> | show <Name>")
    ps.add_argument("action", choices=["list", "save", "show"])
    ps.add_argument("name", nargs="?")
    ps.set_defaults(func=cmd_preset)

    vs = sub.add_parser("versions", help="Transkript-/Zusammenfassungs-Versionen einer Aufnahme")
    vs.add_argument("folder")
    vs.set_defaults(func=cmd_versions)

    pv = sub.add_parser("purge-voiceprints", help="Stimm-Embeddings in Aufnahmeordnern löschen")
    pv.add_argument("folder", nargs="?")
    pv.add_argument("--all", action="store_true")
    pv.set_defaults(func=cmd_purge_voiceprints)

    for name in ("login", "logout", "whoami"):
        lp = sub.add_parser(name, help={"login": "Bei Microsoft anmelden", "logout": "Abmelden", "whoami": "Anmeldestatus"}[name])
        lp.set_defaults(func=cmd_login, action=name)

    ev = sub.add_parser("event", help="Zeigt, welcher Termin jetzt gewählt würde")
    ev.add_argument("--ics")
    ev.add_argument("--debug", action="store_true",
                    help="Kalender-Diagnose: Anmeldestatus, Token-Ablauf (ohne Geheimnisse), letzter Abruf und "
                         "Fehler, verwendeter Tag, Zahl der Termine")
    ev.set_defaults(func=cmd_event)

    sub.add_parser("devices", help="Audiogeräte anzeigen (initialisiert PortAudio = volle Geräteprüfung)").set_defaults(
        func=cmd_devices)
    pf2 = sub.add_parser("perf", help="CPU-Last messen (während eines Calls): CallRecorder-Prozesse, Arbeitsprozesse, "
                         "WebView2, größte andere Prozesse, Ergebnis in einem Satz")
    pf2.add_argument("--seconds", type=float, default=60.0, help="Messdauer in Sekunden (Standard 60)")
    pf2.add_argument("--json", action="store_true", help="Ergebnis als JSON")
    pf2.set_defaults(func=cmd_perf)
    au = sub.add_parser("audio-status", help="Was CallRecorder an Audiogeräten hält und abfragt (Diagnose)")
    au.add_argument("--live", action="store_true", help="zusätzlich Geräte und Audio-Sitzungen jetzt auflisten (nur lesend)")
    au.add_argument("--json", action="store_true", help="Ausgabe als JSON")
    au.add_argument("--forget-endpoints", action="store_true", help="gemerkte Teams-Geräte vergessen")
    au.set_defaults(func=cmd_audio_status)

    m = sub.add_parser("models", help="Modelle laden (download), installierte Whisper-Modelle anzeigen (list) "
                       "oder löschen (remove <Name>)")
    m.add_argument("action", choices=["download", "list", "remove"], nargs="?", default="download")
    m.add_argument("name", nargs="?", help="Whisper-Modell für remove (bzw. download --whisper)")
    m.add_argument("--whisper", action="store_true", help="auch das Whisper-Modell laden")
    m.add_argument("--model", help="Whisper-Modell (Standard: das für diesen Rechner gewählte)")
    m.add_argument("--yes", action="store_true", help="ohne Rückfrage löschen")
    m.set_defaults(func=cmd_models)

    bm = sub.add_parser("benchmark", help="Transkriptionsgeschwindigkeit dieses PCs messen (Profile, Threads, "
                                          "Sprechertrennung) und die schnellste Einstellung übernehmen")
    bm.add_argument("--folder", help="Aufnahme für den Ausschnitt (Standard: die neueste)")
    bm.add_argument("--seconds", type=float, help="Länge des Ausschnitts in Sekunden (Standard 90)")
    bm.add_argument("--no-diarization", action="store_true", help="Sprechertrennung nicht messen")
    bm.add_argument("--show", action="store_true", help="nur die letzte Messung anzeigen")
    bm.add_argument("--engines", action="store_true",
                    help="Whisper und Transcribe 2 Nano (Versuch) auf Ausschnitten eigener Aufnahmen vergleichen")
    bm.add_argument("--show-differences", action="store_true",
                    help="mit --engines: die abweichenden Stellen nebeneinander zeigen (nur in der Konsole)")
    bm.set_defaults(func=cmd_benchmark)
    asr = sub.add_parser("asr", help="Versuch Transcribe 2 Nano: status | install | selftest | remove")
    asr.add_argument("action", choices=["status", "install", "selftest", "remove"])
    asr.add_argument("engine", choices=["nano"], nargs="?", default="nano")
    asr.add_argument("--yes", action="store_true", help="ohne Rückfrage")
    asr.set_defaults(func=cmd_asr)
    gp = sub.add_parser("gpu", help="Ist eine NVIDIA-GPU nutzbar? Effektives Gerät/Modell anzeigen")
    gp.add_argument("--recheck", action="store_true", help="erneut prüfen (sonst gespeichertes Ergebnis)")
    gp.set_defaults(func=cmd_gpu)

    an = sub.add_parser("anthropic", help="Claude (Anthropic-API) für die Zusammenfassung: "
                        "set-key | delete-key | status | test | enable | disable")
    an.add_argument("action", choices=["set-key", "delete-key", "status", "test", "enable", "disable"])
    an.add_argument("--model", help=f"Claude-Modell (Standard {'claude-opus-5-5'})")
    an.set_defaults(func=cmd_anthropic)

    sub.add_parser("list", help="Aufnahmen auflisten").set_defaults(func=cmd_list)

    rt = sub.add_parser("retention", help="Automatisches Löschen alter Aufnahmen: Stand, Lauf, Behalten")
    rt.add_argument("action", choices=["status", "run", "pin", "unpin"])
    rt.add_argument("folder", nargs="?", help="Aufnahmeordner (bei pin/unpin)")
    rt.add_argument("--yes", action="store_true", help="bei run: auch bei der Rückfrage (erste Aktivierung, "
                    "ungewöhnlich viele) wie eingestellt löschen")
    rt.set_defaults(func=cmd_retention)

    c = sub.add_parser("config", help="Pfad der Konfigurationsdatei / Prüfung")
    c.add_argument("action", choices=["path", "check", "files"], nargs="?", default="path")
    c.set_defaults(func=cmd_config)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd in (None, "tray"):
        return main_tray(minimized=bool(getattr(args, "minimized", False)), ui=getattr(args, "ui", None),
                         once=bool(getattr(args, "once", False)))
    from callrec.logging_setup import setup_logging

    setup_logging(logging.DEBUG if args.verbose else logging.INFO, console=args.verbose)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"Konfigurationsfehler: {exc}", file=sys.stderr)
        return 2


def main_tray(minimized: bool = False, ui: str | None = None, once: bool = False) -> int:
    from callrec.ui.app import run_tray_app

    frontend = {"web": "web", "classic": "tk"}.get(ui or "")
    if frontend == "web":
        from callrec.ui.webapp import clear_start_marker

        clear_start_marker()  # an explicit choice: try the new interface again after a failed start
    if frontend and not once:
        try:
            set_frontend(frontend)
        except (OSError, ConfigError) as exc:
            print(f"Oberfläche nicht gespeichert: {exc}", file=sys.stderr)
    return run_tray_app(start_minimized=minimized, frontend=frontend)


def set_frontend(frontend: str) -> None:
    """Remember the interface in config.toml (``[ui] frontend``), keeping everything else."""
    from callrec.config import load_config, save_config

    cfg = load_config(preset="")
    if cfg.ui.frontend != frontend:
        cfg.ui.frontend = frontend
        save_config(cfg)

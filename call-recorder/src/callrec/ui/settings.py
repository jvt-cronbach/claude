"""Tabbed settings dialog (all tuning options, presets, LLM model management, SharePoint)."""

from __future__ import annotations

import copy
import functools
import logging
import queue
import threading
import tkinter as tk
from collections.abc import Callable
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any

from callrec import paths
from callrec.config import (
    GRAPH_FILE_SCOPES,
    TIMESTAMP_FORMATS,
    Config,
    ConfigError,
    config_from_dict,
    config_to_dict,
    list_presets,
    save_preset,
)
from callrec.userfiles import PROMPT_FILES, ensure_user_files

log = logging.getLogger(__name__)

PAD: dict[str, Any] = {"padx": 6, "pady": 3}
from callrec.ui.settingsmodel import WHISPER_MODELS  # noqa: E402 - one list for both settings UIs

PROVIDERS = ["ollama", "openai", "anthropic"]
AUTO_DEVICE = "auto (Windows-Standard für Kommunikation)"
NO_PRESET = "(kein Preset)"


def edit_text_file(parent: tk.Misc, path: Path, title: str, hint: str = "") -> bool:
    """Small editor for the plain tuning files (glossary, replacements, prompts)."""
    ensure_user_files()
    win = tk.Toplevel(parent)
    win.title(title)
    if hint:
        ttk.Label(win, text=hint, wraplength=640, foreground="#444").pack(anchor="w", **PAD)
    txt = tk.Text(win, width=90, height=24, wrap="word", undo=True)
    txt.pack(fill="both", expand=True, **PAD)
    txt.insert("1.0", path.read_text(encoding="utf-8") if path.exists() else "")
    saved = {"v": False}

    def save() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(txt.get("1.0", "end-1c"), encoding="utf-8")
        saved["v"] = True
        win.destroy()

    bar = ttk.Frame(win)
    bar.pack(fill="x", **PAD)
    ttk.Label(bar, text=str(path), foreground="#777").pack(side="left")
    ttk.Button(bar, text="Speichern", command=save).pack(side="right", padx=4)
    ttk.Button(bar, text="Abbrechen", command=win.destroy).pack(side="right", padx=4)
    win.transient(parent.winfo_toplevel())
    win.grab_set()
    parent.wait_window(win)
    return saved["v"]


PROMPT_TABS = (("system", "System-Anweisung"), ("final", "Protokoll-Vorlage"),
               ("chunk", "Teilzusammenfassung (lange Gespräche)"))


def edit_summary_prompts(parent: tk.Misc, test: Callable[[], object] | None = None) -> bool:
    """Editor for the summary templates in %APPDATA%\\CallRecorder\\prompts: placeholders explained,
    "Standard wiederherstellen", validation, and (from the main window) "Mit dieser Aufnahme testen",
    which saves and regenerates the selected recording's summary as a new version."""
    from tkinter import messagebox

    from callrec.userfiles import PROMPT_PLACEHOLDERS, default_prompt, validate_prompt

    ensure_user_files()
    win = tk.Toplevel(parent)
    win.title("Zusammenfassungs-Prompt bearbeiten")
    ttk.Label(win, text="Vorlagen für die Zusammenfassung. Änderungen gelten für künftige Zusammenfassungen; bestehende "
              "bleiben als Version erhalten. Gespeichert in " + str(paths.prompts_dir()), wraplength=720,
              foreground="#444").pack(anchor="w", **PAD)
    nb = ttk.Notebook(win)
    nb.pack(fill="both", expand=True, **PAD)
    texts: dict[str, tk.Text] = {}
    for key, label in PROMPT_TABS:
        f = ttk.Frame(nb)
        nb.add(f, text=label)
        ph = PROMPT_PLACEHOLDERS.get(key) or {}
        hint = ("Platzhalter: " + "; ".join(f"{{{k}}} = {v}" for k, v in ph.items())) if ph else \
            "Keine Platzhalter. Die Sprache des Protokolls wird automatisch ergänzt."
        ttk.Label(f, text=hint, wraplength=700, foreground="#555").pack(anchor="w", **PAD)
        txt = tk.Text(f, width=100, height=22, wrap="word", undo=True)
        path = paths.prompts_dir() / PROMPT_FILES[key][0]
        txt.insert("1.0", path.read_text(encoding="utf-8") if path.exists() else default_prompt(key))
        txt.pack(fill="both", expand=True, **PAD)
        texts[key] = txt
    status = tk.StringVar(value="")
    ttk.Label(win, textvariable=status, foreground="#b00020", wraplength=720).pack(anchor="w", **PAD)
    saved = {"v": False}

    def current_key() -> str:
        return PROMPT_TABS[nb.index(nb.select())][0]

    def save(close: bool = True) -> bool:
        problems = [f"{label}: {w}" for key, label in PROMPT_TABS for w in validate_prompt(key, texts[key].get("1.0", "end-1c"))]
        if problems and not messagebox.askyesno("Vorlage prüfen", "\n".join(problems) + "\n\nTrotzdem speichern?",
                                                parent=win):
            status.set("\n".join(problems))
            return False
        for key, _label in PROMPT_TABS:
            p = paths.prompts_dir() / PROMPT_FILES[key][0]
            p.write_text(texts[key].get("1.0", "end-1c").rstrip() + "\n", encoding="utf-8")
        saved["v"] = True
        if close:
            win.destroy()
        return True

    def restore() -> None:
        key = current_key()
        if messagebox.askyesno("Standard wiederherstellen", "Diese Vorlage durch die Standardvorlage ersetzen? "
                               "(Erst „Speichern“ übernimmt sie.)", parent=win):
            texts[key].delete("1.0", "end")
            texts[key].insert("1.0", default_prompt(key))

    def do_test() -> None:
        if test is not None and save(close=False):
            test()
            status.set("Gespeichert – die Zusammenfassung der gewählten Aufnahme wird als neue Version erstellt.")

    bar = ttk.Frame(win)
    bar.pack(fill="x", **PAD)
    ttk.Button(bar, text="Standard wiederherstellen", command=restore).pack(side="left", padx=4)
    if test is not None:
        ttk.Button(bar, text="Mit dieser Aufnahme testen", command=do_test).pack(side="left", padx=4)
    ttk.Button(bar, text="Speichern", command=save).pack(side="right", padx=4)
    ttk.Button(bar, text="Abbrechen", command=win.destroy).pack(side="right", padx=4)
    win.transient(parent.winfo_toplevel())
    win.grab_set()
    parent.wait_window(win)
    return saved["v"]


class SettingsDialog:
    def __init__(
        self,
        root: tk.Misc,
        cfg: Config,
        mic_names: list[str],
        render_names: list[str],
        save: Callable[[Config], None],
        provider_factory: Callable[[Config], Any] | None = None,
        gpu_status_fn: Callable[[bool], Any] | None = None,
        anthropic_factory: Callable[[Config, str], Any] | None = None,
        initial_tab: str = "",
        autostart: Any = None,
        benchmark_fn: Callable[[Config, Callable[[float, str], None]], Any] | None = None,
    ) -> None:
        self.root = root
        self.benchmark_fn = benchmark_fn  # None = callrec.asr.benchmark.measure_now
        self.autostart = autostart  # callrec.autostart.Autostart (registry entry, not config.toml)
        self.gpu_status_fn = gpu_status_fn
        self.anthropic_factory = anthropic_factory
        self.cfg = copy.deepcopy(cfg)
        self.save_fn = save
        self.provider_factory = provider_factory
        self.vars: dict[tuple[str, str], tk.Variable] = {}
        self.label_maps: dict[tuple[str, str], dict[str, str]] = {}
        self.widgets: dict[tuple[str, str], Any] = {}
        self.saved = False
        self._q: queue.Queue[Callable[[], None]] = queue.Queue()
        self.win = tk.Toplevel(root)
        self.win.title("Einstellungen")
        self.nb = ttk.Notebook(self.win)
        self.nb.pack(fill="both", expand=True, padx=6, pady=6)
        self._general(mic_names, render_names)
        self._autostop()
        self._transcription()
        self._language_quality()
        self._speakers()
        self._rendering()
        self._summary()
        self._microsoft()
        self._handoff()
        self._retention()
        for tab in self.nb.tabs():
            if initial_tab and self.nb.tab(tab, "text") == initial_tab:
                self.nb.select(tab)
        bar = ttk.Frame(self.win)
        bar.pack(fill="x", padx=6, pady=6)
        ttk.Button(bar, text="Als Preset speichern …", command=self.save_as_preset).pack(side="left")
        ttk.Button(bar, text="Speichern", command=self.do_save).pack(side="right", padx=4)
        ttk.Button(bar, text="Abbrechen", command=self.win.destroy).pack(side="right", padx=4)
        self.win.after(150, self._pump)

    # -- helpers ---------------------------------------------------------
    def _pump(self) -> None:
        try:
            while True:
                self._q.get_nowait()()
        except queue.Empty:
            pass
        if self.win.winfo_exists():
            self.win.after(150, self._pump)

    def _tab(self, title: str) -> ttk.Frame:
        f = ttk.Frame(self.nb)
        self.nb.add(f, text=title)
        f.columnconfigure(1, weight=1)
        return f

    def field(self, tab: ttk.Frame | ttk.Labelframe, row: int, label: str, section: str, key: str,
              values: list[str] | None = None, width: int = 50, labels: dict[str, str] | None = None) -> tk.Variable:
        """``labels``: plain words shown for the stored values (value -> text); the combobox is read-only."""
        value = getattr(getattr(self.cfg, section), key)
        if labels:
            self.label_maps[(section, key)] = {text: val for val, text in labels.items()}
            var_l = tk.StringVar(value=labels.get(str(value), str(value)))
            ttk.Label(tab, text=label).grid(row=row, column=0, sticky="w", **PAD)
            w_l = ttk.Combobox(tab, textvariable=var_l, values=list(labels.values()), width=width, state="readonly")
            w_l.grid(row=row, column=1, sticky="we", **PAD)
            self.vars[(section, key)] = var_l
            self.widgets[(section, key)] = w_l
            return var_l
        ttk.Label(tab, text=label).grid(row=row, column=0, sticky="w", **PAD)
        var: tk.Variable
        w: Any
        if isinstance(value, bool):
            var = tk.BooleanVar(value=value)
            w = ttk.Checkbutton(tab, variable=var)
            w.grid(row=row, column=1, sticky="w", **PAD)
        else:
            var = tk.StringVar(value=", ".join(value) if isinstance(value, list) else str(value))
            if values is not None:
                w = ttk.Combobox(tab, textvariable=var, values=values, width=width)
            else:
                w = ttk.Entry(tab, textvariable=var, width=width + 3)
            w.grid(row=row, column=1, sticky="we", **PAD)
        self.vars[(section, key)] = var
        self.widgets[(section, key)] = w
        return var

    def collect(self) -> Config:
        """Build and validate a Config from the widgets."""
        data = config_to_dict(self.cfg)
        for (section, key), var in self.vars.items():
            default = getattr(getattr(Config(), section), key)
            raw = var.get()
            if (section, key) in self.label_maps:
                raw = self.label_maps[(section, key)].get(str(raw), str(raw))
            if isinstance(default, bool):
                val: Any = bool(raw)
            elif isinstance(default, list):
                val = [x.strip() for x in str(raw).replace(";", ",").split(",") if x.strip()]
            elif isinstance(default, int):
                try:
                    val = int(str(raw).strip())
                except ValueError:
                    raise ConfigError(f"{section}.{key}: ganze Zahl erwartet") from None
            elif isinstance(default, float):
                try:
                    val = float(str(raw).replace(",", ".").strip())
                except ValueError:
                    raise ConfigError(f"{section}.{key}: Zahl erwartet") from None
            else:
                val = str(raw).strip()
            data[section][key] = val
        g = data["general"]
        if g["preset"] == NO_PRESET:
            g["preset"] = ""
        a = data["audio"]
        for k in ("mic_device", "loopback_device"):
            if a[k] == AUTO_DEVICE:
                a[k] = "auto"
        return config_from_dict(data)

    # -- tabs ------------------------------------------------------------
    def _general(self, mics: list[str], outs: list[str]) -> None:
        t = self._tab("Allgemein")
        mic = self.field(t, 0, "Mikrofon:", "audio", "mic_device", [AUTO_DEVICE, *mics])
        out = self.field(t, 1, "Ausgabegerät (Gegenseite):", "audio", "loopback_device", [AUTO_DEVICE, *outs])
        for v in (mic, out):
            if v.get() == "auto":
                v.set(AUTO_DEVICE)
        self.field(t, 2, "Ihr Name (leer = Microsoft-Konto):", "general", "user_name")
        d = self.field(t, 3, "Aufnahmeordner (leer = Standard):", "general", "recordings_dir")
        ttk.Button(t, text="…", width=3, command=lambda: self._browse(d)).grid(row=3, column=2, **PAD)
        self.field(t, 4, "Tastenkürzel Start/Stopp:", "hotkey", "toggle")
        p = self.field(t, 5, "Aktives Preset:", "general", "preset", [NO_PRESET, *list_presets()])
        if not p.get():
            p.set(NO_PRESET)
        ttk.Label(t, text="Presets enthalten nur Transkriptions-, Sprecher-, Darstellungs- und Zusammenfassungs-"
                  "Einstellungen und liegen als TOML-Dateien in " + str(paths.presets_dir()),
                  wraplength=520, foreground="#555").grid(row=6, column=0, columnspan=3, sticky="w", **PAD)
        self.field(t, 7, "Beim Start nur im Infobereich (ohne Fenster):", "ui", "start_minimized")
        self.field(t, 8, "Roten Aufnahme-Balken anzeigen:", "ui", "show_overlay")
        self.field(t, 9, "Sprecher-Zuordnung nach der Verarbeitung öffnen:", "ui", "open_review_after_processing")
        ttk.Label(t, text="Mit Windows starten (im Infobereich):").grid(row=10, column=0, sticky="w", **PAD)
        st = self.autostart.status() if self.autostart is not None else None
        self.autostart_var = tk.BooleanVar(value=st is not None and st.state in ("on", "stale"))
        self._autostart_state = st.state if st is not None else "unavailable"
        self._autostart_initial = bool(self.autostart_var.get())
        cb = ttk.Checkbutton(t, variable=self.autostart_var)
        cb.grid(row=10, column=1, sticky="w", **PAD)
        if st is None or st.state == "unavailable":
            cb.state(["disabled"])
        ttk.Label(t, text=st.detail if st is not None else "Nur unter Windows verfügbar.", wraplength=520,
                  foreground="#555").grid(row=11, column=0, columnspan=3, sticky="w", **PAD)
        self.field(t, 12, "Nach einer Aufnahme (ask = fragen, full = ohne Rückfrage verarbeiten):", "processing",
                   "after_recording", ["ask", "full"])
        self.field(t, 13, "… Vorauswahl Sprecherzuordnung:", "processing", "default_speakers")
        self.field(t, 14, "… Vorauswahl Zusammenfassung:", "processing", "default_summary")
        self.field(t, 15, "… Vorauswahl Übergabe an SharePoint:", "processing", "default_handoff")
        self.field(t, 16, "… bei „full“: Zusammenfassung ohne Rückfrage an SharePoint übergeben:", "processing",
                   "handoff_without_asking")
        self.field(t, 17, "Einmal täglich bei GitHub nach Updates sehen (nur Hinweis):", "update", "check_daily")
        ttk.Label(t, text="Die tägliche Suche fragt nur den freigegebenen Stand bei github.com ab (keine Aufnahmen, "
                  "Namen oder Einstellungen); installiert wird nie ohne Klick.", wraplength=520,
                  foreground="#555").grid(row=18, column=0, columnspan=3, sticky="w", **PAD)
        self.field(t, 19, "Oberfläche (tk = klassisch, web = neue Oberfläche, Vorschau):", "ui", "frontend",
                   ["tk", "web"])
        self.field(t, 20, "Vor der Aufnahme (ask = eine Frage, confirm = ausdrückliche Bestätigung):", "consent",
                   "mode", ["ask", "confirm"])
        ttk.Label(t, text="Oberfläche: gilt ab dem nächsten Start; startet die neue Oberfläche nicht, öffnet sich "
                  "automatisch dieses Fenster. Vor der Aufnahme: „ask“ = eine Frage mit Hinweis auf die nötige "
                  "Zustimmung (vermerkt wird: vom Nutzer gestartet, Hinweis angezeigt), „confirm“ = Häkchen zur "
                  "Bestätigung der Einwilligung (vermerkt wird: bestätigt). Die rechtliche Verantwortung für die "
                  "Zustimmung aller Teilnehmenden bleibt bei der Person, die aufnimmt.", wraplength=520,
                  foreground="#555").grid(row=21, column=0, columnspan=3, sticky="w", **PAD)

    def _retention(self) -> None:
        from callrec.retention import log_path, read_log

        t = self._tab("Löschen")
        ttk.Label(t, text="Alte Aufnahmen werden automatisch gelöscht – das Alter zählt ab Beginn der Aufnahme. "
                  "Aufnahmen mit „Behalten“ bleiben immer; an SharePoint übergebene Zusammenfassungen bleiben dort "
                  "erhalten (CallRecorder löscht in SharePoint nichts). „permanent“ ist endgültig (nicht rückgängig zu machen; gewöhnliches Löschen, "
                  "kein sicheres Überschreiben). Nicht per Preset einstellbar.", wraplength=520).grid(
            row=0, column=0, columnspan=3, sticky="w", **PAD)
        rows: list[tuple[str, str, list[str] | None]] = [
            ("Alte Aufnahmen automatisch löschen:", "enabled", None),
            ("Löschen nach (Tagen):", "max_age_days", None),
            ("Was (audio_transcript = Audio und Transkript, Zusammenfassung bleibt; recording = alles; audio = nur "
             "Audio):", "scope", ["audio_transcript", "recording", "audio"]),
            ("Wie (permanent = endgültig, recycle_bin = Papierkorb):", "delete_mode", ["permanent", "recycle_bin"]),
            ("Nachfragen, wenn mehr als dieser Anteil auf einmal ginge (0..1):", "max_share_per_run", None),
        ]
        for i, (label, key, values) in enumerate(rows, start=1):
            self.field(t, i, label, "retention", key, values)
        entries = read_log(8)
        text = "\n".join(f"{e.get('at', '')[:16]}  {e.get('folder', '')}: {e.get('scope', '')} ({e.get('by', '')})"
                         for e in reversed(entries)) or "Noch nichts gelöscht."
        ttk.Label(t, text=f"Löschprotokoll ({log_path()}):\n{text}", foreground="#555", wraplength=520).grid(
            row=len(rows) + 1, column=0, columnspan=3, sticky="w", **PAD)

    def _autostop(self) -> None:
        t = self._tab("Aufnahme-Ende")
        ttk.Label(t, text="Eine Aufnahme startet immer nur auf Ihren Klick. Ist das Gespräch vorbei, erscheint im "
                  "Fenster und im roten Balken „Call scheint beendet – Aufnahme endet in … s“ mit „Weiter aufnehmen“ "
                  "und „Jetzt beenden“. Ohne Reaktion wird die Aufnahme normal beendet und verarbeitet; vom Ton wird "
                  "nichts abgeschnitten.", wraplength=520).grid(row=0, column=0, columnspan=3, sticky="w", **PAD)
        rows = [
            ("Gesprächsende automatisch erkennen:", "enabled"),
            ("… über die Mikrofon-Sitzung der Anruf-App (Teams):", "call_app_session"),
            ("… Anruf-App weg und Gegenseite still seit (s):", "session_gone_s"),
            ("… Anruf-App weg seit (s), auch wenn etwas abgespielt wird:", "session_gone_max_s"),
            ("… beide Spuren still seit (min):", "silence_minutes"),
            ("… nach Terminende genügt Stille von (s):", "silence_after_event_end_s"),
            ("Stille = Pegel unter (dBFS):", "silence_dbfs"),
            ("Countdown vor dem Beenden (s):", "countdown_s"),
            ("„Weiter aufnehmen“: keine Nachfrage für (min):", "snooze_minutes"),
            ("Sicherheitsnetz – Höchstdauer (min, 0 = aus):", "max_duration_minutes"),
            ("… Vorwarnung (min vorher):", "max_duration_warning_minutes"),
            ("… „Weiter aufnehmen“ verlängert um (min):", "max_duration_extend_minutes"),
            ("Sicherheitsnetz – Nachfrage nach nur Stille (min, 0 = aus):", "silence_safety_minutes"),
        ]
        for i, (label, key) in enumerate(rows, start=1):
            self.field(t, i, label, "autostop", key)
        self.field(t, len(rows) + 1, "Prozessnamen der Anruf-App (Kommas):", "detection", "teams_processes")
        ttk.Label(t, text="Die Sicherheitsnetze gelten auch, wenn die Erkennung ausgeschaltet ist. Ohne Teams (andere "
                  "App, Softphone) erkennt CallRecorder das Ende über die Stille. Welche Anruf-App erkannt wurde, steht "
                  "während der Aufnahme im Hauptfenster und im Protokoll.", wraplength=520, foreground="#555").grid(
            row=len(rows) + 2, column=0, columnspan=3, sticky="w", **PAD)
        r = len(rows) + 3
        ttk.Separator(t).grid(row=r, column=0, columnspan=3, sticky="we", pady=(8, 4))
        self.field(t, r + 1, "Laufenden Call erkennen und nachfragen (gilt sofort):", "detection", "enabled")
        self.field(t, r + 2, "… wie (audio = Teams-Sitzung am Kommunikationsgerät, calendar_only = nur Kalender, "
                   "off = aus):", "detection", "mode", ["audio", "calendar_only", "off"])
        self.field(t, r + 3, "… Abfrage alle (s), solange Teams läuft:", "detection", "poll_interval_s")
        self.field(t, r + 4, "… bei Terminbeginn nachfragen:", "detection", "calendar_reminder")
        ttk.Label(t, text="Im Leerlauf fragt CallRecorder nie das eingebaute Mikrofon ab: „audio“ prüft nur das "
                  "Windows-Kommunikationsgerät (z. B. das Headset) und nur, solange Teams läuft; „calendar_only“ "
                  "benutzt keine Audio-Schnittstelle und erinnert nur bei Online-Terminen. Ist Teams auf ein anderes "
                  "Mikrofon eingestellt, wird es erst erkannt, nachdem Teams dort einmal während einer Aufnahme "
                  "gesehen wurde.", wraplength=520, foreground="#555").grid(row=r + 5, column=0, columnspan=3,
                                                                          sticky="w", **PAD)

    def _microsoft(self) -> None:
        t = self._tab("Microsoft-Konto")
        ttk.Label(t, text="Optional: Für den Outlook-Kalender (Titel und Teilnehmende automatisch) und den direkten "
                  "SharePoint-Upload. Dafür ist eine Entra-App-Registrierung nötig (README Abschnitt 5). Ohne sie "
                  "funktioniert alles andere; Titel und Teilnehmende tippen Sie dann beim Start ein.",
                  wraplength=520).grid(row=0, column=0, columnspan=3, sticky="w", **PAD)
        self.field(t, 1, "Anwendungs-ID (Client):", "calendar", "client_id")
        self.field(t, 2, "Verzeichnis-ID (Mandant):", "calendar", "tenant_id")
        ttk.Label(t, text="Nach dem Speichern im Hauptfenster unter „Einrichtung“ auf „Anmelden …“ klicken.",
                  wraplength=520).grid(row=3, column=0, columnspan=3, sticky="w", **PAD)

    def _browse(self, var: tk.Variable) -> None:
        d = filedialog.askdirectory(parent=self.win)
        if d:
            var.set(d)

    def _transcription(self) -> None:
        t = self._tab("Transkription")
        from callrec.asr.profiles import PROFILE_CHOICES

        rows = [
            ("Tempo und Genauigkeit (schnell, ausgewogen, genau, eigene):", "profile", list(PROFILE_CHOICES)),
            ("Erkennung (whisper = Standard, nano = Versuch Transcribe 2 Nano; ohne Glossar/Zusatzkontext):", "engine",
             ["whisper", "nano"]),
            ("Whisper-Modell:", "model", WHISPER_MODELS),
            ("Sprache (auto = je Aufnahme erkennen; de/en = erzwingen):", "language", ["auto", "de", "en"]),
            ("Rechenwerk:", "device", ["auto", "cuda", "cpu"]),
            ("Rechen-Threads Whisper insgesamt (0 = automatisch):", "cpu_threads", None),
            ("Parallele Spuren (0 = automatisch):", "parallel_lanes", None),
            ("Beam-Größe (nur bei Profil „eigene“):", "beam_size", None),
            ("Zusatz-Prompt (Kontext):", "initial_prompt", None),
            ("Teilnehmernamen als Prompt:", "use_participant_names_as_prompt", None),
            ("Glossar als Hotwords:", "use_glossary", None),
            ("Sprachaktivitätserkennung (VAD):", "vad_filter", None),
            ("VAD-Schwelle (0..1):", "vad_threshold", None),
            ("VAD-Mindestpause (ms):", "vad_min_silence_ms", None),
            ("VAD-Polster (ms):", "vad_speech_pad_ms", None),
            ("Halluzinationsschutz in Pausen (s, 0=aus):", "hallucination_silence_threshold", None),
            ("Vorherigen Text als Kontext:", "condition_on_previous_text", None),
        ]
        for i, (label, key, values) in enumerate(rows):
            self.field(t, i, label, "transcription", key, values)
        self.profile_info = tk.StringVar(value="")
        ttk.Label(t, textvariable=self.profile_info, wraplength=360, foreground="#555").grid(
            row=0, column=2, sticky="w", **PAD)
        self.vars[("transcription", "profile")].trace_add("write", lambda *a: self._show_profile())
        self._show_profile()
        n = len(rows)
        self.field(t, n, "Während eines Anrufs/einer Aufnahme (auto, pause = anhalten, gentle = Sparmodus, reduce = halbe Kraft):",
                   "processing", "during_call", ["auto", "pause", "gentle", "reduce"])
        self.field(t, n + 1, "Sprechertrennung gleichzeitig (auto, on, off):", "processing", "parallel_diarization",
                   ["auto", "on", "off"])
        self.field(t, n + 2, "Rückstand begrenzen: nach … Stunden auch während eines Calls im Sparmodus "
                   "weiterrechnen (0 = aus):", "processing", "backlog_max_wait_hours")
        rows = rows + [("", "", None), ("", "", None), ("", "", None)]
        bar = ttk.Frame(t)
        bar.grid(row=len(rows), column=0, columnspan=3, sticky="w", **PAD)
        ttk.Button(bar, text="Glossar bearbeiten …", command=lambda: edit_text_file(
            self.win, paths.glossary_file(), "Glossar", "Ein Begriff pro Zeile: Namen, Firmen, Produkte, Fachbegriffe.")).pack(side="left", padx=2)
        ttk.Button(bar, text="Korrekturliste bearbeiten …", command=lambda: edit_text_file(
            self.win, paths.replacements_file(), "Korrekturliste",
            "Eine Regel pro Zeile: 'falsch => richtig' oder 're: Ausdruck => Ersatz'.")).pack(side="left", padx=2)
        self.gpu_btn = ttk.Button(bar, text="GPU erneut prüfen", command=lambda: self.refresh_gpu(True))
        self.gpu_btn.pack(side="left", padx=2)
        self.effective_var = tk.StringVar(value="Effektiv: wird ermittelt …")
        ttk.Label(t, textvariable=self.effective_var, wraplength=520, foreground="#555").grid(
            row=len(rows) + 1, column=0, columnspan=3, sticky="w", **PAD)
        ttk.Label(t, text="Modell „auto“: large-v3 auf einer NVIDIA-GPU, ohne GPU large-v3-turbo (int8). "
                  "Der Echtzeitfaktor jeder Transkription steht in meta.json und im Protokoll.",
                  wraplength=520, foreground="#555").grid(row=len(rows) + 2, column=0, columnspan=3, sticky="w", **PAD)
        self._speed_panel(t, len(rows) + 3)
        self._nano_panel(t, len(rows) + 4)
        self._installed_models(t, len(rows) + 5)
        self._gpu: Any = None
        for key in ("model", "device", "compute_type"):
            var = self.vars.get(("transcription", key))
            if var is not None:
                var.trace_add("write", lambda *a: self._show_effective())
        self.refresh_gpu(False)

    def _language_quality(self) -> None:
        t = self._tab("Sprache & Qualität")
        rows = [
            ("Mögliche Sprachen (Kommas; erste = bei Zweifel):", "transcription", "language_candidates"),
            ("Andere Sprache erst ab Wahrscheinlichkeit (0,5–1):", "transcription", "language_switch_threshold"),
            ("Mindestens so viel Sprache für einen Wechsel (s):", "transcription", "language_min_speech_s"),
            ("Messabschnitte je Spur (je 30 s):", "transcription", "language_detection_windows"),
            ("Sprachwechsel innerhalb einer Spur (experimentell):", "transcription", "multilingual"),
            ("Schleifenschutz: max. Kompressionsrate (0 = aus):", "transcription", "compression_ratio_threshold"),
            ("Schleifenschutz: min. log-Wahrscheinlichkeit (0 = aus):", "transcription", "log_prob_threshold"),
            ("Stille-Schwelle no_speech (0 = aus):", "transcription", "no_speech_threshold"),
            ("Neu dekodieren mit höherer Temperatur:", "transcription", "temperature_fallback"),
            ("Wiederholungs-Strafe (1 = aus):", "transcription", "repetition_penalty"),
            ("Wiederholte n-Gramme sperren (0 = aus):", "transcription", "no_repeat_ngram_size"),
            ("Warnung ab Wiederholungen in Folge (0 = aus):", "transcription", "repetition_warn_min_repeats"),
            ("Sprache der Zusammenfassung:", "summary", "language"),
        ]
        for i, (label, sec, key) in enumerate(rows):
            self.field(t, i, label, sec, key, ["de", "en"] if key == "language" else None)
        ttk.Label(t, text="Bei Sprache „auto“ wird je Aufnahme an mehreren Stellen beider Spuren gemessen; die erste "
                  "Sprache der Liste gilt, solange keine andere eindeutig erkannt wird. Ergebnis und Wahrscheinlichkeiten "
                  "stehen im Transkriptkopf und in meta.json. Die Zusammenfassung wird immer in der eingestellten "
                  "Sprache geschrieben. „Sprachwechsel innerhalb einer Spur“ nutzt die Erkennung von faster-whisper je "
                  "30-s-Abschnitt unter allen Sprachen (nicht nur der Liste) – nur bei echten Mischgesprächen.",
                  wraplength=520, foreground="#555").grid(row=len(rows), column=0, columnspan=3, sticky="w", **PAD)

    def _show_profile(self) -> None:
        from callrec.asr.profiles import DESCRIPTIONS

        var = self.vars.get(("transcription", "profile"))
        self.profile_info.set(DESCRIPTIONS.get(str(var.get()).strip().lower(), "") if var is not None else "")

    def _speed_panel(self, tab: ttk.Frame, row: int) -> None:
        """"Geschwindigkeit messen" (callrec benchmark) with the last result and the power state."""
        from callrec.asr.benchmark import speed_overview

        f = ttk.LabelFrame(tab, text="Geschwindigkeit")
        f.grid(row=row, column=0, columnspan=3, sticky="we", padx=6, pady=6)
        f.columnconfigure(0, weight=1)
        try:
            ov = speed_overview(self.cfg)
        except Exception as exc:  # noqa: BLE001 - the dialog must open anyway
            ov = {"plan": "", "lines": [str(exc)], "power": ""}
        text = "\n".join(x for x in [ov.get("power", ""), ov.get("plan", ""), *ov.get("lines", [])] if x)
        self.speed_var = tk.StringVar(value=text)
        ttk.Label(f, textvariable=self.speed_var, wraplength=560, foreground="#555", justify="left").grid(
            row=0, column=0, sticky="w", **PAD)
        self.bench_btn = ttk.Button(f, text="Geschwindigkeit messen", command=self.run_benchmark)
        self.bench_btn.grid(row=0, column=1, sticky="ne", **PAD)

    def _nano_panel(self, tab: ttk.Frame, row: int) -> None:
        """0.5: „Versuch: Transcribe 2 Nano“ - set up, self-test, compare, remove (callrec.ui.nanoexp)."""
        from callrec.ui.nanoexp import NanoExperiment

        f = ttk.LabelFrame(tab, text="Versuch: Transcribe 2 Nano")
        f.grid(row=row, column=0, columnspan=3, sticky="we", padx=6, pady=6)
        f.columnconfigure(0, weight=1)
        self.nano_var = tk.StringVar(value="")
        ttk.Label(f, textvariable=self.nano_var, wraplength=560, foreground="#555", justify="left").grid(
            row=0, column=0, sticky="w", **PAD)
        bar = ttk.Frame(f)
        bar.grid(row=1, column=0, sticky="w", **PAD)
        self.nano_btns: dict[str, ttk.Button] = {}
        for key, text in (("install", "Versuch: Transcribe 2 Nano einrichten …"), ("selftest", "Selbsttest wiederholen"),
                          ("compare", "Whisper und Nano vergleichen …"), ("diff", "Unterschiede anzeigen …"),
                          ("remove", "Versuch entfernen …")):
            b = ttk.Button(bar, text=text, command=functools.partial(self.nano_action, key))
            b.pack(side="left", padx=2)
            self.nano_btns[key] = b

        def report(d: dict[str, Any]) -> None:
            self._q.put(lambda: self._nano_progress(d))

        def removed() -> None:  # config.toml went back to Whisper: this open dialog must not save "nano" again
            def apply() -> None:
                self.cfg.transcription.engine = "whisper"
                var = self.vars.get(("transcription", "engine"))
                if var is not None:
                    var.set("whisper")
            self._q.put(apply)

        self.nano_exp = NanoExperiment(lambda: self.cfg, report, on_removed=removed)
        self._nano_show()

    def _nano_show(self, extra: str = "") -> None:
        info = self.nano_exp.info()
        st = info["status"]
        lines = [f"Status: {st['text']}", *info.get("selftest_lines", [])]
        if info.get("last_error"):
            lines.append(f"Letzter Einrichtungsversuch fehlgeschlagen: {info['last_error']}")
        if info.get("compare"):
            lines += info["compare"]["lines"]
        lines.append("Whisper bleibt der Standard; Nano wird nie automatisch gewählt. Versagt Nano bei einer Aufnahme, "
                     "transkribiert Whisper. Glossar und Zusatzkontext wirken bei Nano nicht (die Korrekturliste schon).")
        if extra:
            lines.insert(0, extra)
        self.nano_var.set("\n".join(lines))
        present, ready = st["state"] != "absent", bool(st["ready"])
        running = bool(info.get("running"))
        show = {"install": not present, "selftest": present, "compare": ready, "diff": bool(info.get("compare")),
                "remove": present}
        for key, b in self.nano_btns.items():
            b.state(["!disabled"] if show[key] and not running else ["disabled"])

    def _nano_progress(self, d: dict[str, Any]) -> None:
        if d.get("done"):
            self._nano_show(str(d.get("status") or ""))
            return
        frac = d.get("fraction")
        self.nano_var.set(f"{d.get('status', '')}" + (f" ({int(frac * 100)} %)" if isinstance(frac, float) else ""))
        for b in self.nano_btns.values():
            b.state(["disabled"])

    def nano_action(self, key: str) -> None:
        from callrec.asr import nano

        if key == "diff":
            cmp = self.nano_exp.last_compare or {}
            from callrec.asr.benchmark import difference_lines

            win = tk.Toplevel(self.win)
            win.title("Whisper und Nano – Unterschiede (nur hier angezeigt)")
            txt = tk.Text(win, wrap="word", width=110, height=30)
            txt.pack(fill="both", expand=True)
            txt.insert("1.0", "\n".join(difference_lines(cmp, limit=40)) or "Keine Unterschiede.")
            txt.configure(state="disabled")
            return
        questions = {"install": nano.plan_text() + "\n\nJetzt einrichten?",
                     "remove": "Die Pakete des Versuchs und das Modell werden gelöscht; transkribiert wird wieder nur "
                               "mit Whisper. Vorhandene Transkript-Versionen bleiben. Entfernen?",
                     "compare": "Beide Erkennungen laufen auf Ausschnitten der neuesten eigenen Aufnahmen (beide "
                                "Spuren). Dauert einige Minuten und lastet den Prozessor voll aus. Die Texte werden "
                                "nur hier angezeigt und nirgends gespeichert. Vergleichen?"}
        if key in questions and not messagebox.askyesno("Versuch: Transcribe 2 Nano", questions[key], parent=self.win):
            return
        res = self.nano_exp.start(key)
        if res.get("error"):
            messagebox.showerror("Versuch: Transcribe 2 Nano", str(res["error"]), parent=self.win)

    def run_benchmark(self) -> None:
        from tkinter import messagebox

        if not messagebox.askyesno("Geschwindigkeit messen", "Die Messung dauert einige Minuten und lastet den "
                                   "Prozessor voll aus. Währenddessen bitte nicht aufnehmen. Jetzt messen?", parent=self.win):
            return
        self.bench_btn.state(["disabled"])
        fn = self.benchmark_fn
        cfg = copy.deepcopy(self.cfg)

        def progress(f: float, msg: str) -> None:
            self._q.put(lambda: self.speed_var.set(f"Messung läuft … {msg}" + (f" ({int(f * 100)} %)" if f >= 0 else "")))

        def work() -> None:
            from callrec.asr.benchmark import measure_now, report_lines

            try:
                res = fn(cfg, progress) if fn is not None else measure_now(cfg, progress)
                text = "\n".join(report_lines(res))
            except Exception as exc:  # noqa: BLE001 - shown in the dialog
                text = f"Messung nicht möglich: {exc}"

            def done() -> None:
                self.speed_var.set(text)
                self.bench_btn.state(["!disabled"])

            self._q.put(done)

        threading.Thread(target=work, name="benchmark", daemon=True).start()

    def _installed_models(self, tab: ttk.Frame, row: int) -> None:
        f = ttk.LabelFrame(tab, text="Installierte Whisper-Modelle")
        f.grid(row=row, column=0, columnspan=3, sticky="we", padx=6, pady=6)
        f.columnconfigure(0, weight=1)
        self.models_list = tk.Listbox(f, height=4, width=80)
        self.models_list.grid(row=0, column=0, columnspan=2, sticky="we", **PAD)
        self.models_info = tk.StringVar(value="wird ermittelt …")
        ttk.Label(f, textvariable=self.models_info, foreground="#555", wraplength=520).grid(
            row=1, column=0, sticky="w", **PAD)
        ttk.Button(f, text="Ausgewähltes Modell löschen …", command=self.remove_selected_model).grid(
            row=1, column=1, sticky="e", **PAD)
        self._models: list[Any] = []
        self.refresh_installed_models()

    def _models_root(self) -> Path:
        return paths.models_dir() / "whisper"

    def refresh_installed_models(self) -> None:
        from callrec.asr.download import fmt_bytes
        from callrec.asr.modelcache import installed_models

        root = self._models_root()

        def done(res: Any) -> None:
            self.models_list.delete(0, "end")
            if isinstance(res, Exception):
                self.models_info.set(f"Modellordner nicht lesbar: {res}")
                return
            self._models = list(res)
            for m in self._models:
                self.models_list.insert("end", m.describe())
            total = sum(m.size for m in self._models)
            self.models_info.set(f"{len(self._models)} Modell(e), zusammen {fmt_bytes(total)} in {root}"
                                 if self._models else f"Keine Whisper-Modelle in {root}")

        self._bg(lambda: installed_models(root), done)

    def remove_selected_model(self) -> None:
        from callrec.asr.download import fmt_bytes
        from callrec.asr.modelcache import remove_model

        sel = self.models_list.curselection()
        if not sel or sel[0] >= len(self._models):
            self.models_info.set("Bitte zuerst ein Modell in der Liste auswählen.")
            return
        m = self._models[sel[0]]
        if not messagebox.askyesno("Modell löschen", f"{m.name} ({fmt_bytes(m.size)}) löschen? Wird es noch "
                                   "verwendet, lädt CallRecorder es bei der nächsten Transkription erneut.",
                                   parent=self.win):
            return
        try:
            remove_model(m, self._models_root())
        except (OSError, ValueError) as exc:
            messagebox.showerror("Modell löschen", f"Löschen fehlgeschlagen (wird das Modell gerade verwendet?): {exc}",
                                 parent=self.win)
        self.refresh_installed_models()

    def _gpu_fn(self) -> Callable[[bool], Any]:
        if self.gpu_status_fn is not None:
            return self.gpu_status_fn
        from callrec.asr.gpu import gpu_status

        return lambda force: gpu_status(force=force)

    def _show_effective(self) -> None:
        from callrec.asr.gpu import describe_effective
        from callrec.config import TranscriptionConfig

        tc = TranscriptionConfig(
            model=str(self.vars[("transcription", "model")].get()).strip() or "auto",
            device=str(self.vars[("transcription", "device")].get()).strip() or "auto",
            compute_type=self.cfg.transcription.compute_type,
        )
        self.effective_var.set(describe_effective(tc, self._gpu))

    def refresh_gpu(self, force: bool) -> None:
        fn = self._gpu_fn()
        if force:
            self.effective_var.set("Prüfe GPU …")
            self.gpu_btn.state(["disabled"])

        def done(res: Any) -> None:
            self.gpu_btn.state(["!disabled"])
            if isinstance(res, Exception):
                self.effective_var.set(f"GPU-Prüfung fehlgeschlagen: {res}")
                return
            self._gpu = res
            self._show_effective()

        self._bg(lambda: fn(force), done)

    def _speakers(self) -> None:
        from callrec.speakers.threads import describe

        t = self._tab("Sprecher")
        rows: list[tuple[str, str, str, list[str] | None]] = [
            ("speakers", "match_scope", "Automatisch zuordnen (participants = nur Teilnehmende des Termins, "
             "all_profiles = alle Profile):", ["participants", "all_profiles"]),
            ("diarization", "cluster_threshold", "Clusterschwelle (kleiner = mehr Sprecher):", None),
            ("diarization", "num_speakers", "Feste Sprecheranzahl Gegenseite (0 = auto):", None),
            ("diarization", "min_duration_on", "Mindestdauer Sprechabschnitt (s):", None),
            ("diarization", "min_duration_off", "Mindestpause zwischen Abschnitten (s):", None),
            ("diarization", "num_threads", "Rechen-Threads Sprechertrennung (0 = automatisch):", None),
            ("speakers", "match_threshold", "Schwelle Wiedererkennung (0..1):", None),
            ("speakers", "match_margin", "Mindestvorsprung vor der nächstbesten Zuordnung (Teilnehmende):", None),
            ("speakers", "alone_threshold", "Schwelle ohne Vergleichsmöglichkeit:", None),
            ("speakers", "guard_margin", "Nicht Eingeladene verhindern erst ab diesem Vorsprung:", None),
            ("speakers", "single_participant_rule", "Bei genau einer weiteren Person deren Namen vergeben:", None),
            ("speakers", "elimination_rule", "Letzte übrige Stimme der letzten übrigen Person zuordnen:", None),
            ("speakers", "min_named_speech_s", "Kürzere Stimmen nicht zur Zuordnung anbieten (Sekunden Sprache):", None),
            ("speakers", "min_match_speech_s", "Mindest-Sprechzeit für automatische Erkennung (s):", None),
            ("speakers", "min_learn_speech_s", "Mindest-Sprechzeit, damit ein Profil lernt (s):", None),
            ("speakers", "invitee_bonus", "Bonus für Eingeladene (nur bei all_profiles):", None),
            ("speakers", "auto_update_on_match", "Profile bei sicherer Erkennung ergänzen:", None),
            ("speakers", "auto_update_threshold", "… ab Ähnlichkeit:", None),
        ]
        from callrec.speakers.identify import ASK_POLICY_HELP, POLICY_TEXT

        self.field(t, 0, "Automatische Namen nachfragen:", "speakers", "ask_policy", labels=dict(POLICY_TEXT))
        ttk.Label(t, text=ASK_POLICY_HELP, wraplength=520, foreground="#555").grid(
            row=1, column=0, columnspan=2, sticky="w", **PAD)
        for i, (sec, key, label, values) in enumerate(rows, start=2):
            self.field(t, i, label, sec, key, values)
        ttk.Label(t, text="Threads: " + describe(self.cfg.diarization.num_threads) + ". „all_profiles“ ordnet auch "
                  "Personen zu, die nicht eingeladen waren (früheres Verhalten) und lässt sich nicht per Preset setzen.",
                  wraplength=520, foreground="#555").grid(row=len(rows) + 2, column=0, columnspan=2, sticky="w", **PAD)

    def _rendering(self) -> None:
        t = self._tab("Darstellung")
        self.field(t, 0, "Zeitstempel:", "transcript", "timestamp_format", list(TIMESTAMP_FORMATS))
        self.field(t, 1, "Beiträge derselben Person zusammenfassen:", "transcript", "merge_same_speaker")
        self.field(t, 2, "… bis zu einer Pause von (s):", "transcript", "merge_max_gap_s")
        self.field(t, 3, "Neuer Absatz nach Pause (s):", "transcript", "split_pause_s")
        self.field(t, 4, "Maximale Absatzlänge (s):", "transcript", "max_paragraph_s")
        self.field(t, 5, "Korrekturliste anwenden:", "transcript", "apply_replacements")
        self.field(t, 6, "Ihr Name im Transkript (leer = automatisch):", "transcript", "self_display_name")
        from callrec.selfname import display_name

        ttk.Label(t, text=f"Automatisch: Vorname aus dem Microsoft-Konto, sonst aus „Ihr Name“, sonst „Ich“ "
                  f"(derzeit: {display_name(self.cfg)}). Gilt beim nächsten Erstellen von Transkript und Zusammenfassung; "
                  "bestehende Aufnahmen: „Weitere … → Transkript neu darstellen“ (ohne neue Transkription), danach "
                  "„Zusammenfassung neu erstellen“.",
                  wraplength=520, foreground="#555").grid(row=7, column=0, columnspan=2, sticky="w", **PAD)
        ttk.Label(t, text="Geänderte Einstellungen erzeugen beim erneuten Verarbeiten eine neue Version "
                  "(transcript.v2.md …); frühere Versionen bleiben zum Vergleich erhalten.",
                  wraplength=520, foreground="#555").grid(row=8, column=0, columnspan=2, sticky="w", **PAD)

    def _summary(self) -> None:
        from callrec.llm import OLLAMA_UPDATE_HINT

        t = self._tab("Zusammenfassung")
        self.field(t, 0, "Zusammenfassung erstellen:", "summary", "enabled")
        self.field(t, 1, "Anbieter:", "summary", "provider", PROVIDERS)
        self.field(t, 2, "Ollama-Adresse:", "summary", "ollama_url")
        self.field(t, 3, "OpenAI-kompatible Adresse (…/v1):", "summary", "openai_url")
        self.model_var = self.field(t, 4, "Modell:", "summary", "model", [])
        self.model_combo: Any = self.widgets[("summary", "model")]
        self.field(t, 5, "Temperatur:", "summary", "temperature")
        self.field(t, 6, "Kontextlänge (num_ctx, nur Ollama):", "summary", "num_ctx")
        self.status_var = tk.StringVar(value="")
        bar = ttk.Frame(t)
        bar.grid(row=7, column=0, columnspan=2, sticky="w", **PAD)
        ttk.Button(bar, text="Installierte Modelle abfragen", command=self.refresh_models).pack(side="left", padx=2)
        self.pull_btn = ttk.Button(bar, text="Modell laden / aktualisieren", command=self.pull_model)
        self.pull_btn.pack(side="left", padx=2)
        ttk.Button(bar, text="Vorlagen bearbeiten …", command=self.edit_prompts).pack(side="left", padx=2)
        self.progress = ttk.Progressbar(t, mode="determinate", maximum=1.0, length=420)
        self.progress.grid(row=8, column=0, columnspan=2, sticky="we", **PAD)
        ttk.Label(t, textvariable=self.status_var, wraplength=520).grid(row=9, column=0, columnspan=2, sticky="w", **PAD)
        ttk.Label(t, text=OLLAMA_UPDATE_HINT, wraplength=520, foreground="#555").grid(row=10, column=0, columnspan=2, sticky="w", **PAD)
        if self.cfg.summary.allow_remote_endpoint_data_leaves_this_computer:
            ttk.Label(t, text="ACHTUNG: In der Konfiguration sind entfernte KI-Server erlaubt "
                      "(allow_remote_endpoint_data_leaves_this_computer). Gesprächsinhalte können dann "
                      "diesen Rechner verlassen.", foreground="#b00020", wraplength=520).grid(
                row=11, column=0, columnspan=2, sticky="w", **PAD)
        self._anthropic_frame(t, 12)

    def _anthropic_frame(self, tab: ttk.Frame, row: int) -> None:
        from callrec.llm_anthropic import DEFAULT_MODEL, MODEL_CHOICES

        f = ttk.LabelFrame(tab, text="Claude (Anthropic-API) – nur bei Anbieter „anthropic“")
        f.grid(row=row, column=0, columnspan=3, sticky="we", padx=6, pady=6)
        f.columnconfigure(1, weight=1)
        ttk.Label(f, text="Bei diesem Anbieter wird das TRANSKRIPT an Anthropic übertragen (verlässt diesen Rechner). "
                  "Kosten pro Token über Ihr Anthropic-Konto.", foreground="#b00020", wraplength=500).grid(
            row=0, column=0, columnspan=3, sticky="w", **PAD)
        self.field(f, 1, "Claude-Modell:", "summary", "anthropic_model", list(MODEL_CHOICES), width=40)
        self.anthropic_model_info = tk.StringVar()
        ttk.Label(f, textvariable=self.anthropic_model_info, foreground="#555", wraplength=500).grid(
            row=2, column=0, columnspan=3, sticky="w", **PAD)
        mvar = self.vars[("summary", "anthropic_model")]

        def show_model(*_a: Any) -> None:
            m = str(mvar.get()).strip()
            info = MODEL_CHOICES.get(m, "eigene Modell-ID (nicht geprüft)")
            self.anthropic_model_info.set(f"{info}" + (" – Standard" if m == DEFAULT_MODEL else ""))

        mvar.trace_add("write", show_model)
        show_model()
        self.field(f, 3, "Denktiefe (effort):", "summary", "anthropic_effort", ["low", "medium", "high", "xhigh", "max", ""], width=12)
        ttk.Label(f, text="API-Schlüssel:").grid(row=4, column=0, sticky="w", **PAD)
        self.key_var = tk.StringVar(value="")
        ttk.Entry(f, textvariable=self.key_var, show="•", width=44).grid(row=4, column=1, sticky="we", **PAD)
        kb = ttk.Frame(f)
        kb.grid(row=5, column=0, columnspan=3, sticky="w", **PAD)
        ttk.Button(kb, text="Schlüssel speichern", command=self.save_key).pack(side="left", padx=2)
        ttk.Button(kb, text="Schlüssel löschen", command=self.delete_key).pack(side="left", padx=2)
        self.test_btn = ttk.Button(kb, text="Verbindung testen", command=self.test_anthropic)
        self.test_btn.pack(side="left", padx=2)
        self.key_status = tk.StringVar()
        ttk.Label(f, textvariable=self.key_status, wraplength=500).grid(row=6, column=0, columnspan=3, sticky="w", **PAD)
        self._show_key_status()

    def _show_key_status(self, extra: str = "") -> None:
        from callrec import apikey

        key, source = apikey.load_key()
        state = f"Schlüssel: {apikey.mask(key)} ({source})" if key else "Kein Schlüssel hinterlegt (Anthropic-Konsole > API Keys)."
        self.key_status.set(state + (f"\n{extra}" if extra else ""))

    def save_key(self) -> None:
        from callrec import apikey

        try:
            apikey.store_key(self.key_var.get())
        except apikey.ApiKeyError as exc:
            messagebox.showerror("API-Schlüssel", str(exc), parent=self.win)
            return
        self.key_var.set("")
        self._show_key_status("Gespeichert (Windows-DPAPI-verschlüsselt, nicht in config.toml).")

    def delete_key(self) -> None:
        from callrec import apikey

        apikey.delete_key()
        self._show_key_status("Gespeicherter Schlüssel gelöscht.")

    def test_anthropic(self) -> None:
        try:
            cfg = self.collect()
        except ConfigError as exc:
            self.key_status.set(str(exc))
            return
        typed = self.key_var.get().strip()
        if self.anthropic_factory is not None:
            provider = self.anthropic_factory(cfg, typed)
        else:
            from callrec import apikey
            from callrec.llm_anthropic import AnthropicProvider

            key = typed or apikey.load_key()[0]
            from callrec.llm_anthropic import TEST_TIMEOUT_S

            provider = AnthropicProvider(key, cfg.summary.anthropic_model, effort=cfg.summary.anthropic_effort,
                                         max_attempts=1, timeout_s=TEST_TIMEOUT_S)
        self.test_btn.state(["disabled"])
        self.key_status.set("Teste Verbindung zu api.anthropic.com … (sendet nur „Antworte nur mit: OK“, "
                            "höchstens ca. 20 s)")

        def done(res: Any) -> None:
            self.test_btn.state(["!disabled"])
            self._show_key_status(str(res))

        self._bg(provider.test_connection, done)

    def _provider(self) -> Any:
        cfg = self.collect()
        if self.provider_factory is not None:
            return self.provider_factory(cfg)
        from callrec.llm import make_provider

        return make_provider(cfg.summary)

    def _bg(self, work: Callable[[], Any], done: Callable[[Any], None]) -> None:
        def run() -> None:
            try:
                res: Any = work()
            except Exception as exc:  # shown to the user
                res = exc
            self._q.put(lambda: done(res))

        threading.Thread(target=run, name="settings-bg", daemon=True).start()

    def refresh_models(self) -> None:
        try:
            p = self._provider()
        except Exception as exc:
            self.status_var.set(str(exc))
            return
        self.status_var.set("Frage Modelle ab …")

        def done(res: Any) -> None:
            if isinstance(res, Exception):
                self.status_var.set(str(res))
                return
            models, version = res
            self.model_combo.configure(values=models)
            ver = f"Ollama-Version {version}. " if version else ""
            self.status_var.set(f"{ver}{len(models)} Modell(e) installiert: {', '.join(models) or '-'}")

        self._bg(lambda: (p.list_models(), p.version()), done)

    def pull_model(self) -> None:
        model = str(self.model_var.get()).strip()
        try:
            p = self._provider()
        except Exception as exc:
            self.status_var.set(str(exc))
            return
        if not p.can_pull:
            self.status_var.set("Dieser Anbieter unterstützt das Laden von Modellen nicht - bitte in dessen Oberfläche laden.")
            return
        if not model or not messagebox.askyesno(
            "Modell laden", f"Modell {model!r} jetzt herunterladen bzw. aktualisieren? (mehrere GB möglich)", parent=self.win
        ):
            return
        self.pull_btn.state(["disabled"])

        def progress(status: str, frac: float | None) -> None:
            def ui() -> None:
                self.status_var.set(status)
                if frac is not None:
                    self.progress.configure(value=frac)

            self._q.put(ui)

        def done(res: Any) -> None:
            self.pull_btn.state(["!disabled"])
            self.status_var.set(str(res) if isinstance(res, Exception) else f"Modell {model} ist aktuell.")
            if not isinstance(res, Exception):
                self.progress.configure(value=1.0)
                self.refresh_models()

        self._bg(lambda: p.pull(model, progress), done)

    def edit_prompts(self) -> None:
        edit_summary_prompts(self.win)

    def _handoff(self) -> None:
        t = self._tab("SharePoint")
        ttk.Label(t, text="Übergabe NUR der Zusammenfassung (nie Transkript, Audio oder Stimmprofile) - "
                  "immer nur auf Klick. Dieser Schritt verlässt bewusst den rein lokalen Bereich.",
                  wraplength=520, foreground="#b00020").grid(row=0, column=0, columnspan=3, sticky="w", **PAD)
        self.field(t, 1, "Verfahren:", "handoff", "mode", ["folder", "graph"])
        f = self.field(t, 2, "OneDrive-synchronisierter Ordner:", "handoff", "folder")
        ttk.Button(t, text="…", width=3, command=lambda: self._browse(f)).grid(row=2, column=2, **PAD)
        self.field(t, 3, "Graph: Laufwerks-ID der Bibliothek:", "handoff", "graph_drive_id")
        self.field(t, 4, "Graph: Ordner in der Bibliothek:", "handoff", "graph_folder")
        self.field(t, 5, "Graph: Berechtigung:", "handoff", "graph_scope", list(GRAPH_FILE_SCOPES))
        self.field(t, 6, "E-Mail-Adressen mit übergeben:", "handoff", "include_participant_emails")

    # -- actions ---------------------------------------------------------
    def save_as_preset(self) -> None:
        name = simpledialog.askstring("Preset speichern", "Name des Presets:", parent=self.win)
        if not name:
            return
        try:
            path = save_preset(self.collect(), name)
        except ConfigError as exc:
            messagebox.showerror("Preset", str(exc), parent=self.win)
            return
        messagebox.showinfo("Preset gespeichert", f"{path}\nAktivieren unter Allgemein > Aktives Preset.", parent=self.win)

    def do_save(self) -> None:
        from callrec.hotkey import HotkeyError, parse_hotkey

        try:
            cfg = self.collect()
            parse_hotkey(cfg.hotkey.toggle)
            from callrec.asr import nano

            why = nano.engine_choice_error(self.cfg.transcription.engine, cfg.transcription.engine)
            if why:
                raise ConfigError(why)
        except (ConfigError, HotkeyError) as exc:
            messagebox.showerror("Ungültige Einstellung", str(exc), parent=self.win)
            return
        if not self.confirm_cloud(cfg):
            return
        if not self.confirm_auto_handoff(cfg):
            return
        self.save_fn(cfg)
        self.apply_autostart()
        self.cfg = cfg
        self.saved = True
        messagebox.showinfo("Gespeichert", "Einstellungen gespeichert. Sie gelten für neue Verarbeitungen; "
                            "das Tastenkürzel nach einem Neustart des Programms.", parent=self.win)
        self.win.destroy()

    def apply_autostart(self) -> None:
        if self.autostart is None:
            return
        from callrec.autostart import settings_change

        change = settings_change(self._autostart_state, self._autostart_initial, bool(self.autostart_var.get()))
        if not change:
            return
        try:
            self.autostart.enable() if change == "enable" else self.autostart.disable()
        except OSError as exc:
            messagebox.showerror("Autostart", f"Autostart konnte nicht geändert werden: {exc}", parent=self.win)

    def confirm_auto_handoff(self, cfg: Config) -> bool:
        """Handing over without asking is an explicit choice: confirm it once when it is switched on."""
        from callrec.ui.settingsmodel import needs_auto_handoff_confirmation

        if not needs_auto_handoff_confirmation(self.cfg, cfg):
            return True
        return bool(messagebox.askyesno(
            "Ohne Rückfrage übergeben?",
            "Nach jeder Aufnahme wird dann ohne Rückfrage und ohne Vorschau die Zusammenfassung (nur sie) an den "
            "SharePoint-Ordner übergeben. Das gilt für alle künftigen Aufnahmen. Einschalten?",
            icon="warning", parent=self.win))

    def confirm_cloud(self, cfg: Config) -> bool:
        """Selecting Claude (Anthropic) needs an explicit confirmation; switching away revokes it."""
        from callrec.llm_anthropic import ANTHROPIC_SETTINGS_WARNING
        from callrec.ui.settingsmodel import needs_cloud_confirmation

        s = cfg.summary
        if s.provider != "anthropic":
            s.anthropic_transcripts_leave_this_computer_confirmed = False
            return True
        if not needs_cloud_confirmation(self.cfg, cfg):
            return True
        if not messagebox.askyesno("Transkripte an Anthropic senden?", ANTHROPIC_SETTINGS_WARNING,
                                   icon="warning", parent=self.win):
            return False
        s.anthropic_transcripts_leave_this_computer_confirmed = True
        return True

    def run(self) -> bool:
        self.win.attributes("-topmost", True)
        self.win.grab_set()
        self.root.wait_window(self.win)
        return self.saved


def edit_settings(root: tk.Misc, cfg: Config, mic_names: list[str], render_names: list[str],
                  save: Callable[[Config], None], provider_factory: Callable[[Config], Any] | None = None,
                  initial_tab: str = "", autostart: Any = None) -> bool:
    return SettingsDialog(root, cfg, mic_names, render_names, save, provider_factory, initial_tab=initial_tab,
                          autostart=autostart).run()


__all__ = ["SettingsDialog", "edit_settings", "edit_text_file"]

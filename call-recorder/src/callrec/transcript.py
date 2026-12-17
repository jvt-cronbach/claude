"""Merge both tracks chronologically and render transcript.md."""

from __future__ import annotations

from datetime import datetime

from callrec.models import SELF_SPEAKER_ID, Person, SpeakerInfo, Utterance
from callrec.speakers.assign import UNKNOWN as UNKNOWN_SPEAKER_ID

WEEKDAYS = ["Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag", "Sonntag"]


def fmt_ts(seconds: float, fmt: str = "hh:mm:ss") -> str:
    s = max(0, int(seconds))
    if fmt == "mm:ss":
        return f"{s // 60:02d}:{s % 60:02d}"
    if fmt == "none":
        return ""
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _prefix(start: float, fmt: str) -> str:
    ts = fmt_ts(start, fmt)
    return f"[{ts}] " if ts else ""


def merge_utterances(*tracks: list[Utterance], join_gap: float | None = 1.5) -> list[Utterance]:
    """Merge utterance lists by start time; fuse adjacent same-speaker utterances (None = never)."""
    allu = sorted((u for t in tracks for u in t), key=lambda u: (u.start, u.end, u.speaker))
    out: list[Utterance] = []
    for u in allu:
        if join_gap is not None and out and out[-1].speaker == u.speaker and u.start - out[-1].end <= join_gap:
            prev = out[-1]
            out[-1] = Utterance(prev.start, max(prev.end, u.end), prev.speaker, f"{prev.text} {u.text}".strip(), prev.track)
        else:
            out.append(u)
    return out


def display_names(speakers: dict[str, SpeakerInfo]) -> dict[str, str]:
    return {sid: info.display for sid, info in speakers.items()}


def render_lines(
    utterances: list[Utterance], speakers: dict[str, SpeakerInfo], ts_format: str = "hh:mm:ss", join_gap: float | None = 1.5
) -> list[str]:
    names = display_names(speakers)
    lines = []
    for u in merge_by_name(utterances, names, join_gap):
        lines.append(f"{_prefix(u.start, ts_format)}{names.get(u.speaker, u.speaker)}: {u.text}")
    return lines


def merge_by_name(utterances: list[Utterance], names: dict[str, str], join_gap: float | None = 1.5) -> list[Utterance]:
    """After assignment two clusters may carry the same name - fuse them for display."""
    out: list[Utterance] = []
    for u in sorted(utterances, key=lambda u: (u.start, u.end)):
        name = names.get(u.speaker, u.speaker)
        if join_gap is not None and out and names.get(out[-1].speaker, out[-1].speaker) == name and u.start - out[-1].end <= join_gap:
            prev = out[-1]
            out[-1] = Utterance(prev.start, max(prev.end, u.end), prev.speaker, f"{prev.text} {u.text}".strip(), prev.track)
        else:
            out.append(u)
    return out


def speaker_lists(utterances: list[Utterance], speakers: dict[str, SpeakerInfo]) -> tuple[list[str], list[SpeakerInfo], list[SpeakerInfo]]:
    """(names that speak in the transcript, unassigned speakers with text, speakers without any text).

    Diarization sometimes finds a "speaker" whose turns are too short to carry a transcribed word.
    Such a speaker is not listed as speaking and not asked to be assigned in the header; it is
    named once as "ohne Text" so the numbering (Sprecher 1 ... n) stays explainable.
    """
    names = display_names(speakers)
    spoken_ids = list(dict.fromkeys(u.speaker for u in utterances))
    spoken: list[str] = []
    for sid in spoken_ids:
        n = names.get(sid, sid)
        if n not in spoken:
            spoken.append(n)
    internal = (SELF_SPEAKER_ID, UNKNOWN_SPEAKER_ID)
    # short fragments (SpeakerInfo.minor) are never "open"; their text reads "Unklar" or went to a person
    unassigned = [s for s in speakers.values() if not s.name and not s.minor and s.id not in internal and s.id in spoken_ids]
    silent = [s for s in speakers.values() if s.id not in internal and not s.minor and s.id not in spoken_ids
              and s.display not in spoken]
    return spoken, unassigned, silent


def _auto_named(speakers: dict[str, SpeakerInfo], spoken_ids: set[str]) -> list[SpeakerInfo]:
    """Voices with text named automatically and not (yet) confirmed or assigned by the user."""
    return [s for s in speakers.values() if s.source == "auto" and s.name and not s.minor and s.id in spoken_ids]


def auto_name_notes(speakers: dict[str, SpeakerInfo], spoken_ids: set[str]) -> list[str]:
    """ "Anna Müller (einzige weitere Person des Termins, ohne Stimmvergleich)" per automatically named voice."""
    from callrec.speakers.identify import RULE_TEXT

    out = []
    for s in _auto_named(speakers, spoken_ids):
        ev = f"Stimmähnlichkeit {s.score:.2f}" if s.score is not None else "ohne Stimmvergleich"
        out.append(f"{s.name} ({RULE_TEXT.get(s.rule, s.rule or 'Stimmprofil')}, {ev}"
                   + (", unsicher – bitte bestätigen" if s.needs_confirmation else "") + ")")
    return out


def unreviewed_auto_names(speakers: dict[str, SpeakerInfo], spoken_ids: set[str]) -> list[str]:
    """The names of :func:`auto_name_notes` (the same voices as "Automatisch benannt" in the transcript header),
    once each: what the summary document marks as "automatisch zugeordnet, nicht geprüft"."""
    return list(dict.fromkeys(s.name for s in _auto_named(speakers, spoken_ids)))


# 0.5.2: one line in the head of summary.md (written by the program, never by the language model) - the hand-over
# to SharePoint carries it in its own header
UNREVIEWED_PREFIX = "**Sprecher:** automatisch zugeordnet, nicht geprüft: "


def unreviewed_line(names: list[str]) -> str:
    return UNREVIEWED_PREFIX + ", ".join(names) if names else ""


def render_markdown(
    title: str,
    start: datetime | None,
    duration_s: float,
    participants: list[Person],
    utterances: list[Utterance],
    speakers: dict[str, SpeakerInfo],
    model_note: str = "",
    ts_format: str = "hh:mm:ss",
    join_gap: float | None = 1.5,
    version_note: str = "",
    language_note: str = "",
    warnings: list[str] | None = None,
    self_line: str = "",
    capture_notes: list[str] | None = None,
    missing_notes: list[str] | None = None,
    auto_notes: list[str] | None = None,
    info_notes: list[str] | None = None,
) -> str:
    names = display_names(speakers)
    parts = [f"# Transkript: {title}", ""]
    for note in missing_notes or []:  # 0.4.3: first, so nobody reads a one-sided transcript as complete
        parts.append(f"- **Achtung – Aufnahme unvollständig:** {note}")
    if start is not None:
        parts.append(f"- **Datum:** {WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y, %H:%M} Uhr")
    parts.append(f"- **Dauer:** {fmt_ts(duration_s)}")
    if participants:
        parts.append("- **Eingeladen:** " + ", ".join(p.display for p in participants))
    spoken, unassigned, silent = speaker_lists(utterances, speakers)
    if spoken:
        parts.append("- **Sprechende:** " + ", ".join(spoken))
    if auto_notes:
        # 0.5.2: every automatic name stays visibly automatic, with its rule and evidence
        parts.append("- **Automatisch benannt:** " + "; ".join(auto_notes)
                     + " – korrigieren: „Sprecher zuordnen“ (ein Klick).")
    if self_line:
        parts.append(f"- **Eigene Spur:** {self_line}")
    for note in capture_notes or []:
        parts.append(f"- **Mikrofon prüfen:** {note}")
    for note in info_notes or []:
        parts.append(f"- **Eigene Spur bereinigt:** {note}")
    if unassigned:
        parts.append(
            "- **Hinweis:** " + ", ".join(s.label for s in unassigned)
            + " noch nicht zugeordnet (Hauptfenster: „Sprecher zuordnen“)."
        )
    if silent:
        parts.append("- **Ohne Text:** " + ", ".join(s.display for s in silent)
                     + " (nur sehr kurze Sprechabschnitte erkannt, kein Text zugeordnet).")
    if language_note:
        parts.append(f"- **Sprache:** {language_note}")
    for w in warnings or []:
        parts.append(f"- **Warnung:** {w}. Bitte die Stelle anhören und ggf. neu transkribieren "
                     "(Hauptfenster: „Neu transkribieren …“ bzw. callrec retranscribe <Ordner> --language …).")
    if model_note:
        parts.append(f"- **Erstellt lokal mit:** {model_note}")
    if version_note:
        parts.append(f"- **Version:** {version_note}")
    parts += ["", "---", ""]
    for u in merge_by_name(utterances, names, join_gap):
        ts = fmt_ts(u.start, ts_format)
        head = f"[{ts}] {names.get(u.speaker, u.speaker)}" if ts else names.get(u.speaker, u.speaker)
        parts.append(f"**{head}:** {u.text}")
        parts.append("")
    if not utterances:
        parts.append("_Keine Sprache erkannt._")
        parts.append("")
    return "\n".join(parts)

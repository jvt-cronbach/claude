"""Hand-over of a recording's SUMMARY (and nothing else) to a SharePoint folder.

This is the one place where data deliberately leaves the "local only" boundary,
and it only ever happens on an explicit user action.

Structural guarantee: targets receive bytes that can only be produced from a
:class:`SummaryDocument`. A SummaryDocument can only be created by
:func:`build_summary_document`, which reads ``summary.md`` and a few header fields
from meta.json (title, date, duration, participant names, consent confirmation, summary
provider/model/version - also as a YAML front matter block) - never the
transcript, audio, utterances, speaker data, voice profiles or meta.json itself. The line
"automatisch zugeordnet, nicht geprüft" comes from the head of ``summary.md`` itself (written with it).
:func:`hand_over` rejects anything that is not exactly a SummaryDocument.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from callrec.models import Person
from callrec.paths import cloud_sync_root_for
from callrec.recording import Recording
from callrec.transcript import UNREVIEWED_PREFIX, WEEKDAYS

log = logging.getLogger(__name__)

_FACTORY_KEY = object()  # only build_summary_document holds this
GRAPH = "https://graph.microsoft.com/v1.0"


HANDOFF_WARNING = (
    "Dieser Schritt verlässt bewusst den rein lokalen Bereich: Die unten angezeigte Datei wird nach "
    "SharePoint übertragen. Übergeben wird ausschließlich die Zusammenfassung mit kurzem Kopf - "
    "kein Transkript, keine Audiodaten, keine Stimmprofile, keine Metadaten-Datei."
)


class HandoffError(RuntimeError):
    pass


@dataclass(frozen=True)
class SummaryDocument:
    filename: str
    markdown: str
    summary_version: int | None
    source_file: str  # always "summary.md"
    _key: Any = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._key is not _FACTORY_KEY:
            raise TypeError("SummaryDocument kann nur über build_summary_document() erzeugt werden")

    @property
    def data(self) -> bytes:
        return self.markdown.encode("utf-8")

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


def _fmt_date(rec: Recording) -> str:
    start = rec.started_at()
    if start is None:
        return "-"
    dur = rec.duration()
    text = f"{WEEKDAYS[start.weekday()]}, {start:%d.%m.%Y, %H:%M}"
    if dur:
        from datetime import timedelta

        text += f"–{(start + timedelta(seconds=dur)):%H:%M}"
    return text + " Uhr"


def _strip_own_header(summary_md: str) -> str:
    """Drop the '# Zusammenfassung: ...' title line (the hand-over has its own header)."""
    lines = summary_md.splitlines()
    if lines and lines[0].startswith("# "):
        lines = lines[1:]
    return "\n".join(lines).strip()


HEAD_LINES = 6  # title, blank, note, blank, the speaker line: never searched for inside the generated text


def _take_unreviewed(summary_md: str) -> tuple[str, str]:
    """(summary without the "automatisch zugeordnet, nicht geprüft" line of its head, that line or "")."""
    lines = summary_md.splitlines()
    for i, line in enumerate(lines[:HEAD_LINES]):
        if line.startswith(UNREVIEWED_PREFIX):
            rest = lines[:i] + lines[i + 2 if i + 1 < len(lines) and not lines[i + 1].strip() else i + 1:]
            return "\n".join(rest), line
    return summary_md, ""


FRONT_MATTER_SCHEMA = 1


def _yaml_str(value: Any) -> str:
    """Double-quoted YAML scalar (JSON string syntax is valid YAML)."""
    return json.dumps(str(value), ensure_ascii=False)


def front_matter(rec: Recording, names: list[str], meta: dict[str, Any], version: int | None) -> str:
    """Small YAML block so an assistant can identify and de-duplicate calls (same recording_id = same call)."""
    start = rec.started_at()
    dur = rec.duration()
    llm = (meta.get("processing") or {}).get("summary") or {}
    lines = [
        "---",
        f"callrec_summary: {FRONT_MATTER_SCHEMA}",
        f"recording_id: {_yaml_str(rec.folder.name)}",
        f"title: {_yaml_str(rec.title())}",
        f"date: {_yaml_str(f'{start:%Y-%m-%d}') if start else 'null'}",
        f"start_time: {_yaml_str(f'{start:%H:%M}') if start else 'null'}",
        f"started_at: {_yaml_str(start.isoformat(timespec='seconds')) if start else 'null'}",
        f"duration_min: {round(dur / 60) if dur else 'null'}",
        "participants:" + ("" if names else " []"),
        *[f"  - {_yaml_str(n)}" for n in names],
        f"summary_provider: {_yaml_str(llm['provider']) if llm.get('provider') else 'null'}",
        f"summary_model: {_yaml_str(llm.get('served_model') or llm['model']) if llm.get('model') else 'null'}",
        f"summary_version: {version if version else 'null'}",
        "---",
        "",
    ]
    return "\n".join(lines)


def build_summary_document(rec: Recording, include_emails: bool = False) -> SummaryDocument:
    if not rec.summary_path.exists():
        raise HandoffError("Für diese Aufnahme gibt es noch keine Zusammenfassung.")
    summary = rec.summary_path.read_text(encoding="utf-8")
    if not summary.startswith("# Zusammenfassung"):
        raise HandoffError("summary.md hat nicht das erwartete Format - Übergabe abgebrochen.")
    summary, unreviewed = _take_unreviewed(summary)
    meta = rec.load_meta()
    consent = meta.get("consent") or {}
    people: list[Person] = rec.participants()
    names = [f"{p.name} <{p.email}>" if include_emails and p.email and p.email != p.name else p.display for p in people]
    try:
        confirmed = datetime.fromisoformat(consent["confirmed_at"]).strftime("%d.%m.%Y, %H:%M Uhr")
        who = consent.get("confirmed_by") or "den Aufnehmenden"
        if consent.get("mode") == "ask" or consent.get("confirmed") is not True:
            # mode "ask": no confirmation was requested, so none is claimed here
            consent_line = (
                f"Aufnahme gestartet am {confirmed} durch {who}; Hinweis auf die erforderliche "
                "Zustimmung aller Teilnehmenden wurde angezeigt."
            )
        else:
            consent_line = f"Aufnahme mit Einwilligung aller Teilnehmenden (bestätigt am {confirmed} durch {who})."
    except (KeyError, ValueError):
        consent_line = "Einwilligungsbestätigung nicht auffindbar."
    versions = (meta.get("versions") or {}).get("summary") or []
    version = int(versions[-1]["version"]) if versions else None
    llm = (meta.get("processing") or {}).get("summary") or {}
    version_txt = f" v{version}" if version else ""
    model = llm.get("served_model") or llm.get("model")
    via = " über die Anthropic-API" if llm.get("provider") == "anthropic" else ""
    model_txt = f" (erstellt mit {model}{via})" if model else ""
    header = [
        front_matter(rec, names, meta, version),
        f"# {rec.title()}",
        "",
        f"- **Datum:** {_fmt_date(rec)}",
        f"- **Teilnehmende:** {', '.join(names) if names else '-'}",
        *([f"- {unreviewed}"] if unreviewed else []),
        f"- **Aufnahme:** {consent_line}",
        f"- **Quelle:** CallRecorder-Zusammenfassung{version_txt}{model_txt}. "
        "Enthält kein Transkript und keine Audiodaten.",
        "",
        "---",
        "",
    ]
    return SummaryDocument(
        filename=f"{rec.folder.name}.md",
        markdown="\n".join(header) + _strip_own_header(summary) + "\n",
        summary_version=version,
        source_file="summary.md",
        _key=_FACTORY_KEY,
    )


class HandoffTarget(Protocol):
    mode: str

    def describe(self) -> str: ...

    def put(self, filename: str, data: bytes) -> str: ...


class FolderTarget:
    """Copy into a local folder that OneDrive syncs with a SharePoint library."""

    mode = "folder"

    def __init__(self, folder: Path) -> None:
        if str(folder).strip() in ("", "."):
            raise HandoffError("Kein Übergabeordner eingestellt (Einstellungen > SharePoint).")
        self.folder = Path(folder).expanduser()

    def describe(self) -> str:
        return str(self.folder)

    def is_cloud_synced(self) -> bool:
        return cloud_sync_root_for(self.folder) is not None

    def put(self, filename: str, data: bytes) -> str:
        if not self.folder.is_dir():
            raise HandoffError(f"Übergabeordner existiert nicht: {self.folder}")
        target = self.folder / filename
        tmp = self.folder / f".{filename}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(target)
        return str(target)


class GraphTarget:
    """Upload via Microsoft Graph: PUT /drives/{drive-id}/root:/{folder}/{file}:/content."""

    mode = "graph"

    def __init__(self, drive_id: str, folder: str, token_provider: Any, session: Any = None, timeout: float = 30.0) -> None:
        if not drive_id.strip():
            raise HandoffError("handoff.graph_drive_id ist leer (siehe README).")
        self.drive_id = drive_id.strip()
        self.folder = folder.strip().strip("/")
        self.token_provider = token_provider
        self.timeout = timeout
        if session is None:
            import requests

            session = requests.Session()
        self.session = session

    def describe(self) -> str:
        return f"SharePoint (Graph) Laufwerk {self.drive_id[:12]}…/{self.folder}"

    def url_for(self, filename: str) -> str:
        parts = [p for p in self.folder.split("/") if p] + [filename]
        path = "/".join(quote(p, safe="") for p in parts)
        return f"{GRAPH}/drives/{quote(self.drive_id, safe='!')}/root:/{path}:/content"

    def put(self, filename: str, data: bytes) -> str:
        token = self.token_provider()
        if not token:
            raise HandoffError("Keine Berechtigung für den Datei-Upload erhalten.")
        r = self.session.put(
            self.url_for(filename),
            data=data,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "text/plain"},
            timeout=self.timeout,
        )
        if r.status_code >= 400:
            raise HandoffError(f"Upload fehlgeschlagen ({r.status_code}): {str(r.text)[:300]}")
        try:
            return str(r.json().get("webUrl") or self.url_for(filename))
        except ValueError:
            return self.url_for(filename)


def hand_over(doc: SummaryDocument, target: HandoffTarget) -> dict[str, Any]:
    """Write one SummaryDocument to the target. Nothing else can be passed in."""
    if type(doc) is not SummaryDocument:  # noqa: E721 - exact type on purpose, no subclasses
        raise TypeError("Übergeben werden kann ausschließlich eine Zusammenfassung (SummaryDocument).")
    location = target.put(doc.filename, doc.data)
    return {
        "at": datetime.now(UTC).astimezone().isoformat(timespec="seconds"),
        "mode": target.mode,
        "target": target.describe(),
        "location": location,
        "file": doc.filename,
        "summary_version": doc.summary_version,
        "sha256": doc.sha256,
    }


def handoff_summary(
    rec: Recording, target: HandoffTarget, include_emails: bool = False, expected_sha256: str | None = None,
    note: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Hand over the summary. With ``expected_sha256`` (the document the user was shown),
    nothing is sent if summary.md or the header changed in the meantime (e.g. a
    re-summarisation finished while the preview was open)."""
    doc = build_summary_document(rec, include_emails)
    if expected_sha256 is not None and doc.sha256 != expected_sha256:
        raise HandoffError(
            "Die Zusammenfassung hat sich seit der Vorschau geändert - bitte die Übergabe erneut öffnen und prüfen."
        )
    entry = hand_over(doc, target)
    if note:
        entry.update({k: v for k, v in note.items() if k not in entry})
    history = list(rec.load_meta().get("handoffs") or [])
    history.append(entry)
    rec.update_meta(["handoffs"], history)
    log.info("Zusammenfassung übergeben: %s -> %s", rec.folder.name, entry["location"])
    return entry


def last_handoff(rec: Recording) -> dict[str, Any] | None:
    h = rec.load_meta().get("handoffs") or []
    return h[-1] if h else None


def build_target(cfg: Any, graph_token: Any = None) -> HandoffTarget:
    h = cfg.handoff
    if h.mode == "graph":
        return GraphTarget(h.graph_drive_id, h.graph_folder, graph_token)
    return FolderTarget(Path(h.folder))

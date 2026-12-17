"""Bulk repair of recordings made while the calendar list was stale (up to 0.5.1).

While CallRecorder ran for days in the notification area, the start dialog could offer an event of an
earlier day; such recordings carry that event's title and participants - and the participant-based
speaker rules then used the wrong people. "Termine neu zuordnen und Sprecher neu erkennen" (CLI:
``callrec speakers rebind --from ... --to ...``) looks up, with the calendar of 0.5.1, the event that
really overlaps each recording of a date range, shows a preview, backs up the voice profiles and the
speaker data, then replaces event and participants and re-runs the speaker recognition. People you
added by hand (at the start, via "Teilnehmende bearbeiten" or in the speaker assignment) stay; your own
assignments are never changed; an event you assigned yourself ("Termin zuordnen") and recordings already
reduced or being deleted by the retention are left as they are.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from callrec.models import Person


@dataclass
class Change:
    rec: Any
    when: str
    old_subject: str
    old_participants: int
    new_event: Any  # CalendarEvent or None (= no event overlaps: the stale one is removed)
    why: str

    def line(self) -> str:
        new = (f"„{self.new_event.subject}“ ({len(self.new_event.participants())} Teilnehmende)"
               if self.new_event is not None else "ohne Termin")
        return f"{self.when}: „{self.old_subject}“ ({self.old_participants}) → {new} – {self.why}"


@dataclass
class RebindPlan:
    changes: list[Change] = field(default_factory=list)
    checked: int = 0
    notes: list[str] = field(default_factory=list)

    def lines(self) -> list[str]:
        out = [f"{self.checked} Aufnahme(n) im Zeitraum geprüft, {len(self.changes)} mit falschem Termin."]
        return out + [c.line() for c in self.changes] + self.notes


def _in_range(rec: Any, start: date, end: date) -> bool:
    st = rec.started_at()
    return st is not None and start <= st.astimezone().date() <= end


def plan(recordings: list[Any], calendar: Any, start: date, end: date) -> RebindPlan:
    """``calendar``: :class:`callrec.calendar.service.CalendarService` (``events_for_recording``)."""
    from callrec.calendar.selection import demotion
    from callrec.speakers.report import stale_event

    rp = RebindPlan()
    for rec in recordings:
        if not _in_range(rec, start, end):
            continue
        rp.checked += 1
        try:
            meta = rec.load_meta()
        except (OSError, ValueError):
            continue
        ev = meta.get("event")
        if not isinstance(ev, dict) or not stale_event(meta):
            continue
        st = rec.started_at()
        assert st is not None
        if (meta.get("event_assigned") or {}).get("by") == "user":
            # "Termin zuordnen": your own choice, even if it is an event of another day - never overridden
            rp.notes.append(f"{st:%d.%m.%Y %H:%M}: Termin selbst zugeordnet – unverändert.")
            continue
        from callrec.retention import pending_scope, removed_scope

        if removed_scope(meta) or pending_scope(meta):
            # reduced or being deleted by the retention: nothing is written into it any more
            rp.notes.append(f"{st:%d.%m.%Y %H:%M}: Aufnahme bereits (teilweise) gelöscht – unverändert.")
            continue
        try:
            found = calendar.events_for_recording(st, st + timedelta(seconds=max(rec.duration(), 60.0)))
        except Exception as exc:  # noqa: BLE001 - offline / not signed in: reported, nothing changes
            rp.notes.append(f"{st:%d.%m.%Y %H:%M}: Kalender nicht abrufbar ({exc}) – unverändert.")
            continue
        lo, hi = st - timedelta(minutes=15), st + timedelta(seconds=max(rec.duration(), 60.0)) + timedelta(minutes=15)
        best = next((e for e in found if not demotion(e) and e.start <= hi and e.end >= lo), None)
        if best is not None and best.id == ev.get("id"):
            continue
        rp.changes.append(Change(rec, f"{st:%d.%m.%Y %H:%M}", str(ev.get("subject") or ""),
                                 len(meta.get("participants") or []), best,
                                 "Termin eines anderen Tages" if best is not None else
                                 "Termin eines anderen Tages, zur Aufnahmezeit kein Termin"))
    return rp


def apply(store: Any, rp: RebindPlan, rerun: Any) -> list[str]:
    """Back up, replace event and participants, re-run the speaker recognition (``rerun(rec)``)."""
    from callrec.speakers import backup

    if not rp.changes:
        return ["Keine Änderung nötig."]
    backup.create(store, [c.rec for c in rp.changes], f"Termine neu zuordnen ({len(rp.changes)} Aufnahmen)")
    out = []
    for c in rp.changes:
        rec = c.rec
        meta = rec.load_meta()
        old = [Person.from_dict(p) for p in meta.get("participants") or []]
        # entered by hand (at the start, "Teilnehmende bearbeiten": "manual"; in the speaker assignment: "assigned"):
        # your own data, kept
        by_hand = [p for p in old if p.role in ("assigned", "manual")]
        new = list(c.new_event.participants()) if c.new_event is not None else []
        keys = {p.key() for p in new}
        new += [p for p in by_hand if p.key() not in keys]
        rec.update_meta(["event_stale"], {"event": meta.get("event"), "participants": [p.to_dict() for p in old],
                                          "replaced_at": datetime.now().astimezone().isoformat(timespec="seconds")})
        rec.update_meta(["event"], c.new_event.to_dict() if c.new_event is not None else None)
        rec.update_meta(["participants"], [p.to_dict() for p in new])
        rec.update_meta(["event_assigned"], {"at": datetime.now().astimezone().isoformat(timespec="seconds"),
                                             "event_id": c.new_event.id if c.new_event is not None else "",
                                             "by": "rebind"})
        if c.new_event is not None and rec.title() == c.old_subject and c.new_event.subject.strip():
            from callrec.library import rename_recording

            rename_recording(rec, c.new_event.subject)
        if rec.speakers_path.exists():
            rerun(rec)
        out.append(c.line())
    out.append("Vorher wurde eine Sicherung angelegt („Sicherung wiederherstellen“).")
    return out

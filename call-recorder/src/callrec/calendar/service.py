"""Combines Graph, an on-disk snapshot of today's events and .ics imports.

0.5.1 - "today" is always the current local day at the time of use:

* every list (home view, event picker, start dialog, reminders) is built from :meth:`CalendarService.view`
  / :meth:`today` / :meth:`refresh`, which compute the day window from the clock *now*;
* the snapshot (memory and ``calendar_cache.json``) carries its fetch time and the day it covers;
  events of another day are never offered as today's (an old 0.5.0 cache - a bare list - has no day
  and is ignored);
* every failed refresh is recorded with its kind (``signin``, ``network``, ``throttled``, ``forbidden``,
  ``server``, ``error``) and a German reason, and the views say so ("Stand: Mo 14:02 – …");
* a snapshot older than :data:`STALE_AFTER` after a failed refresh is *stale*: shown with its age and a
  warning. Only events of another day never name a new recording; today's events from a failed refresh
  still do when they match the time window (offline for an hour in the train), with the "Stand" as a
  warning in the start dialog;
* one refresh at a time (a caller that waited for a running refresh takes its result); the start of a
  recording waits for it at most :data:`START_WAIT_S` (a hanging network must not hold the start dialog).
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Protocol

from callrec.calendar.ics import load_ics_file
from callrec.calendar.selection import (
    candidate_events,
    demotion,
    events_for_recording,
    local_day,
    nearest_event,
    select_current_event,
)
from callrec.models import CalendarEvent, Person

log = logging.getLogger(__name__)

STALE_AFTER = timedelta(minutes=15)  # after a failed refresh: older than this = "stale" (shown with its age)
FRESH_FOR = timedelta(minutes=5)  # today(): a successful snapshot of today younger than this is reused
RETRY_FAILED_AFTER = timedelta(seconds=60)  # today(): no new attempt this soon after a failed one
START_WAIT_S = 5.0  # suggest(): wait at most this long for the refresh, then use today's snapshot
WEEKDAYS = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")
NO_EVENT_HINT = "Ohne Termin starten – den Termin später über „Termin zuordnen“ zuweisen."


class CalendarSource(Protocol):
    def calendar_view(self, start: datetime, end: datetime) -> list[CalendarEvent]: ...

    def get_me(self) -> Person: ...


@dataclass
class Suggestion:
    event: CalendarEvent | None
    participants: list[Person] = field(default_factory=list)
    message: str = ""  # info for the UI, e.g. why Graph was not used
    source: str = "manual"  # graph | cache | ics | manual
    # 0.4.3 pre-flight: "Mikrofon: …, Gegenseite: … (Teams gibt hier aus)" and a mismatch warning
    devices: str = ""
    device_warning: str = ""
    # 0.5.1: the calendar could not be refreshed (the start dialog shows ``message`` as a warning)
    stale: bool = False


@dataclass
class CalendarStatus:
    """Outcome of the refreshes (diagnostics, the views' messages, the re-sign-in notice)."""

    ok: bool | None = None  # outcome of the most recent refresh; None = none yet
    kind: str = ""  # of the last failure: signin | network | throttled | forbidden | server | error
    reason: str = ""  # German, of the last failure
    reauth: bool = False  # Microsoft wants an interactive sign-in again
    last_ok_at: datetime | None = None
    last_fail_at: datetime | None = None
    retry_at: datetime | None = None  # throttled: not before
    window: tuple[datetime, datetime] | None = None  # day window of the last refresh
    count: int = 0  # events of the last successful refresh
    refreshes: int = 0
    failures: int = 0  # consecutive
    trigger: str = ""  # what started the last refresh
    reauth_notified: str = ""  # ISO date of the last "Erneut anmelden" notice (once per day)

    def to_dict(self) -> dict[str, Any]:
        def ts(d: datetime | None) -> str:
            return d.isoformat(timespec="seconds") if d is not None else ""

        return {"ok": self.ok, "kind": self.kind, "reason": self.reason, "reauth": self.reauth,
                "last_ok_at": ts(self.last_ok_at), "last_fail_at": ts(self.last_fail_at),
                "retry_at": ts(self.retry_at),
                "window": [ts(self.window[0]), ts(self.window[1])] if self.window else [],
                "count": self.count, "refreshes": self.refreshes, "failures": self.failures,
                "trigger": self.trigger, "reauth_notified": self.reauth_notified}

    @staticmethod
    def from_dict(d: dict[str, Any]) -> CalendarStatus:
        def ts(v: Any) -> datetime | None:
            try:
                return datetime.fromisoformat(str(v)) if v else None
            except ValueError:
                return None

        win = d.get("window") or []
        lo, hi = (ts(win[0]), ts(win[1])) if len(win) == 2 else (None, None)
        return CalendarStatus(ok=d.get("ok") if isinstance(d.get("ok"), bool) else None, kind=str(d.get("kind") or ""),
                              reason=str(d.get("reason") or ""), reauth=bool(d.get("reauth")),
                              last_ok_at=ts(d.get("last_ok_at")), last_fail_at=ts(d.get("last_fail_at")),
                              retry_at=ts(d.get("retry_at")), window=(lo, hi) if lo and hi else None,
                              count=int(d.get("count") or 0), refreshes=int(d.get("refreshes") or 0),
                              failures=int(d.get("failures") or 0), trigger=str(d.get("trigger") or ""),
                              reauth_notified=str(d.get("reauth_notified") or ""))


@dataclass
class _Snapshot:
    fetched_at: datetime
    day: date  # the local day the events were fetched for
    events: list[CalendarEvent]


@dataclass
class DayView:
    """Today's events as the UI may show them, with how current they are."""

    events: list[CalendarEvent]  # only events of ``day`` (never of another day)
    day: date
    source: str  # graph | cache | manual
    fetched_at: datetime | None  # of the snapshot the events (or the "Stand") come from
    stale: bool  # not current: must not name a new recording, shown with its age
    ok: bool | None  # the most recent refresh worked (None: none yet)
    message: str  # German, "" when everything is fine and there are events
    status: CalendarStatus
    connected: bool = True
    stand: str = ""  # "Mo 14:02" of ``fetched_at`` ("" when never fetched)


def classify(exc: BaseException) -> tuple[str, str, bool, float | None]:
    """(kind, German reason, re-sign-in needed, retry after seconds) of a failed refresh."""
    kind = str(getattr(exc, "kind", "") or "")
    reauth = bool(getattr(exc, "reauth", False))
    retry = getattr(exc, "retry_after", None)
    if not kind:
        try:
            import requests

            if isinstance(exc, requests.RequestException):
                kind = "network"
        except ImportError:  # pragma: no cover
            pass
        if isinstance(exc, (ConnectionError, TimeoutError)):
            kind = "network"
    kind = kind or "error"
    text = str(exc).strip() or exc.__class__.__name__
    if kind == "signin":
        reason = ("Die Anmeldung bei Microsoft ist abgelaufen – bitte erneut anmelden." if reauth
                  else "Nicht bei Microsoft angemeldet – bitte anmelden.")
    elif kind == "network":
        reason = "Kalender nicht erreichbar – keine Verbindung zu Microsoft (Netzwerk oder VPN prüfen)."
    elif kind == "throttled":
        reason = "Microsoft bremst die Kalenderabfragen gerade."
    elif kind == "forbidden":
        reason = text
    elif kind == "server":
        reason = "Der Microsoft-Kalender antwortet gerade nicht (Störung bei Microsoft)."
    else:
        reason = f"Kalender nicht verfügbar ({text})."
    return kind, reason, reauth, float(retry) if isinstance(retry, (int, float)) else None


class CalendarService:
    def __init__(
        self,
        source: CalendarSource | None,
        cache_file: Path,
        tolerance_before: timedelta,
        tolerance_after: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        local_tz: tzinfo | None = None,
        auth: Any = None,
    ) -> None:
        self.local_tz = local_tz  # None = the PC's zone (tests pass Europe/Berlin)
        self.source = source
        self.cache_file = cache_file
        self.tol_before = tolerance_before
        self.tol_after = tolerance_after
        self.clock = clock
        self.auth = auth  # GraphAuth (diagnostics only); None without Microsoft sign-in
        self.status = CalendarStatus()
        self._snap: _Snapshot | None = None
        self._loaded = False
        self._refresh_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._seq = 0
        self.listeners: list[Callable[[DayView], None]] = []

    # -- day ------------------------------------------------------------
    def local_date(self, now: datetime | None = None) -> date:
        now = now or self.clock()
        return (now.astimezone(self.local_tz) if self.local_tz is not None else now.astimezone()).date()

    def day_window(self, now: datetime | None = None) -> tuple[datetime, datetime]:
        """Local midnight to midnight of the day of ``now`` (computed at the time of use)."""
        return local_day(now or self.clock(), self.local_tz)

    def stand_label(self, moment: datetime | None, now: datetime | None = None) -> str:
        """ "14:02" today, "Mo 14:02" on another day."""
        if moment is None:
            return ""
        local = moment.astimezone(self.local_tz) if self.local_tz is not None else moment.astimezone()
        days = (self.local_date(now) - local.date()).days
        if days == 0:
            return f"{local:%H:%M}"
        if 0 < days < 7:
            return f"{WEEKDAYS[local.weekday()]} {local:%H:%M}"
        return f"{WEEKDAYS[local.weekday()]} {local:%d.%m. %H:%M}"

    def usable_for_new_recording(self, ev: CalendarEvent, now: datetime | None = None) -> bool:
        """May a recording starting ``now`` be named after ``ev`` / get its participants? Only an
        event of today's local day (it touches today's window; a meeting running across midnight counts)."""
        now = now or self.clock()
        lo, hi = self.day_window(now)
        return ev.end > lo - self.tol_after and ev.start < hi + self.tol_before

    def vet(self, suggestion: Suggestion, now: datetime | None = None) -> Suggestion:
        """The last gate before the start dialog: an event not of today never names a new recording."""
        ev = suggestion.event
        if ev is None or suggestion.source == "ics" or self.usable_for_new_recording(ev, now):
            return suggestion
        when = self.stand_label(ev.start, now)
        log.warning("Termin %r vom %s verworfen - nicht von heute", ev.subject, ev.start.isoformat())
        return replace(suggestion, event=None, participants=[], source="manual", stale=True,
                       message=f"Der Termin „{ev.subject}“ ({when}) ist nicht von heute und wird nicht verwendet. "
                               + NO_EVENT_HINT)

    # -- snapshot on disk ----------------------------------------------
    def _save(self) -> None:
        snap = self._snap
        data: dict[str, Any] = {"version": 2, "status": self.status.to_dict()}
        if snap is not None:
            data.update({"fetched_at": snap.fetched_at.isoformat(), "day": snap.day.isoformat(),
                         "events": [e.to_dict() for e in snap.events]})
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            # own temp name per process/thread: the CLI (``callrec event``) may write at the same time
            tmp = self.cache_file.with_name(f"{self.cache_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self.cache_file)
        except OSError as exc:
            log.warning("Kalender-Cache konnte nicht geschrieben werden: %s", exc)
            with contextlib.suppress(OSError, UnboundLocalError):
                tmp.unlink()

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):  # 0.5.0: a bare list without fetch time or day - never "today"
            log.info("Alter Kalender-Cache ohne Datum - wird nicht verwendet")
            return
        try:
            self.status = CalendarStatus.from_dict(data.get("status") or {})
            if data.get("fetched_at") and data.get("day"):
                self._snap = _Snapshot(datetime.fromisoformat(str(data["fetched_at"])),
                                       date.fromisoformat(str(data["day"])),
                                       [CalendarEvent.from_dict(d) for d in data.get("events") or []])
        except (ValueError, KeyError, TypeError):
            log.warning("Kalender-Cache unlesbar - wird ignoriert", exc_info=True)
            self._snap = None

    def _load_cache(self) -> list[CalendarEvent]:
        """Events of the snapshot (whatever day) - only for diagnostics/tests."""
        with self._state_lock:
            self._load()
            return list(self._snap.events) if self._snap is not None else []

    # -- refresh -------------------------------------------------------
    def fetch_day(self) -> list[CalendarEvent]:
        """All events of today (local midnight to midnight; around midnight widened by the
        tolerances), refreshes the snapshot (raises on failure)."""
        view = self.refresh("fetch_day")
        if not view.ok:
            raise RuntimeError(view.status.reason or "Kalender nicht verfügbar")
        return list(view.events)

    def refresh(self, trigger: str = "", wait: bool = True) -> DayView:
        """Fetch today's events from Graph now (one refresh at a time; a caller that waited for a
        running refresh gets its result). Never raises: the outcome is in the view and :attr:`status`.
        ``wait=False``: while another refresh runs, return the current view at once (detection thread)."""
        if self.source is None:
            return self.view()
        seq = self._seq
        if not self._refresh_lock.acquire(blocking=wait):
            return self.view()
        try:
            if self._seq != seq:  # another refresh finished while this one waited
                return self.view()
            now = self.clock()
            day = self.local_date(now)
            lo, hi = self.day_window(now)
            lo, hi = min(lo, now - self.tol_after), max(hi, now + self.tol_before)
            try:
                events = list(self.source.calendar_view(lo, hi))
            except Exception as exc:  # offline, not signed in, throttled ...
                kind, reason, reauth, retry = classify(exc)
                log.warning("Kalender nicht aktualisiert (%s, Anlass: %s): %s", kind, trigger or "-", exc)
                with self._state_lock:
                    self._load()
                    st = self.status
                    st.ok, st.kind, st.reason, st.reauth = False, kind, reason, reauth
                    st.last_fail_at, st.window, st.trigger = now, (lo, hi), trigger
                    st.retry_at = now + timedelta(seconds=retry) if retry else None
                    st.refreshes += 1
                    st.failures += 1
                    self._save()
            else:
                self._log_events(events, now)
                with self._state_lock:
                    self._load()
                    self._snap = _Snapshot(now, day, events)
                    st = self.status
                    st.ok, st.kind, st.reason, st.reauth, st.retry_at = True, "", "", False, None
                    st.last_ok_at, st.window, st.count, st.trigger = now, (lo, hi), len(events), trigger
                    st.refreshes += 1
                    st.failures = 0
                    self._save()
            self._seq += 1
        finally:
            self._refresh_lock.release()
        view = self.view()
        for fn in list(self.listeners):
            try:
                fn(view)
            except Exception:
                log.exception("Kalender-Beobachter fehlgeschlagen")
        return view

    def today(self, max_age: timedelta = FRESH_FOR, trigger: str = "", wait: bool = True) -> DayView:
        """Today's view; refreshes first unless a successful snapshot of today is younger than
        ``max_age`` (or Microsoft asked to wait: throttled, or a refresh failed just now - every page
        load must not wait for a blocked network again)."""
        if self.source is None:
            return self.view()
        now = self.clock()
        with self._state_lock:
            self._load()
            snap, st = self._snap, self.status
            fresh = (snap is not None and st.ok is True and snap.day == self.local_date(now)
                     and timedelta(0) <= now - snap.fetched_at <= max_age)
            waiting = st.ok is False and st.retry_at is not None and now < st.retry_at
            just_failed = (st.ok is False and st.last_fail_at is not None
                           and timedelta(0) <= now - st.last_fail_at < RETRY_FAILED_AFTER
                           and snap is not None and snap.day == self.local_date(now))
        if fresh or waiting or just_failed:
            return self.view(now)
        return self.refresh(trigger or "today", wait=wait)

    def view(self, now: datetime | None = None) -> DayView:
        """Today's events from the snapshot (no network): only if the snapshot is of today."""
        now = now or self.clock()
        today = self.local_date(now)
        with self._state_lock:
            self._load()
            snap, st = self._snap, replace(self.status)
        if self.source is None:
            return DayView([], today, "manual", None, False, None,
                           "Kein Microsoft-Kalender verbunden (optional) – Titel und Teilnehmende beim Start eingeben.",
                           st, connected=False)
        of_today = snap is not None and snap.day == today
        events = list(snap.events) if of_today and snap is not None else []
        fetched = snap.fetched_at if snap is not None else None
        stand = self.stand_label(fetched, now)
        age = now - fetched if fetched is not None else None
        too_old = age is None or age > STALE_AFTER or age < -timedelta(minutes=5)  # clock set back: distrust
        if st.ok is None and snap is None:
            return DayView([], today, "cache", None, True, None, "Termine werden geladen …", st, stand="")
        if st.ok is not False:  # the last refresh worked
            stale = not of_today or too_old
            if not of_today:
                msg = f"Stand: {stand} – die Termine von heute sind noch nicht geladen."
            elif stale:
                msg = f"Stand: {stand} – wird aktualisiert …"
            else:
                msg = "" if events else "Heute stehen keine Termine im Kalender."
            return DayView(events, today, "graph", fetched, stale, st.ok, msg, st, stand=stand)
        # the last refresh failed
        headline = st.reason or "Kalender nicht verfügbar."
        if st.kind == "throttled" and st.retry_at is not None:
            headline = headline.rstrip(".") + f" – nächster Versuch um {self.stand_label(st.retry_at, now)}."
        stale = not of_today or too_old
        if of_today and not stale:
            msg = f"{headline} Termine aus dem Zwischenspeicher (Stand: {stand})."
        elif stand:
            msg = f"Stand: {stand} – {headline}" + ("" if of_today else " Termine von heute sind nicht geladen.")
        else:
            msg = headline
        return DayView(events, today, "cache", fetched, stale, False, msg, st, stand=stand)

    def _log_events(self, events: list[CalendarEvent], now: datetime) -> None:
        log.info("Kalender: %d Termin(e) heute", len(events))
        for e in events:
            why = demotion(e)
            if why:
                log.info("Termin %r (%s–%s) nachrangig: %s", e.subject, e.start.astimezone(self.local_tz),
                         e.end.astimezone(self.local_tz), why)

    # -- queries -------------------------------------------------------
    def fetch_window(self, hours_back: float = 4, hours_ahead: float = 12) -> list[CalendarEvent]:
        """Fetch events around now from Graph (raises on failure; the day snapshot is not touched)."""
        if self.source is None:
            raise RuntimeError("Kein Kalender konfiguriert")
        now = self.clock()
        return self.source.calendar_view(now - timedelta(hours=hours_back), now + timedelta(hours=hours_ahead))

    def _refresh_for_start(self) -> tuple[DayView, bool]:
        """(view, finished): refresh now, but wait at most :data:`START_WAIT_S` - a refresh hanging on
        the network (VPN, captive portal, a refresh already running) must not hold the start dialog.
        It goes on in the background and updates the lists when it ends."""
        box: list[DayView] = []
        t = threading.Thread(target=lambda: box.append(self.refresh("start")), name="calendar-start", daemon=True)
        t.start()
        t.join(START_WAIT_S)
        if box:
            return box[0], True
        log.warning("Kalender antwortet nicht innerhalb von %.0f s - Start mit dem Stand des Zwischenspeichers",
                    START_WAIT_S)
        return self.view(), False

    def suggest(self) -> Suggestion:
        """The event for a new recording, refreshed at the time of use (before the start dialog).

        Only events of today's local day that run now (within the tolerances) name the recording. When
        the refresh failed (or took too long), today's snapshot is still used - shown with its "Stand" as
        a warning; a snapshot of another day never ("Ohne Termin" with the reason)."""
        if self.source is None:
            return Suggestion(None, [], "Bitte Titel und Teilnehmende eingeben oder .ics importieren.")
        v, finished = self._refresh_for_start()
        now = self.clock()
        ev = select_current_event(v.events, now, self.tol_before, self.tol_after)  # v.events: only today's
        if ev is not None and self.usable_for_new_recording(ev, now):
            if v.ok and finished and not v.stale:
                return Suggestion(ev, ev.participants(), source="graph")
            note = v.message or (f"Stand: {v.stand} – der Kalender antwortet gerade nicht." if v.stand else "")
            return Suggestion(ev, ev.participants(),
                              (note + " Termin aus dem Zwischenspeicher – bitte Titel und Teilnehmende prüfen.")
                              .strip(), "cache")
        if v.ok and finished and not v.stale:
            return Suggestion(None, [], "Kein laufender Termin im Kalender gefunden.", source="graph")
        if not v.events:  # nothing usable of today: say why
            return Suggestion(None, [], ((v.message or "Kalender nicht verfügbar.") + " " + NO_EVENT_HINT).strip(),
                              "manual", stale=True)
        return Suggestion(None, [], (v.message + " Kein laufender Termin im Zwischenspeicher. " + NO_EVENT_HINT)
                          .strip(), "manual", stale=True)

    def candidates(self) -> tuple[list[CalendarEvent], str, str]:
        """(all of today's events best first, info text, source) for the event picker of the main window.

        Running/starting meetings first (the same choice as :meth:`suggest`), then the others of the
        day by distance, all-day entries and blockers last. Refreshes first; a failure is in the text."""
        if self.source is None:
            return [], "Kein Microsoft-Kalender verbunden (optional) – Titel und Teilnehmende beim Start eingeben.", "manual"
        v = self.refresh("list")
        return self.ranked(v), v.message, v.source

    def ranked(self, v: DayView, now: datetime | None = None) -> list[CalendarEvent]:
        return candidate_events(v.events, now or self.clock(), self.tol_before, self.tol_after)

    def is_current(self, ev: CalendarEvent) -> bool:
        """Running now / within the tolerances and a real meeting (may be pre-selected)."""
        from callrec.calendar.selection import is_candidate

        return is_candidate(ev, self.clock(), self.tol_before, self.tol_after)

    def suggest_from_ics(self, path: Path) -> Suggestion:
        now = self.clock()
        events = load_ics_file(path, around=now)
        ev = select_current_event(events, now, self.tol_before, self.tol_after) or nearest_event(events, now)
        if ev is None:
            return Suggestion(None, [], "Die .ics-Datei enthält keinen Termin.", "ics")
        note = "" if self.usable_for_new_recording(ev, now) else f" – Achtung: nicht von heute ({self.stand_label(ev.start, now)})"
        return Suggestion(ev, ev.participants(), f"Termin aus {path.name}{note}", "ics")

    def upcoming_online_meetings(self, horizon: timedelta = timedelta(hours=2)) -> list[CalendarEvent]:
        """Today's online meetings for the calendar-based reminder (refreshes when older than 5 min;
        never events of another day)."""
        v = self.today(trigger="reminder", wait=False)  # detection thread: never queue behind a refresh
        return [e for e in v.events if e.is_online and not e.is_cancelled and not e.declined]

    def events_for_recording(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        """Events around an (earlier) recording, best first - for "Termin zuordnen" (raises if offline)."""
        if self.source is None:
            raise RuntimeError("Kein Microsoft-Kalender verbunden – erst unter „Einrichtung“ anmelden.")
        margin = timedelta(minutes=15)
        # every event of the recording's date (and of the next day when it ran past midnight)
        lo, _ = local_day(start, self.local_tz)
        _, hi = local_day(end, self.local_tz)
        events = self.source.calendar_view(min(lo, start - margin), max(hi, end + margin))
        self._log_events(events, start)
        return events_for_recording(events, start, end, margin)

    def preview(self) -> tuple[CalendarEvent | None, str]:
        """(current or next event within 12 h, German one-line description) for the setup checklist."""
        events = self.fetch_window(hours_back=0.5, hours_ahead=12)
        now = self.clock()
        ev = select_current_event(events, now, self.tol_before, self.tol_after)
        label = "Aktueller Termin"
        if ev is None:
            future = sorted((e for e in events if e.start > now and not e.is_cancelled and not e.is_all_day
                             and not e.declined), key=lambda e: e.start)
            ev = future[0] if future else None
            label = "Nächster Termin"
        if ev is None:
            return None, "Verbindung zum Kalender klappt – in den nächsten 12 Stunden steht kein Termin an."
        people = [p.display for p in ev.participants()]
        shown = ", ".join(people[:6]) + (f" und {len(people) - 6} weitere" if len(people) > 6 else "")
        return ev, (f"{label}: {ev.subject} ({ev.start.astimezone():%d.%m. %H:%M}–{ev.end.astimezone():%H:%M})"
                    + (" – Teams" if ev.is_online else "") + f"\nTeilnehmende: {shown or '–'}")

    # -- re-sign-in notice and diagnostics --------------------------------
    def reauth_notice_due(self, now: datetime | None = None) -> bool:
        """True once per local day while Microsoft wants a new sign-in (the caller shows the notice)."""
        day = self.local_date(now).isoformat()
        with self._state_lock:
            self._load()
            if not (self.status.ok is False and self.status.kind == "signin") or self.status.reauth_notified == day:
                return False
            self.status.reauth_notified = day
            self._save()
            return True

    def diagnostics(self, refresher: Any = None) -> dict[str, Any]:
        """Everything needed to understand a stale list (no tokens, no event contents beyond titles)."""
        now = self.clock()
        v = self.view(now)
        lo, hi = self.day_window(now)
        out: dict[str, Any] = {
            "now": now.astimezone().isoformat(timespec="seconds"), "local_day": v.day.isoformat(),
            "day_window": [lo.isoformat(timespec="seconds"), hi.isoformat(timespec="seconds")],
            "connected": self.source is not None, "status": self.status.to_dict(),
            "snapshot": ({"fetched_at": v.fetched_at.isoformat(timespec="seconds"), "stand": v.stand,
                          "day": self._snap.day.isoformat() if self._snap else "",
                          "events": len(self._snap.events) if self._snap else 0} if v.fetched_at else None),
            "today_events": len(v.events), "stale": v.stale, "source": v.source, "message": v.message,
            "cache_file": str(self.cache_file),
        }
        if self.auth is not None:
            try:
                out["signin"] = self.auth.status()
            except Exception as exc:
                out["signin"] = {"error": str(exc)}
        if refresher is not None:
            out["refresher"] = refresher.info()
        return out


def diagnostics_lines(d: dict[str, Any]) -> list[str]:
    """German text of :meth:`CalendarService.diagnostics` (diagnostics card, ``callrec event --debug``)."""
    st = d.get("status") or {}
    snap = d.get("snapshot") or {}
    si = d.get("signin")
    lines = [f"Jetzt: {d.get('now', '')} · Tag: {d.get('local_day', '')}",
             f"Abfragefenster: {' bis '.join(d.get('day_window') or [])}"]
    if not d.get("connected"):
        return [*lines, "Microsoft-Kalender: nicht eingerichtet (keine Client-ID)."]
    if isinstance(si, dict):
        if si.get("error") and not si.get("readable", True):
            lines.append(f"Anmeldung: {si['error']}")
        else:
            lines.append(f"Anmeldung: {si.get('account') or 'keine'}"
                         + (" – ERNEUTE ANMELDUNG NÖTIG" if si.get("needs_reauth") else "")
                         + (f" · Zugriffstoken gültig bis {si['token_expires_at']}" if si.get("token_expires_at") else "")
                         + (f" · letzter Fehler: {si['error']}" if si.get("error") else ""))
    lines.append(f"Letzter erfolgreicher Abruf: {st.get('last_ok_at') or '–'} ({st.get('count', 0)} Termin(e))")
    lines.append(f"Letzter Fehlschlag: {st.get('last_fail_at') or '–'}"
                 + (f" [{st.get('kind')}] {st.get('reason')}" if st.get("last_fail_at") else ""))
    if st.get("retry_at"):
        lines.append(f"Nächster Versuch frühestens: {st['retry_at']}")
    lines.append(f"Abrufe: {st.get('refreshes', 0)} · Fehlschläge in Folge: {st.get('failures', 0)} · "
                 f"letzter Anlass: {st.get('trigger') or '–'}")
    lines.append(f"Zwischenspeicher: {('Stand ' + str(snap.get('fetched_at')) + ' für ' + str(snap.get('day')) + ', ' + str(snap.get('events')) + ' Termin(e)') if snap else 'leer'}")
    lines.append(f"Heute angezeigt: {d.get('today_events', 0)} Termin(e), Quelle {d.get('source')}"
                 + (" – VERALTET" if d.get("stale") else ""))
    if d.get("message"):
        lines.append(f"Hinweis: {d['message']}")
    r = d.get("refresher")
    if isinstance(r, dict):
        lines.append(f"Hintergrund-Aktualisierung: {'läuft' if r.get('alive') else 'LÄUFT NICHT'} · "
                     f"Neustarts: {r.get('restarts', 0)} · letzte Runde: {r.get('last_step_at') or '–'} · "
                     f"nächster Abruf in {r.get('next_in_s', '–')} s")
    return lines

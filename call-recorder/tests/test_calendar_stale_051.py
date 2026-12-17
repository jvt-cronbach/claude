"""0.5.1: "Das Update der Terminliste an einem neuen Tag funktioniert nicht" - the app runs for days in
the tray, the laptop sleeps every night, the Microsoft sign-in breaks mid-week, the network is flaky.

Everything with a fake clock and a fake Graph: the list is always of the current local day, cached
events of another day are never offered, every failed refresh is visible (and why), the refresher keeps
running independent of the detection mode / Teams / the window, and a new recording is never named
after (or given participants from) an event that is not of today.
"""

from __future__ import annotations

import contextlib
import json
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import requests

from callrec.calendar.graph import (
    GraphAuth,
    GraphClient,
    GraphNetworkError,
    GraphThrottled,
    NotSignedIn,
)
from callrec.calendar.refresher import BACKOFF_S, IDLE_INTERVAL_S, REAUTH_RETRY_S, CalendarRefresher
from callrec.calendar.service import STALE_AFTER, CalendarService, Suggestion, diagnostics_lines
from callrec.config import Config
from callrec.controller import Controller
from callrec.models import Person
from tests.conftest import make_event
from tests.test_controller import FakeBackend, FakeQueue, FakeUi, _decision

BERLIN = ZoneInfo("Europe/Berlin")
T = timedelta(minutes=10)
MON = datetime(2026, 12, 14, 9, 0, tzinfo=BERLIN)  # a Monday
ME = Person("Ich Selbst", "ich@firma.de", "self")


def day_events(day: datetime) -> list[Any]:
    """Every weekday a different online meeting at 10:00 with different people."""
    wd = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"][day.weekday()]
    return [make_event(f"Kunde {wd}", day.replace(hour=10, minute=0), minutes=60, is_online=True,
                       id=f"ev-{day.date().isoformat()}",
                       attendees=[Person(f"Person {wd}", f"p.{wd.lower()}@kunde.de")])]


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now
        self.mono = 1000.0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta, slept: bool = False) -> None:
        """Wall clock forward; the monotonic clock only when the PC was awake."""
        self.now += delta
        if not slept:
            self.mono += delta.total_seconds()


class FakeGraph:
    """Answers calendarView for whatever window is asked (several days available)."""

    def __init__(self) -> None:
        self.fail: BaseException | None = None
        self.calls: list[tuple[datetime, datetime]] = []
        self.block: threading.Event | None = None

    def calendar_view(self, a: datetime, b: datetime) -> list[Any]:
        self.calls.append((a, b))
        if self.block is not None:
            self.block.wait(5)
        if self.fail is not None:
            raise self.fail
        out = []
        for d in range(-3, 10):
            for e in day_events(MON + timedelta(days=d)):
                if e.end >= a and e.start <= b:
                    out.append(e)
        return out

    def get_me(self) -> Person:  # pragma: no cover
        raise NotImplementedError


def make(tmp_path: Path, start: datetime = MON) -> tuple[CalendarService, FakeGraph, Clock]:
    clock = Clock(start)
    g = FakeGraph()
    svc = CalendarService(g, tmp_path / "calendar_cache.json", T, T, clock=clock, local_tz=BERLIN)
    return svc, g, clock


def refresher_for(svc: CalendarService, clock: Clock, **kw: Any) -> CalendarRefresher:
    return CalendarRefresher(svc, wall=clock, mono=lambda: clock.mono, **kw)


def run_days(r: CalendarRefresher, clock: Clock, until: datetime, step: timedelta = timedelta(minutes=1)) -> None:
    """The refresher's thread, simulated: rounds as their delay says (at most ``step`` apart)."""
    while clock.now < until:
        delay = r.step()
        clock.advance(min(step, timedelta(seconds=delay)))


# ---------------------------------------------------------------------------
# root cause 1: the list of a day shown on later days
# ---------------------------------------------------------------------------
def test_app_running_monday_to_thursday_always_lists_the_current_day(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)
    r.step()
    assert [e.subject for e in svc.view().events] == ["Kunde Mo"]
    run_days(r, clock, MON + timedelta(days=3, hours=1), step=timedelta(minutes=10))  # Thursday 10:00
    v = svc.view()
    assert v.day.isoformat() == "2026-12-17" and [e.subject for e in v.events] == ["Kunde Do"]
    assert not v.stale and v.ok
    # every refresh asked for the local day of its own time (never Monday's window again)
    days = {a.astimezone(BERLIN).date().isoformat() for a, _b in g.calls[-5:]}
    assert days == {"2026-12-17"}
    assert svc.status.window is not None and svc.status.window[0] == datetime(2026, 12, 17, 0, 0, tzinfo=BERLIN)


def test_monday_cache_is_never_offered_on_thursday_when_graph_fails(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    svc.refresh("start")
    clock.advance(timedelta(days=3))
    g.fail = GraphNetworkError("Microsoft Graph nicht erreichbar: DNS")
    events, msg, source = svc.candidates()
    assert events == [] and source == "cache"
    assert msg.startswith("Stand: Mo 09:00 – Kalender nicht erreichbar") and "VPN" in msg
    v = svc.view()
    assert v.stale and v.ok is False and v.stand == "Mo 09:00"
    clock.advance(timedelta(days=7))
    assert svc.view().stand == "Mo 14.12. 09:00"  # older than a week: with the date
    s = svc.suggest()
    assert s.event is None and s.participants == [] and s.stale and "Termin zuordnen" in s.message
    assert svc.upcoming_online_meetings() == []  # the reminder never sees Monday's meetings as today's


def test_a_050_cache_without_date_is_ignored(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON + timedelta(days=3))
    svc.cache_file.write_text(json.dumps([e.to_dict() for e in day_events(MON)]), encoding="utf-8")
    g.fail = GraphNetworkError("offline")
    v = svc.refresh()
    assert v.events == [] and v.stale and svc.suggest().event is None


def test_todays_cache_is_used_while_young_and_stale_with_its_age_afterwards(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))  # 10:00, the meeting runs
    assert svc.suggest().source == "graph"
    g.fail = GraphNetworkError("offline")
    clock.advance(timedelta(minutes=5))
    s = svc.suggest()
    assert s.event is not None and s.source == "cache" and "Zwischenspeicher (Stand: 10:00)" in s.message
    clock.advance(STALE_AFTER)
    # review 0.5.1: a list of TODAY that is older than 15 min (offline in the train) still names a recording
    # when the meeting runs now - with its "Stand" as a warning (forcing "Ohne Termin" was an over-correction)
    s = svc.suggest()
    assert s.event is not None and s.event.subject == "Kunde Mo" and s.source == "cache" and "Stand: 10:00" in s.message
    assert svc.view().stale and [e.subject for e in svc.view().events] == ["Kunde Mo"]
    clock.advance(timedelta(hours=2))  # 12:20: the meeting is over - nothing of the old list is picked
    s = svc.suggest()
    assert s.event is None and s.stale and "Stand: 10:00" in s.message and "Termin zuordnen" in s.message


def test_one_refresh_at_a_time(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    g.block = threading.Event()
    out: list[Any] = []
    threads = [threading.Thread(target=lambda: out.append(svc.refresh("x"))) for _ in range(3)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    g.block.set()
    for t in threads:
        t.join(5)
    assert len(g.calls) == 1 and len(out) == 3 and all(v.events for v in out)


# ---------------------------------------------------------------------------
# refresher: day change, sleep across midnight, failures, supervision
# ---------------------------------------------------------------------------
def test_sleep_across_midnight_refreshes_on_resume(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON.replace(hour=23, minute=50))
    r = refresher_for(svc, clock)
    r.step()
    n = len(g.calls)
    clock.advance(timedelta(hours=7, minutes=40), slept=True)  # lid closed, Tuesday 07:30
    r.step()
    assert len(g.calls) == n + 1 and "Tageswechsel" in r.last_reason and "Ruhezustand" in r.last_reason
    assert [e.subject for e in svc.view().events] == ["Kunde Di"]


def test_day_change_without_sleep_is_noticed_within_a_tick(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON.replace(hour=23, minute=58))
    r = refresher_for(svc, clock)
    r.step()
    run_days(r, clock, MON.replace(hour=23, minute=59) + timedelta(minutes=2), step=timedelta(seconds=30))
    assert svc.view().day.isoformat() == "2026-12-15" and "Tageswechsel" in r.last_reason


def test_token_expiry_midweek_is_visible_retried_rarely_and_told_once_a_day(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    told: list[str] = []
    r = refresher_for(svc, clock, on_reauth=told.append)
    run_days(r, clock, MON + timedelta(days=2))  # Wednesday 09:00
    g.fail = NotSignedIn("Die Anmeldung bei Microsoft ist abgelaufen", reauth=True)
    calls = len(g.calls)
    run_days(r, clock, MON + timedelta(days=2, hours=8))
    assert len(told) == 1 and "erneut anmelden" in told[0]
    assert len(g.calls) - calls <= 8 * 3600 / REAUTH_RETRY_S + 2  # no hammering
    v = svc.view()
    assert v.ok is False and v.status.kind == "signin" and [e.subject for e in v.events] == ["Kunde Mi"]
    from callrec.ui.dto import calendar_view

    d = calendar_view(v, svc.ranked(v), svc.is_current, clock.now)
    assert d["problem"]["action"] == "login" and d["problem"]["action_label"] == "Erneut bei Microsoft anmelden"
    assert d["stale"] and d["day"] == "2026-12-16"
    run_days(r, clock, MON + timedelta(days=3, hours=1))  # Thursday: told again, once
    assert len(told) == 2
    assert svc.view().events == [] and svc.suggest().event is None
    g.fail = None  # signed in again
    r.kick("Anmeldung")
    r.step()
    assert svc.view().ok and [e.subject for e in svc.view().events] == ["Kunde Do"]


def test_network_failures_back_off_and_recover(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)
    r.step()
    clock.advance(timedelta(seconds=IDLE_INTERVAL_S + 1))
    g.fail = requests.ConnectionError("VPN getrennt")  # a raw network error is classified, too
    r.step()
    assert svc.status.kind == "network" and svc.status.failures == 1
    calls = len(g.calls)
    clock.advance(timedelta(seconds=BACKOFF_S[0] - 5))
    r.step()
    assert len(g.calls) == calls  # waits for the back-off
    clock.advance(timedelta(seconds=10))
    g.fail = None
    r.step()
    assert len(g.calls) == calls + 1 and svc.view().ok and not svc.view().stale


def test_throttling_waits_for_retry_after(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)
    g.fail = GraphThrottled("Microsoft bremst", retry_after=600)
    r.step()
    v = svc.view()
    assert v.status.kind == "throttled" and "nächster Versuch um 09:10" in v.message
    calls = len(g.calls)
    for _ in range(15):
        clock.advance(timedelta(seconds=30))
        r.step()
    assert len(g.calls) == calls  # 7.5 min: still waiting
    assert svc.today().status.kind == "throttled" and len(g.calls) == calls  # today() does not hammer either
    g.fail = None
    clock.advance(timedelta(minutes=3))
    r.step()
    assert len(g.calls) == calls + 1 and svc.view().ok


def test_refresher_is_independent_of_detection_mode_teams_and_window(tmp_path: Path):
    """The 0.5.0 list was refreshed only by the page load (web) - and the detection loop's own fetch did not
    feed it; with mode "off" there was no thread at all. The refresher needs none of them."""
    from callrec.detection import DetectionService, SleepClock

    for mode in ("off", "calendar_only", "audio"):
        svc, g, clock = make(tmp_path / mode)
        cfg = Config()
        cfg.detection.mode = mode
        det = DetectionService(cfg, SimpleNamespace(is_recording=False, calendar=svc), lambda p: None,
                               api_factory=lambda: None, family=lambda names: {},  # Teams not running
                               thread_context=contextlib.nullcontext,
                               clock=lambda c=clock: c.mono, wall=clock, sleep_clock=SleepClock(lambda: 0.0),
                               set_call_active=lambda a: None)
        r = refresher_for(svc, clock)
        r.step()
        det.step()
        clock.advance(timedelta(days=1, hours=1))
        det.step()
        r.step()
        assert [e.subject for e in svc.view().events] == ["Kunde Di"], mode
        if mode == "calendar_only":  # the reminder reads today's list, never Monday's
            assert [e.subject for e in svc.upcoming_online_meetings()] == ["Kunde Di"]


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_supervisor_restarts_a_dead_refresher(tmp_path: Path, caplog: pytest.LogCaptureFixture):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)

    def die() -> float:
        raise SystemExit  # not an Exception: ends the thread like a crash would

    r.step = die  # type: ignore[method-assign]
    r.start()
    r._thread.join(2)  # type: ignore[union-attr]
    assert not r.alive
    del r.step  # back to the real one
    assert r.ensure_running() and r.alive and r.restarts == 1
    assert "neu gestartet" in caplog.text
    r.kick("Fenster gezeigt")
    for _ in range(50):
        if g.calls:
            break
        time.sleep(0.02)
    r.stop()
    assert g.calls and not r.alive and not r.ensure_running()  # stopped on purpose: stays stopped


def test_a_failing_round_does_not_end_the_refresher(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)
    svc.local_date = lambda now=None: 1 / 0  # type: ignore[assignment,method-assign]
    r.start()
    time.sleep(0.2)
    assert r.alive
    r.stop()


# ---------------------------------------------------------------------------
# MSAL / Graph error handling
# ---------------------------------------------------------------------------
class Msal:
    def __init__(self, result: Any = None, exc: BaseException | None = None) -> None:
        self.result, self.exc, self.calls = result, exc, []

    def get_accounts(self) -> list[dict[str, str]]:
        return [{"username": "ich@firma.de"}]

    def acquire_token_silent_with_error(self, scopes: list[str], account: Any, force_refresh: bool = False) -> Any:
        self.calls.append(force_refresh)
        if self.exc is not None:
            raise self.exc
        return self.result


def test_silent_token_failures_are_classified_not_swallowed(tmp_path: Path):
    ok = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: Msal({"access_token": "A", "expires_in": 3600}))
    assert ok.token_silent() == "A" and ok.token_expires_at is not None
    st = ok.status()
    assert st["account"] == "ich@firma.de" and "A" not in json.dumps(st).replace("Anmeld", "")  # no token
    expired = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: Msal(
        {"error": "invalid_grant", "error_description": "AADSTS700082: The refresh token has expired due to inactivity."}))
    with pytest.raises(NotSignedIn) as ei:
        expired.token_silent()
    assert ei.value.reauth and expired.needs_reauth and "AADSTS700082" in expired.status()["error"]
    no_rt = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: Msal(None))  # cache emptied/rotated
    with pytest.raises(NotSignedIn):
        no_rt.token_silent()
    offline = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: Msal(exc=requests.ConnectionError("DNS")))
    with pytest.raises(GraphNetworkError):
        offline.token_silent()
    flaky = Msal({"error": "temporarily_unavailable"})
    auth = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: flaky)
    with pytest.raises(Exception) as ei2:
        auth.token_silent()
    assert getattr(ei2.value, "kind", "") == "server" and len(flaky.calls) == 2  # retried once


class Resp:
    def __init__(self, status: int, data: Any = None, headers: dict[str, str] | None = None) -> None:
        self.status_code, self._data, self.headers, self.text = status, data or {}, headers or {}, str(data)

    def json(self) -> Any:
        return self._data


class Sess:
    def __init__(self, answers: list[Any]) -> None:
        self.answers, self.tokens = answers, []

    def get(self, url: str, params: Any = None, headers: Any = None, timeout: Any = None) -> Any:
        self.tokens.append(headers["Authorization"])
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a


def test_graph_http_errors_are_classified(tmp_path: Path):
    msal = Msal({"access_token": "B", "expires_in": 3600})
    auth = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: msal)
    s = Sess([Resp(401), Resp(200, {"value": []})])  # revoked access token: one forced refresh, then fine
    assert GraphClient(lambda: "A", session=s, auth=auth).calendar_view(MON, MON + timedelta(hours=1)) == []  # type: ignore[arg-type]
    assert s.tokens == ["Bearer A", "Bearer B"] and msal.calls == [True]
    with pytest.raises(NotSignedIn):
        GraphClient(lambda: "A", session=Sess([Resp(401), Resp(401)]), auth=auth).get_me()  # type: ignore[arg-type]
    with pytest.raises(GraphThrottled) as th:
        GraphClient(lambda: "A", session=Sess([Resp(429, headers={"Retry-After": "120"})])).get_me()  # type: ignore[arg-type]
    assert th.value.retry_after == 120
    for status, kind in ((403, "forbidden"), (502, "server"), (503, "server")):
        with pytest.raises(Exception) as e:
            GraphClient(lambda: "A", session=Sess([Resp(status)])).get_me()  # type: ignore[arg-type]
        assert getattr(e.value, "kind", "") == kind, status
    with pytest.raises(GraphNetworkError):
        GraphClient(lambda: "A", session=Sess([requests.Timeout("timeout")])).get_me()  # type: ignore[arg-type]


def test_setup_checklist_shows_a_broken_sign_in(tmp_path: Path):
    from callrec import setupcheck

    cfg = Config()
    cfg.calendar.client_id = "cid"

    def preview() -> str:
        raise NotSignedIn("abgelaufen", reauth=True)

    item = setupcheck.check_microsoft(cfg, lambda: "ich@firma.de", preview)
    assert item.state == setupcheck.ERROR and "abgelaufen" in item.detail
    assert item.actions[0] == ("Erneut bei Microsoft anmelden …", setupcheck.A_LOGIN)


# ---------------------------------------------------------------------------
# downstream: naming and participants of a new recording
# ---------------------------------------------------------------------------
def controller_for(svc: CalendarService, tmp_path: Path) -> tuple[Controller, FakeUi]:
    cfg = Config()
    cfg.general.recordings_dir = str(tmp_path / "recs")
    ui = FakeUi(decision_factory=_decision)
    FakeBackend.instances.clear()
    return Controller(cfg, ui, FakeBackend, svc, FakeQueue(), lambda: ME), ui  # type: ignore[arg-type]


def test_an_event_of_another_day_never_names_a_recording(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))
    monday = svc.ranked(svc.refresh())[0]
    clock.advance(timedelta(days=3))  # Thursday 10:00: the page still holds Monday's list
    ctl, ui = controller_for(svc, tmp_path)
    assert ctl.start(Suggestion(monday, monday.participants(), source="graph"))
    asked = ui.asked[-1]
    assert asked.event is None and asked.participants == [] and "nicht von heute" in asked.message
    meta = ctl.current.load_meta()  # type: ignore[union-attr]
    assert not meta.get("event") and "Kunde Mo" not in json.dumps(meta, ensure_ascii=False)
    ctl.stop()


def test_stale_calendar_of_today_still_names_a_running_meeting_with_a_warning(tmp_path: Path):
    """Review 0.5.1: offline for a while, the list of today is 20 min old, the meeting runs now: the hotkey
    start names it (with its participants) and the start dialog says how old the list is."""
    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))
    svc.refresh()
    g.fail = GraphNetworkError("offline")
    clock.advance(timedelta(minutes=20))  # the meeting still runs, but the list is 20 min old
    ctl, ui = controller_for(svc, tmp_path)
    assert ctl.start(None)  # hotkey / tray: the calendar decides - refreshed now, it fails
    asked = ui.asked[-1]
    assert asked.event is not None and asked.event.subject == "Kunde Mo" and asked.source == "cache"
    assert "Stand: 10:00" in asked.message
    from callrec.ui.startflow import start_texts
    from callrec.ui.webui import start_dialog_data

    d = start_dialog_data(start_texts("ask", "ollama"), ME, asked)
    assert "Stand: 10:00" in d["calendar_warning"] and d["title"] == "Kunde Mo"
    ctl.stop()


def test_stale_calendar_of_another_day_starts_without_event(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))
    svc.refresh()
    g.fail = GraphNetworkError("offline")
    clock.advance(timedelta(days=1))  # Tuesday 10:00, still offline: Monday's list must not name anything
    ctl, ui = controller_for(svc, tmp_path)
    assert ctl.start(None)
    asked = ui.asked[-1]
    assert asked.event is None and asked.stale and "Stand: Mo 10:00" in asked.message
    from callrec.ui.startflow import start_texts
    from callrec.ui.webui import start_dialog_data

    d = start_dialog_data(start_texts("ask", "ollama"), ME, asked)
    assert "Stand: Mo 10:00" in d["calendar_warning"] and d["title"] == "" and d["participants_text"] == ""
    ctl.stop()


# ---------------------------------------------------------------------------
# web bridge: the button, keys instead of indexes, the push, the list of another day
# ---------------------------------------------------------------------------
class Core:
    def __init__(self, svc: CalendarService) -> None:
        self.lock = threading.Lock()
        self.event_cache: list[Any] = []
        self.event_view: Any = None
        self.posted: list[Any] = []
        self.started: list[Any] = []
        self.calendar_refresher = None
        self.loop = SimpleNamespace(post=lambda fn: fn())
        self.actions = SimpleNamespace(start_recording=self.started.append)
        self.controller = SimpleNamespace(calendar=svc, is_recording=False, just_stopped=lambda: False)


def test_button_reports_success_or_failure(tmp_path: Path):
    from callrec.ui.bridge import Bridge

    svc, g, clock = make(tmp_path)
    b = Bridge(Core(svc))
    r = b.get_calendar(True)
    assert r["refreshed"] == {"ok": True, "text": "Termine aktualisiert – 1 Termin(e) heute."}
    assert r["day"] == "2026-12-14" and r["events"][0]["key"].startswith("ev-2026-12-14|") and r["problem"] is None
    clock.advance(timedelta(days=1))
    g.fail = GraphNetworkError("offline")
    r = b.get_calendar(True)
    assert r["refreshed"]["ok"] is False and "nicht erreichbar" in r["refreshed"]["text"]
    assert r["events"] == [] and r["problem"]["kind"] == "network" and r["stale"]
    assert "calendar_diagnostics" in dir(b)
    lines = b.calendar_diagnostics()["lines"]
    assert any(line.startswith("Letzter Fehlschlag: ") and "[network]" in line for line in lines)
    assert any("Abfragefenster: 2026-12-15T00:00:00+01:00" in line for line in lines)


def test_bridge_start_uses_keys_and_never_an_event_of_another_day(tmp_path: Path):
    from callrec.ui.bridge import Bridge

    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))
    core = Core(svc)
    b = Bridge(core)
    mon_key = b.get_calendar(False)["events"][0]["key"]
    b.start_recording(mon_key)
    assert core.started[-1].event.subject == "Kunde Mo" and core.started[-1].source == "graph"
    clock.advance(timedelta(days=3))  # Thursday; the page was never reloaded
    b.start_recording(mon_key)
    assert core.started[-1].event is None and "nicht in den Terminen von heute" in core.started[-1].message
    b.start_recording(0)  # 0.5.0 pages sent an index into Monday's list
    assert core.started[-1].event is None
    thu = b.get_calendar(False)["events"][0]
    assert thu["subject"] == "Kunde Do"
    b.start_recording(thu["key"])
    assert core.started[-1].event.subject == "Kunde Do"


def test_today_reuses_a_fresh_snapshot_and_refreshes_an_old_one(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    svc.today()
    clock.advance(timedelta(minutes=2))
    svc.today()
    assert len(g.calls) == 1
    clock.advance(timedelta(minutes=4))
    svc.today()
    assert len(g.calls) == 2


def test_every_refresh_is_pushed(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    seen: list[Any] = []
    svc.listeners.append(seen.append)
    svc.refresh("a")
    g.fail = GraphNetworkError("offline")
    svc.refresh("b")
    assert [v.ok for v in seen] == [True, False]


# ---------------------------------------------------------------------------
# diagnostics
# ---------------------------------------------------------------------------
def test_diagnostics_show_signin_window_fetches_and_count(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    svc.auth = GraphAuth("cid", "tid", tmp_path / "c.bin", app_factory=lambda: Msal({"access_token": "SECRET",
                                                                                     "expires_in": 3600}))
    svc.auth.token_silent()
    svc.refresh("start")
    clock.advance(timedelta(hours=1))
    g.fail = NotSignedIn("abgelaufen", reauth=True)
    svc.refresh("regelmäßig")
    r = refresher_for(svc, clock)
    text = "\n".join(diagnostics_lines(svc.diagnostics(r)))
    assert "SECRET" not in text
    assert "Anmeldung: ich@firma.de" in text and "Zugriffstoken gültig bis" in text
    assert "Letzter erfolgreicher Abruf: 2026-12-14T09:00:00+01:00 (1 Termin(e))" in text
    assert "[signin]" in text and "Abfragefenster: 2026-12-14T00:00:00+01:00 bis 2026-12-15T00:00:00+01:00" in text
    assert "Hintergrund-Aktualisierung: LÄUFT NICHT" in text


def test_cli_event_debug(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    from callrec import cli, factory

    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))
    monkeypatch.setattr(factory, "build_calendar_service", lambda cfg: svc)
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: Config())
    rc = cli.cmd_event(cli.build_parser().parse_args(["event", "--debug"]))
    out = capsys.readouterr().out
    assert "Kalender-Diagnose" in out and "Abfragefenster" in out and "Kunde Mo" in out and rc == 0

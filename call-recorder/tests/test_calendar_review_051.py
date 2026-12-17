"""Review of 0.5.1 (calendar always current): regressions for the defects found.

* msal's HTTP client had no timeout (msal 1.39 default ``timeout=None``): a token refresh into a VPN black
  hole hung for ever, holding the "one refresh at a time" lock - and with it the start of every recording
  (hotkey, call prompt) and the detection thread's reminder lookup;
* the start waited for the refresh without a bound;
* a list of today older than 15 min (offline in the train) forced "Ohne Termin" (see
  test_calendar_stale_051 for the start dialog);
* every page load retried a refresh that had just failed;
* Retry-After as an HTTP-date was ignored; kicks (window shown, call suspected) ignored Retry-After;
* the page key of an event depended on the zone its start came in; a moved event was refused;
* two processes (app + ``callrec event``) wrote the cache through the same temp file.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from callrec.calendar import service as service_mod
from callrec.calendar.graph import GraphAuth, GraphThrottled, _retry_after
from callrec.calendar.service import CalendarService
from tests.conftest import make_event
from tests.test_calendar_stale_051 import BERLIN, MON, Core, FakeGraph, make, refresher_for


# ---------------------------------------------------------------------------
# hangs: msal timeout, bounded start, detection never queues behind a refresh
# ---------------------------------------------------------------------------
def test_msal_app_is_built_with_a_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import msal
    import msal_extensions

    from callrec.calendar import graph

    seen: dict[str, Any] = {}

    class App:
        def __init__(self, client_id: str, **kw: Any) -> None:
            seen.update(kw)

    monkeypatch.setattr(msal, "PublicClientApplication", App)
    monkeypatch.setattr(msal_extensions, "PersistedTokenCache", lambda p: object())
    monkeypatch.setattr(graph, "build_persistence", lambda loc: object())
    GraphAuth("cid", "tid", tmp_path / "c.bin", timeout=12.0)._get_app()
    assert seen.get("timeout") == 12.0

    from callrec import factory
    from callrec.config import Config

    cfg = Config()
    cfg.calendar.client_id = "cid"
    cfg.calendar.request_timeout_s = 8.0
    monkeypatch.setattr(factory.paths, "token_cache_file", lambda: tmp_path / "t.bin")
    monkeypatch.setattr(factory.paths, "data_dir", lambda: tmp_path)
    assert factory.build_calendar_service(cfg).auth.timeout == 16.0
    assert factory.graph_auth(cfg).timeout == 16.0


def test_start_does_not_wait_for_a_hanging_refresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(service_mod, "START_WAIT_S", 0.3)
    svc, g, clock = make(tmp_path, MON + timedelta(hours=1))  # 10:00, "Kunde Mo" runs
    svc.refresh()
    g.block = threading.Event()  # the next request hangs (VPN black hole)
    t0 = time.monotonic()
    s = svc.suggest()
    took = time.monotonic() - t0
    g.block.set()
    assert took < 2.0
    assert s.event is not None and s.event.subject == "Kunde Mo" and s.source == "cache"


def test_reminder_lookup_never_queues_behind_a_refresh(tmp_path: Path):
    svc, g, clock = make(tmp_path, MON + timedelta(minutes=55))
    svc.refresh()
    clock.advance(timedelta(minutes=6))  # snapshot older than FRESH_FOR: today() would refresh
    g.block = threading.Event()
    bg = threading.Thread(target=svc.refresh, args=("hangs",), daemon=True)
    bg.start()
    time.sleep(0.1)
    t0 = time.monotonic()
    events = svc.upcoming_online_meetings()  # detection thread
    assert time.monotonic() - t0 < 1.0 and [e.subject for e in events] == ["Kunde Mo"]
    g.block.set()
    bg.join(5)


def test_page_loads_do_not_retry_a_refresh_that_just_failed(tmp_path: Path):
    from callrec.calendar.graph import GraphNetworkError

    svc, g, clock = make(tmp_path)
    svc.refresh()
    clock.advance(timedelta(minutes=10))
    g.fail = GraphNetworkError("VPN")
    svc.today()
    n = len(g.calls)
    clock.advance(timedelta(seconds=20))
    v = svc.today()
    assert len(g.calls) == n and v.ok is False and v.events  # shown from today's snapshot, no new attempt
    clock.advance(timedelta(minutes=1))
    svc.today()
    assert len(g.calls) == n + 1


# ---------------------------------------------------------------------------
# throttling
# ---------------------------------------------------------------------------
class _Resp:
    def __init__(self, value: str) -> None:
        self.headers = {"Retry-After": value}


def test_retry_after_seconds_and_http_date():
    now = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
    assert _retry_after(_Resp("120")) == 120.0
    assert _retry_after(_Resp("Thu, 17 Dec 2026 09:05:00 GMT"), now=lambda: now) == 300.0
    assert _retry_after(_Resp("Thu, 17 Dec 2026 08:00:00 GMT"), now=lambda: now) == 1.0  # past: at once
    assert _retry_after(_Resp("Thu, 17 Dec 2027 08:00:00 GMT"), now=lambda: now) == 3600.0  # capped
    assert _retry_after(_Resp("soon")) is None


def test_kicks_honour_retry_after(tmp_path: Path):
    svc, g, clock = make(tmp_path)
    r = refresher_for(svc, clock)
    g.fail = GraphThrottled("bremst", retry_after=600)
    r.step()
    n = len(g.calls)
    for reason in ("Fenster gezeigt", "Call vermutet", "Fenster gezeigt"):
        clock.advance(timedelta(seconds=30))
        r.kick(reason)
        r.step()
    assert len(g.calls) == n
    g.fail = None
    clock.advance(timedelta(minutes=10))
    r.step()
    assert len(g.calls) == n + 1 and svc.view().ok


# ---------------------------------------------------------------------------
# keys: zone independent, a moved event
# ---------------------------------------------------------------------------
def test_event_key_does_not_depend_on_the_zone_of_start():
    from callrec.ui.dto import event_key

    a = make_event("X", MON, id="e1")
    b = make_event("X", MON.astimezone(UTC), id="e1")
    c = make_event("X", MON + timedelta(days=1), id="e1")  # same id another day: another key
    assert event_key(a) == event_key(b) != event_key(c)


class MovingGraph(FakeGraph):
    def __init__(self) -> None:
        super().__init__()
        self.shift = timedelta(0)

    def calendar_view(self, a: datetime, b: datetime) -> list[Any]:
        return [make_event("Kunde Mo", MON.replace(hour=10) + self.shift, minutes=60, is_online=True, id="ev-mo"),
                make_event("Anderer", MON.replace(hour=10, minute=30), minutes=30, is_online=True, id="ev-x")]


def test_a_moved_event_is_still_the_clicked_one_with_a_warning(tmp_path: Path):
    from callrec.ui.bridge import Bridge

    g = MovingGraph()
    clock = {"now": MON + timedelta(hours=1)}
    svc = CalendarService(g, tmp_path / "c.json", timedelta(minutes=10), timedelta(minutes=10),
                          clock=lambda: clock["now"], local_tz=BERLIN)
    core = Core(svc)
    b = Bridge(core)
    key = next(e["key"] for e in b.get_calendar(False)["events"] if e["subject"] == "Kunde Mo")
    g.shift = timedelta(minutes=15)  # moved to 10:15 after the page drew the list
    svc.refresh("x")
    core.event_cache = []  # as if the push did not reach the bridge cache
    core.event_view = None
    b.start_recording(key)
    s = core.started[-1]
    assert s.event is not None and s.event.id == "ev-mo" and s.stale and "geändert" in s.message
    b.start_recording("unknown|2026-12-14T09:00:00+00:00")
    assert core.started[-1].event is None


# ---------------------------------------------------------------------------
# two processes writing the cache
# ---------------------------------------------------------------------------
def test_concurrent_writers_never_leave_a_torn_cache(tmp_path: Path):
    f = tmp_path / "calendar_cache.json"
    svcs = [CalendarService(FakeGraph(), f, timedelta(minutes=10), timedelta(minutes=10), clock=lambda: MON,
                            local_tz=BERLIN) for _ in range(2)]

    def hammer(s: CalendarService) -> None:
        for _ in range(40):
            s.refresh("x")

    ts = [threading.Thread(target=hammer, args=(s,)) for s in svcs]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    data = json.loads(f.read_text(encoding="utf-8"))
    assert data["day"] == "2026-12-14" and data["events"]
    assert not list(tmp_path.glob("*.tmp"))

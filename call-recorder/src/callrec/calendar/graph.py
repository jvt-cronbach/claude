"""Microsoft Graph access (delegated Calendars.Read + User.Read, MSAL public client).

The token cache is persisted with msal-extensions; on Windows that is
``FilePersistenceWithDataProtection`` (DPAPI, bound to the Windows user).
"""

from __future__ import annotations

import logging
import re
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from callrec.models import CalendarEvent, Person

log = logging.getLogger(__name__)

GRAPH = "https://graph.microsoft.com/v1.0"
SCOPES = ["Calendars.Read", "User.Read"]
_EVENT_FIELDS = (
    "id,subject,start,end,organizer,attendees,isAllDay,isCancelled,isOnlineMeeting,"
    "onlineMeetingProvider,onlineMeeting,responseStatus,showAs"
)


class GraphError(RuntimeError):
    """Any failure talking to Microsoft. ``kind`` says what the user can do about it:
    ``signin`` (sign in again), ``network`` (no connection / VPN / proxy), ``throttled`` (wait until
    ``retry_after``), ``forbidden`` (permission / Conditional Access), ``server`` (Microsoft-side),
    ``error`` (anything else)."""

    kind = "error"


class NotSignedIn(GraphError):
    """No usable sign-in. ``reauth``: there was one, but Microsoft wants the user to sign in again
    (refresh token expired or revoked, password changed, Conditional Access)."""

    kind = "signin"

    def __init__(self, message: str, reauth: bool = False) -> None:
        super().__init__(message)
        self.reauth = reauth


class GraphNetworkError(GraphError):
    kind = "network"


class GraphThrottled(GraphError):
    kind = "throttled"

    def __init__(self, message: str, retry_after: float = 60.0) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class GraphForbidden(GraphError):
    kind = "forbidden"


class GraphServerError(GraphError):
    kind = "server"


# MSAL/AAD errors after which only an interactive sign-in helps (msal returns them as error dicts)
_REAUTH_ERRORS = ("invalid_grant", "interaction_required", "login_required", "consent_required", "invalid_client",
                  "unauthorized_client")
REAUTH_TEXT = ("Die Anmeldung bei Microsoft ist abgelaufen oder wurde zurückgezogen – bitte erneut bei Microsoft "
               "anmelden.")


def _http_exceptions() -> tuple[type[BaseException], ...]:
    return (requests.RequestException, ConnectionError, TimeoutError)


def build_persistence(location: Path) -> Any:
    """DPAPI-protected file on Windows; plain file elsewhere (development only)."""
    from msal_extensions import FilePersistence

    location.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        from msal_extensions import FilePersistenceWithDataProtection

        return FilePersistenceWithDataProtection(str(location))
    log.warning("Nicht-Windows-System: Token-Cache wird UNVERSCHLÜSSELT gespeichert (%s)", location)
    return FilePersistence(str(location))


class GraphAuth:
    def __init__(
        self,
        client_id: str,
        tenant_id: str,
        cache_path: Path,
        app_factory: Callable[..., Any] | None = None,
        timeout: float = 15.0,
    ) -> None:
        if not client_id:
            raise NotSignedIn("Keine Client-ID konfiguriert (calendar.client_id).")
        self.client_id = client_id
        self.authority = f"https://login.microsoftonline.com/{tenant_id or 'organizations'}"
        self.cache_path = cache_path
        self._app_factory = app_factory
        # msal's own HTTP client has NO timeout by default (msal 1.39: timeout=None): a refresh-token
        # request into a VPN/proxy black hole would hang for ever - holding this lock and the calendar's
        # "one refresh at a time" lock. Bounded for every request msal makes (discovery, token).
        self.timeout = timeout
        self._app: Any = None
        self._lock = threading.Lock()  # one token acquisition at a time (shared cache file)
        # diagnostics only (no secrets): when the last access token expires, the last outcome
        self.token_expires_at: datetime | None = None
        self.last_token_at: datetime | None = None
        self.last_error = ""
        self.needs_reauth = False

    def _get_app(self) -> Any:
        if self._app is None:
            if self._app_factory is not None:
                self._app = self._app_factory()
            else:
                import msal
                from msal_extensions import PersistedTokenCache

                cache = PersistedTokenCache(build_persistence(self.cache_path))
                self._app = msal.PublicClientApplication(
                    self.client_id, authority=self.authority, token_cache=cache, timeout=self.timeout
                )
        return self._app

    def token_silent(self, force_refresh: bool = False) -> str | None:
        """An access token without user interaction; ``None`` when nobody ever signed in.

        Raises :class:`NotSignedIn` (``reauth=True``) when Microsoft wants an interactive sign-in again
        (msal 1.39 ``acquire_token_silent`` folds that into ``None`` - the reason would be lost, so
        ``acquire_token_silent_with_error`` is used), :class:`GraphNetworkError` when the token
        endpoint is not reachable (msal lets network errors through when no cached token is left) and
        :class:`GraphServerError` for other token errors (after one retry)."""
        with self._lock:
            app = self._get_app()
            accounts = app.get_accounts()  # PersistedTokenCache re-reads the file when it changed
            if not accounts:
                self.needs_reauth = False
                return None
            silent = getattr(app, "acquire_token_silent_with_error", None) or app.acquire_token_silent
            result: Any = None
            for attempt in (1, 2):
                try:
                    if force_refresh:
                        result = silent(SCOPES, account=accounts[0], force_refresh=True)
                    else:
                        result = silent(SCOPES, account=accounts[0])
                except _http_exceptions() as exc:
                    self.last_error = f"Anmeldedienst nicht erreichbar: {exc}"
                    raise GraphNetworkError(f"Microsoft-Anmeldedienst nicht erreichbar ({exc}).") from exc
                if result and "access_token" in result:
                    now = datetime.now(UTC)
                    self.last_token_at = now
                    try:
                        self.token_expires_at = now + timedelta(seconds=float(result.get("expires_in") or 0))
                    except (TypeError, ValueError):
                        self.token_expires_at = None
                    self.last_error, self.needs_reauth = "", False
                    return str(result["access_token"])
                if not result:  # no refresh token for this account (cache emptied / rotated)
                    break
                error = str(result.get("error") or "")
                desc = str(result.get("error_description") or error).splitlines()[0][:300]
                if error in _REAUTH_ERRORS or result.get("suberror") or "AADSTS50173" in desc \
                        or "AADSTS700082" in desc or "AADSTS50076" in desc:
                    break
                log.info("Stille Anmeldung fehlgeschlagen (Versuch %d): %s", attempt, desc)
                self.last_error = desc
                if attempt == 2:
                    raise GraphServerError(f"Microsoft-Anmeldung gerade nicht möglich: {desc}")
            desc = ""
            if result:
                desc = str(result.get("error_description") or result.get("error") or "").splitlines()[0][:300]
            log.warning("Stille Anmeldung nicht möglich - erneute Anmeldung nötig: %s", desc or "kein Refresh-Token")
            self.last_error = desc or "kein gültiges Anmelde-Token mehr im Speicher"
            self.needs_reauth = True
            raise NotSignedIn(REAUTH_TEXT, reauth=True)

    def status(self) -> dict[str, Any]:
        """Sign-in state for diagnostics (no tokens): account, expiry of the last access token, last error."""
        try:
            who = self.account_username()
        except Exception as exc:  # DPAPI / cache file unreadable
            return {"account": "", "readable": False, "error": f"Token-Speicher nicht lesbar: {exc}"}
        return {"account": who or "", "readable": True, "needs_reauth": self.needs_reauth,
                "token_expires_at": self.token_expires_at.isoformat(timespec="seconds") if self.token_expires_at else "",
                "last_token_at": self.last_token_at.isoformat(timespec="seconds") if self.last_token_at else "",
                "error": self.last_error, "cache_file": str(self.cache_path),
                "cache_file_exists": self.cache_path.exists()}

    def login_interactive(self, timeout: int = 300) -> str:
        """Open the system browser for sign-in (redirect URI http://localhost)."""
        app = self._get_app()
        result = app.acquire_token_interactive(SCOPES, prompt="select_account", timeout=timeout)
        if "access_token" not in result:
            raise GraphError(
                "Anmeldung fehlgeschlagen: " + str(result.get("error_description") or result.get("error"))
            )
        self.needs_reauth, self.last_error = False, ""
        self.last_token_at = datetime.now(UTC)
        return str(result["access_token"])

    def token_for_scopes(self, scopes: list[str], interactive: bool = True) -> str:
        """Incremental consent: request an additional scope (e.g. Sites.Selected) only when needed.

        Used for the optional SharePoint upload; the calendar login keeps requesting
        only Calendars.Read + User.Read.
        """
        app = self._get_app()
        accounts = app.get_accounts()
        if accounts:
            result = app.acquire_token_silent(scopes, account=accounts[0])
            if result and "access_token" in result:
                return str(result["access_token"])
        if not interactive:
            raise NotSignedIn("Für den Upload ist eine zusätzliche Zustimmung nötig.")
        hint = str(accounts[0].get("username")) if accounts else None
        result = app.acquire_token_interactive(scopes, login_hint=hint, timeout=300)
        if "access_token" not in result:
            raise GraphError(
                "Zustimmung/Anmeldung fehlgeschlagen: " + str(result.get("error_description") or result.get("error"))
            )
        return str(result["access_token"])

    def account_username(self) -> str | None:
        accounts = self._get_app().get_accounts()
        return str(accounts[0].get("username")) if accounts else None

    def logout(self) -> None:
        app = self._get_app()
        for acc in app.get_accounts():
            app.remove_account(acc)


def parse_graph_datetime(obj: dict[str, Any]) -> datetime:
    """Graph returns {"dateTime": "2026-11-19T13:00:00.0000000", "timeZone": "UTC"}."""
    raw = str(obj["dateTime"])
    # Python's fromisoformat accepts at most 6 fractional digits on 3.11
    raw = re.sub(r"(\.\d{6})\d+", r"\1", raw)
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    tz = str(obj.get("timeZone", "UTC"))
    if dt.tzinfo is None:
        if tz.upper() in ("UTC", "Z", "COORDINATED UNIVERSAL TIME", "ETC/UTC"):
            return dt.replace(tzinfo=UTC)
        zone = _zone(tz)
        if zone is None:
            # dropping the event would make the meeting vanish from the picker; keep it, assume UTC
            log.warning("Unbekannte Zeitzone %r in einem Termin (Prefer-Header nicht beachtet?) - als UTC gelesen", tz)
            return dt.replace(tzinfo=UTC)
        dt = dt.replace(tzinfo=zone)
    return dt


# Windows time-zone names Graph may return when the Prefer header is not honoured (most common ones)
_WINDOWS_ZONES = {
    "w. europe standard time": "Europe/Berlin", "central europe standard time": "Europe/Budapest",
    "romance standard time": "Europe/Paris", "central european standard time": "Europe/Warsaw",
    "gmt standard time": "Europe/London", "greenwich standard time": "Atlantic/Reykjavik",
    "e. europe standard time": "Europe/Chisinau", "fle standard time": "Europe/Kiev",
    "eastern standard time": "America/New_York", "pacific standard time": "America/Los_Angeles",
    "central standard time": "America/Chicago", "mountain standard time": "America/Denver",
    "india standard time": "Asia/Kolkata", "china standard time": "Asia/Shanghai",
    "tokyo standard time": "Asia/Tokyo", "aus eastern standard time": "Australia/Sydney",
}


def _zone(name: str) -> Any:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    for candidate in (_WINDOWS_ZONES.get(name.strip().lower()), name.strip()):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return None


def _email_person(obj: dict[str, Any] | None, role: str) -> Person | None:
    if not obj:
        return None
    ea = obj.get("emailAddress") or {}
    name = str(ea.get("name") or "").strip()
    email = str(ea.get("address") or "").strip()
    if not name and not email:
        return None
    return Person(name=name or email, email=email, role=role)


def parse_graph_event(item: dict[str, Any]) -> CalendarEvent:
    attendees: list[Person] = []
    status: dict[str, dict[str, str]] = {}
    for a in item.get("attendees") or []:
        kind = str(a.get("type", "")).lower()
        if kind == "resource":  # meeting rooms
            continue
        p = _email_person(a, "attendee")
        if p:
            attendees.append(p)
            response = str((a.get("status") or {}).get("response") or "").lower()
            status[p.key()] = {"type": kind or "required", "response": response or "none"}
    online = item.get("onlineMeeting") or {}
    provider = str(item.get("onlineMeetingProvider") or "")
    response = str((item.get("responseStatus") or {}).get("response") or "").lower()
    all_day = bool(item.get("isAllDay"))
    start, end = parse_graph_datetime(item["start"]), parse_graph_datetime(item["end"])
    if all_day:
        # all-day entries are dates, not instants: midnight of the LOCAL day (Graph sends 00:00 in the
        # requested zone, i.e. UTC midnight = 01:00 in Berlin otherwise)
        start = start.replace(tzinfo=None).astimezone()
        end = end.replace(tzinfo=None).astimezone()
    return CalendarEvent(
        id=str(item.get("id", "")),
        subject=str(item.get("subject") or "").strip(),
        start=start,
        end=end,
        organizer=_email_person(item.get("organizer"), "organizer"),
        attendees=attendees,
        is_online=bool(item.get("isOnlineMeeting")) or provider.lower() in ("teamsforbusiness", "skypeforbusiness"),
        is_all_day=all_day,
        is_cancelled=bool(item.get("isCancelled")),
        declined=response == "declined",
        show_as=str(item.get("showAs") or ""),
        source="graph",
        join_url=str(online.get("joinUrl") or ""),
        attendee_status=status,
    )


def _retry_after(resp: Any, now: Callable[[], datetime] = lambda: datetime.now(UTC)) -> float | None:
    """Seconds from ``Retry-After`` - delay-seconds or an HTTP-date (RFC 9110), 1 s to 1 h."""
    raw = str((getattr(resp, "headers", None) or {}).get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        secs = float(raw)
    except ValueError:
        from email.utils import parsedate_to_datetime

        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        secs = (when - now()).total_seconds()
    if secs != secs:  # NaN
        return None
    return max(1.0, min(3600.0, secs))


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class GraphClient:
    def __init__(
        self,
        token_provider: Callable[[], str | None],
        session: requests.Session | None = None,
        timeout: float = 8.0,
        auth: GraphAuth | None = None,
    ) -> None:
        self._token_provider = token_provider
        self._session = session or requests.Session()
        self._timeout = timeout
        self.auth = auth  # for diagnostics and the one forced token refresh after a 401

    def _get(self, url: str, params: dict[str, str] | None = None) -> dict[str, Any]:
        resp = self._request(url, params, self._token_provider())
        if resp.status_code == 401 and self.auth is not None:
            # the access token was revoked before its expiry: one retry with a freshly refreshed one
            resp = self._request(url, params, self.auth.token_silent(force_refresh=True))
        if resp.status_code == 401:
            if self.auth is not None:
                self.auth.needs_reauth = True
            raise NotSignedIn(REAUTH_TEXT, reauth=True)
        if resp.status_code == 403:
            raise GraphForbidden("Microsoft verweigert den Kalenderzugriff (Berechtigung Calendars.Read oder eine "
                                 f"Richtlinie des Unternehmens, z. B. Anmeldung nur im Firmennetz): {resp.text[:200]}")
        if resp.status_code in (429, 503, 504) or resp.status_code >= 500:
            retry = _retry_after(resp)
            if resp.status_code == 429 or (resp.status_code == 503 and retry is not None):
                raise GraphThrottled(f"Microsoft bremst die Abfragen (HTTP {resp.status_code}).", retry or 60.0)
            raise GraphServerError(f"Microsoft Graph antwortet mit einem Fehler (HTTP {resp.status_code}).")
        if resp.status_code >= 400:
            raise GraphError(f"Graph-Fehler {resp.status_code}: {resp.text[:300]}")
        try:
            data = resp.json()
        except ValueError as exc:  # a captive portal / proxy page instead of JSON
            raise GraphNetworkError("Unerwartete Antwort statt Microsoft Graph (Proxy, VPN oder WLAN-Anmeldeseite?).") \
                from exc
        if not isinstance(data, dict):
            raise GraphError("Unerwartete Antwort von Graph")
        return data

    def _request(self, url: str, params: dict[str, str] | None, token: str | None) -> Any:
        if not token:
            raise NotSignedIn("Nicht bei Microsoft angemeldet.")
        headers = {
            "Authorization": f"Bearer {token}",
            "Prefer": 'outlook.timezone="UTC"',
            "Accept": "application/json",
        }
        try:
            return self._session.get(url, params=params, headers=headers, timeout=self._timeout)
        except requests.RequestException as exc:
            raise GraphNetworkError(f"Microsoft Graph nicht erreichbar: {exc}") from exc

    def get_me_raw(self) -> dict[str, Any]:
        return self._get(f"{GRAPH}/me", {"$select": "displayName,givenName,mail,userPrincipalName"})

    def get_me(self) -> Person:
        data = self.get_me_raw()
        return Person(
            name=str(data.get("displayName") or ""),
            email=str(data.get("mail") or data.get("userPrincipalName") or ""),
            role="self",
        )

    def calendar_view(self, start: datetime, end: datetime, max_pages: int = 10) -> list[CalendarEvent]:
        url: str | None = f"{GRAPH}/me/calendarView"
        params: dict[str, str] | None = {
            "startDateTime": _iso_utc(start),
            "endDateTime": _iso_utc(end),
            "$select": _EVENT_FIELDS,
            "$orderby": "start/dateTime",
            "$top": "50",
        }
        events: list[CalendarEvent] = []
        pages = 0
        while url and pages < max_pages:
            data = self._get(url, params)
            for item in data.get("value", []):
                try:
                    events.append(parse_graph_event(item))
                except (KeyError, ValueError, GraphError):
                    log.exception("Termin konnte nicht gelesen werden: %r", item.get("id"))
            url = data.get("@odata.nextLink")
            params = None  # nextLink already contains the query
            pages += 1
        if url:
            log.warning("Kalender: mehr als %d Seiten - weitere Termine nicht abgerufen", max_pages)
        log.info("Kalender: %d Termin(e) zwischen %s und %s (%d Seite(n))", len(events), _iso_utc(start),
                 _iso_utc(end), pages)
        return events

# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Small, defensive CalDAV client used by the read-only Phase 1 adapter.

The client deliberately does not follow redirects implicitly.  Every URL used
for a request is validated and resolved again, which keeps a user-controlled
calendar endpoint from becoming an arbitrary internal HTTP probe.
"""
from __future__ import annotations

import base64
import ipaddress
import json
import re
import socket
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree as DefusedET
from dateutil.rrule import rrulestr

from .providers import CalendarProvider, CalendarProviderError

MAX_RESPONSE_BYTES = 2_000_000
MAX_QUERY_DAYS = 31  # one server request; longer ranges are split
MAX_RANGE_DAYS = 100  # the longest planning horizon is 90 days
MAX_RECURRENCE_OCCURRENCES = 500
PARSE_BUDGET_SEC = 5.0  # total time to expand events for one availability request
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
DAV_NS = "DAV:"
CAL_NS = "urn:ietf:params:xml:ns:caldav"
CARD_NS = "http://calendarserver.org/ns/"


class CalDAVError(CalendarProviderError):
    """Provider error with a safe, user-facing explanation."""

    def __init__(self, message: str, public_message: str, *, reauth: bool = False):
        super().__init__(message, reauth=reauth)
        self.public_message = public_message


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(element, name: str):
    return next((item for item in element.iter() if _local_name(item.tag) == name), None)


def _href(element) -> Optional[str]:
    node = _child(element, "href")
    return (node.text or "").strip() if node is not None and node.text else None


def _safe_ip(host: str, *, development: bool) -> None:
    try:
        address = ipaddress.ip_address(host)
        addresses = [address]
    except ValueError:
        try:
            addresses = [ipaddress.ip_address(item[4][0]) for item in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]
        except OSError as exc:
            raise CalDAVError("DNS lookup failed", "The calendar server name could not be resolved.") from exc
    if not addresses:
        raise CalDAVError("no DNS addresses", "The calendar server name did not resolve.")
    for address in addresses:
        if development and address.is_loopback:
            continue
        if not address.is_global:
            raise CalDAVError("non-public address", "For safety, Flowboard cannot connect to private or reserved calendar server addresses.")


def validate_url(value: str, *, development: bool = False) -> str:
    """Validate a user-supplied CalDAV endpoint before every request."""
    parsed = urlparse((value or "").strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise CalDAVError("invalid endpoint", "Enter an HTTPS calendar server URL without embedded credentials.")
    if parsed.scheme != "https" and not (development and parsed.hostname in {"127.0.0.1", "::1", "localhost"}):
        raise CalDAVError("TLS required", "CalDAV connections require HTTPS outside local development fixtures.")
    if parsed.port is not None and not (development and parsed.hostname in {"127.0.0.1", "::1", "localhost"}) and parsed.port != 443:
        raise CalDAVError("unsafe port", "The calendar server must use HTTPS on port 443.")
    _safe_ip(parsed.hostname, development=development)
    return parsed.geturl().rstrip("/") + ("/" if parsed.path.endswith("/") else "")


def _origin(url: str) -> Tuple[str, str, int]:
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    return scheme, (parsed.hostname or "").lower(), parsed.port or (443 if scheme == "https" else 80)


def _allowed_origins(token: Dict[str, Any]) -> set:
    """Servers this login may be sent to: only ones the user typed in."""
    return {_origin(url) for url in (token["endpoint"], token.get("calendar_url")) if url}


def _check_deadline(deadline: float) -> None:
    if time.monotonic() > deadline:
        raise CalDAVError("event expansion timed out", "This calendar has repeating events that take too long to read.")


@contextmanager
def _time_limit(deadline: float) -> Iterator[None]:
    """Stop dateutil once the deadline passes.

    A repeat rule can loop for minutes without ever producing a date (every
    second since 1970, or every 30 February), so checking the results is not
    enough.  The trace hook runs on each Python call dateutil makes, in this
    thread only.
    """
    previous = sys.gettrace()

    def check(frame, event, arg):
        _check_deadline(deadline)
        return None

    sys.settrace(check)
    try:
        yield
    finally:
        sys.settrace(previous)


def _zone(name: str):
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def _unfold_ics(text: str) -> List[str]:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: List[str] = []
    for line in lines:
        if line.startswith((" ", "\t")) and out:
            out[-1] += line[1:]
        else:
            out.append(line)
    return out


def _property(line: str) -> Tuple[str, Dict[str, str], str]:
    name, _, value = line.partition(":")
    parts = name.split(";")
    params: Dict[str, str] = {}
    for part in parts[1:]:
        key, _, val = part.partition("=")
        params[key.upper()] = val.strip('"')
    return parts[0].upper(), params, value.strip()


def _parse_ical_dt(value: str, params: Dict[str, str], default_tz: str = "UTC") -> Tuple[datetime, bool]:
    is_date = params.get("VALUE", "").upper() == "DATE" or (len(value) == 8 and value.isdigit())
    if is_date:
        return datetime.strptime(value[:8], "%Y%m%d").replace(tzinfo=_zone(params.get("TZID", default_tz))), True
    raw = value.strip()
    if raw.endswith("Z"):
        return datetime.strptime(raw[:-1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc), False
    dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    return dt.replace(tzinfo=_zone(params.get("TZID", default_tz))), False


def _parse_duration(value: str) -> timedelta:
    match = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?", value or "")
    if not match:
        return timedelta(hours=1)
    weeks, days, hours, minutes, seconds = (float(part or 0) for part in match.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _parse_events(ics_text: str) -> Tuple[List[Dict[str, Any]], str]:
    default_tz = "UTC"
    events: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    nested = 0  # inside a VALARM, whose DURATION is not the event's
    for line in _unfold_ics(ics_text):
        name, params, value = _property(line)
        if current is None:
            if name == "BEGIN" and value.upper() == "VEVENT":
                current, nested = {}, 0
            elif name == "X-WR-TIMEZONE":
                default_tz = value
        elif name == "BEGIN":
            nested += 1
        elif name == "END":
            if nested:
                nested -= 1
            else:
                if current:
                    events.append(current)
                current = None
        elif not nested:
            current.setdefault(name, []).append((params, value))
    return events, default_tz


def _utc_times(entries: List[Tuple[Dict[str, str], str]], default_tz: str) -> set:
    out = set()
    for params, value in entries:
        for raw in value.split(","):
            try:
                out.add(_parse_ical_dt(raw, params, default_tz)[0].astimezone(timezone.utc))
            except (ValueError, OverflowError):
                pass
    return out


def _occurrences(rule_text: str, dtstart: datetime, duration: timedelta, start: datetime, end: datetime, deadline: float) -> List[datetime]:
    out: List[datetime] = []
    with _time_limit(deadline):
        for occurrence in rrulestr(rule_text, dtstart=dtstart, cache=False):
            if occurrence >= end or len(out) >= MAX_RECURRENCE_OCCURRENCES:
                break
            if occurrence + duration > start:
                out.append(occurrence)
    return out


def _event_intervals(ics_text: str, start: datetime, end: datetime, deadline: Optional[float] = None) -> List[Tuple[datetime, datetime]]:
    if deadline is None:
        deadline = time.monotonic() + PARSE_BUDGET_SEC
    events, default_tz = _parse_events(ics_text)

    # A moved or cancelled occurrence is its own VEVENT that names the original
    # time in RECURRENCE-ID.  It replaces that date in the repeating event.
    replaced: Dict[str, set] = {}
    for event in events:
        if "RECURRENCE-ID" in event:
            uid = event.get("UID", [({}, "")])[0][1]
            replaced.setdefault(uid, set()).update(_utc_times(event["RECURRENCE-ID"], default_tz))

    output: List[Tuple[datetime, datetime]] = []
    for event in events:
        _check_deadline(deadline)
        if any(value.upper() == "CANCELLED" for _, value in event.get("STATUS", [])):
            continue
        if any(value.upper() == "TRANSPARENT" for _, value in event.get("TRANSP", [])):
            continue
        dtstart_entry = (event.get("DTSTART") or [({}, "")])[0]
        if not dtstart_entry[1]:
            continue
        try:
            dtstart, all_day = _parse_ical_dt(dtstart_entry[1], dtstart_entry[0], default_tz)
            if "DTEND" in event:
                dtend, _ = _parse_ical_dt(event["DTEND"][0][1], event["DTEND"][0][0], default_tz)
            elif "DURATION" in event:
                dtend = dtstart + _parse_duration(event["DURATION"][0][1])
            else:
                # RFC 5545: no end means the whole day for a date, no time at all otherwise
                dtend = dtstart + timedelta(days=1 if all_day else 0)
        except (ValueError, OverflowError):
            continue
        duration = max(timedelta(minutes=1), dtend - dtstart)
        occurrences = [dtstart]
        excluded = _utc_times(event.get("EXDATE", []), default_tz)
        if "RRULE" in event and "RECURRENCE-ID" not in event:
            excluded |= replaced.get(event.get("UID", [({}, "")])[0][1], set())
            try:
                occurrences = _occurrences(event["RRULE"][0][1], dtstart, duration, start, end, deadline)
            except (ValueError, OverflowError, TypeError):
                occurrences = [dtstart]
        for occurrence in occurrences:
            s = occurrence.astimezone(timezone.utc)
            e = (occurrence + duration).astimezone(timezone.utc)
            if s not in excluded and e > start and s < end:
                output.append((max(s, start), min(e, end)))
    return output


class CalDAVProvider(CalendarProvider):
    id = "caldav"
    name = "CalDAV (mailcow / SOGo)"
    scopes = "caldav read-only"
    supports_writes = False

    @property
    def configured(self) -> bool:
        # CalDAV is configured per user, not with a global server secret.
        return True

    @staticmethod
    def token_expired(token: Dict[str, Any]) -> bool:
        return False

    def _headers(self, token: Dict[str, Any]) -> Dict[str, str]:
        raw = f"{token.get('username', '')}:{token.get('password', '')}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii"), "User-Agent": "Flowboard-CalDAV/1"}

    def _request(self, token: Dict[str, Any], method: str, url: str, *, headers: Optional[Dict[str, str]] = None, content: str = "") -> httpx.Response:
        development = bool(token.get("development"))
        current = validate_url(url, development=development)
        allowed = _allowed_origins(token)
        request_headers = self._headers(token)
        request_headers.update(headers or {})
        with httpx.Client(timeout=TIMEOUT, follow_redirects=False, trust_env=False) as client:
            for _ in range(4):
                # Never hand the user's login to a server they did not enter,
                # whether it came from a redirect or a link in a response.
                if _origin(current) not in allowed:
                    raise CalDAVError("cross-origin request", "The calendar server pointed to a different server. If you trust that server, enter its address as the server URL.")
                try:
                    response = client.request(method, current, headers=request_headers, content=content)
                except httpx.HTTPError as exc:
                    raise CalDAVError("network failure", "The calendar server timed out or could not be reached.") from exc
                if len(response.content) > MAX_RESPONSE_BYTES:
                    raise CalDAVError("response too large", "The calendar server returned more data than Flowboard allows.")
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        break
                    current = validate_url(urljoin(current, location), development=development)
                    continue
                if response.status_code in {401, 403}:
                    raise CalDAVError("authorization failed", "The calendar server rejected these credentials or permissions.", reauth=True)
                if response.status_code >= 400:
                    if response.status_code == 404:
                        msg = "The calendar URL was not found. Check the server or SOGo calendar URL."
                    elif response.status_code == 405:
                        msg = "This server does not support the required CalDAV operation at that URL."
                    else:
                        msg = "The calendar server returned an error. Check the URL and account permissions."
                    raise CalDAVError(f"HTTP {response.status_code}", msg)
                return response
        raise CalDAVError("redirect failure", "The calendar server returned an unsafe or incomplete redirect.")

    def _propfind(self, token: Dict[str, Any], url: str, body: str, depth: str = "0") -> List[Tuple[str, Any]]:
        response = self._request(token, "PROPFIND", url, headers={"Depth": depth, "Content-Type": "application/xml; charset=utf-8"}, content=body)
        try:
            root = DefusedET.fromstring(response.content)
        except Exception as exc:
            raise CalDAVError("invalid XML", "The calendar server returned an invalid CalDAV response.") from exc
        rows = []
        for item in root.iter():
            if _local_name(item.tag) == "response":
                href = _href(item)
                if href:
                    rows.append((href, item))
        return rows

    def _discover_home(self, token: Dict[str, Any]) -> str:
        body = '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><d:current-user-principal/><d:principal-URL/><c:calendar-home-set/><d:resourcetype/><d:displayname/></d:prop></d:propfind>'
        candidates = [token["endpoint"]]
        username = str(token.get("username") or "").strip()
        if username:
            # SOGo deployments commonly expose the authenticated user's home
            # directly at /SOGo/dav/<username>/Calendar/ even when the DAV root
            # does not advertise current-user-principal properties.
            user_path = quote(username, safe="@") + "/"
            candidates.extend((
                urljoin(token["endpoint"], user_path),
                urljoin(token["endpoint"], user_path + "Calendar/"),
            ))
        last_error: Optional[CalDAVError] = None
        for candidate in candidates:
            try:
                rows = self._propfind(token, candidate, body)
            except CalDAVError as exc:
                if exc.reauth:
                    raise
                last_error = exc
                continue
            if not rows:
                continue
            _, item = rows[0]
            home_property = _child(item, "calendar-home-set")
            direct = _href(home_property) if home_property is not None else None
            if direct:
                return validate_url(urljoin(candidate, direct), development=bool(token.get("development")))
            principal_property = _child(item, "current-user-principal")
            principal = _href(principal_property) if principal_property is not None else None
            if principal:
                principal_url = validate_url(urljoin(candidate, principal), development=bool(token.get("development")))
                principal_rows = self._propfind(token, principal_url, body)
                if principal_rows:
                    _, principal_item = principal_rows[0]
                    principal_home_property = _child(principal_item, "calendar-home-set")
                    home = _href(principal_home_property) if principal_home_property is not None else None
                    if home:
                        return validate_url(urljoin(principal_url, home), development=bool(token.get("development")))
            if candidate.rstrip("/").endswith("/Calendar"):
                return validate_url(candidate, development=bool(token.get("development")))
        if last_error:
            raise last_error
        raise CalDAVError("no calendar home", "The server did not expose a usable CalDAV calendar home.")

    def _list(self, token: Dict[str, Any]) -> List[Dict[str, Any]]:
        home = token.get("calendar_home_set") or self._discover_home(token)
        token["calendar_home_set"] = home
        body = '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/"><d:prop><d:displayname/><d:resourcetype/><c:calendar-description/><c:supported-calendar-component-set/><c:calendar-timezone/><cs:calendar-color/></d:prop></d:propfind>'
        rows = self._propfind(token, home, body, depth="1")
        out: List[Dict[str, Any]] = []
        for href, item in rows:
            resource = _child(item, "resourcetype")
            if resource is None or not any(_local_name(child.tag) == "calendar" for child in resource):
                continue
            if _origin(urljoin(home, href)) not in _allowed_origins(token):
                continue
            display = _child(item, "displayname")
            out.append({"id": validate_url(urljoin(home, href), development=bool(token.get("development")))[:255], "name": ((display.text if display is not None else "") or "Calendar")[:255], "primary": not out})
        if not out:
            out = self._sogo_api_calendars(token)
        if not out:
            raise CalDAVError("no calendars", "No readable calendars were found for this account.")
        return out

    def _sogo_api_calendars(self, token: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Use SOGo's authenticated UserFolder API when DAV listing is sparse."""
        endpoint = urlparse(token["endpoint"])
        marker = "/dav/"
        path_lower = endpoint.path.lower()
        if marker not in path_lower:
            return []
        prefix = endpoint.path[:path_lower.index(marker)].rstrip("/")
        api_path = (prefix or "") + "/SOGoAPI/UserFolder"
        api_url = endpoint._replace(path=api_path, params="", query="", fragment="").geturl()
        try:
            response = self._request(token, "GET", api_url, headers={"Accept": "application/json"})
            data = json.loads(response.text)
        except (CalDAVError, ValueError):
            return []
        out: List[Dict[str, Any]] = []
        for item in data.get("calendar") or []:
            if not isinstance(item, dict) or not item.get("url"):
                continue
            raw_url = urljoin(token["endpoint"], str(item["url"]))
            parsed = urlparse(raw_url)
            # SOGo may advertise its internal HTTP scheme; only normalize it
            # when the returned host is exactly the already validated endpoint.
            if parsed.netloc == endpoint.netloc and parsed.scheme in {"http", "https"}:
                raw_url = parsed._replace(scheme=endpoint.scheme).geturl()
            try:
                calendar_id = validate_url(raw_url, development=bool(token.get("development")))[:255]
            except CalDAVError:
                continue
            if _origin(calendar_id) not in _allowed_origins(token):
                continue
            out.append({"id": calendar_id, "name": str(item.get("name") or "Calendar")[:255], "primary": not out})
        return out

    def connect(self, server_url: str, username: str, password: str, calendar_url: str = "", *, development: bool = False) -> Tuple[Dict[str, Any], Dict[str, str], List[Dict[str, Any]]]:
        endpoint = validate_url(server_url, development=development)
        if not username.strip() or not password:
            raise CalDAVError("missing credentials", "Enter the CalDAV username and secret/app password.")
        token: Dict[str, Any] = {"endpoint": endpoint, "username": username.strip()[:254], "password": password, "development": development}
        if calendar_url.strip():
            token["calendar_url"] = token["calendar_home_set"] = validate_url(calendar_url, development=development)
        calendars = self._list(token)
        return token, {"email": username.strip()[:254], "id": endpoint[:255]}, calendars

    def list_calendars(self, token: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self._list(token)

    def free_busy(self, token: Dict[str, Any], calendar_id: str, start: datetime, end: datetime) -> List[Tuple[datetime, datetime]]:
        if end <= start or end - start > timedelta(days=MAX_RANGE_DAYS):
            raise CalDAVError("range too large", f"Availability requests are limited to {MAX_RANGE_DAYS} days.")
        url = validate_url(calendar_id or token.get("calendar_home_set", token["endpoint"]), development=bool(token.get("development")))
        # A repeating event comes back in every chunk, so expand each one once.
        calendars: Dict[str, None] = {}
        chunk = start
        while chunk < end:
            chunk_end = min(end, chunk + timedelta(days=MAX_QUERY_DAYS))
            calendars.update(dict.fromkeys(self._calendar_data(token, url, chunk, chunk_end)))
            chunk = chunk_end
        deadline = time.monotonic() + PARSE_BUDGET_SEC
        intervals: List[Tuple[datetime, datetime]] = []
        for calendar in calendars:
            intervals.extend(_event_intervals(calendar, start, end, deadline))
        return intervals

    def _calendar_data(self, token: Dict[str, Any], url: str, start: datetime, end: datetime) -> List[str]:
        body = f'<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:prop><c:calendar-data/></d:prop><c:filter><c:comp-filter name="VCALENDAR"><c:comp-filter name="VEVENT"><c:time-range start="{start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}" end="{end.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")}"/></c:comp-filter></c:filter></c:calendar-query>'
        response = self._request(token, "REPORT", url, headers={"Depth": "1", "Content-Type": "application/xml; charset=utf-8", "Accept": "application/xml, text/calendar"}, content=body)
        text = response.text
        calendars: List[str] = []
        if text.lstrip("\ufeff \r\n").startswith("BEGIN:VCALENDAR"):
            calendars.append(text)
        else:
            try:
                root = DefusedET.fromstring(response.content)
                for node in root.iter():
                    if _local_name(node.tag) == "calendar-data" and node.text:
                        calendars.append(node.text)
            except Exception as exc:
                raise CalDAVError("invalid calendar data", "The calendar server returned invalid event data.") from exc
        return calendars

    def create_event(self, token, calendar_id, ev):
        raise CalendarProviderError("CalDAV event writes are not enabled yet")

    def update_event(self, token, calendar_id, event_id, ev):
        raise CalendarProviderError("CalDAV event writes are not enabled yet")

    def delete_event(self, token, calendar_id, event_id):
        raise CalendarProviderError("CalDAV event writes are not enabled yet")


# Complete the provider registry when this module was imported first.
from . import providers as _provider_registry  # noqa: E402
_provider_registry.CALENDAR_PROVIDERS["caldav"] = CalDAVProvider


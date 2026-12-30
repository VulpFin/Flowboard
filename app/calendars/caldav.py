# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Small, defensive CalDAV client: busy time, and events made from tasks.

The client deliberately does not follow redirects implicitly.  Every URL used
for a request is validated and resolved again, and the connection goes to the
address that passed the check, which keeps a user-controlled calendar endpoint
from becoming an arbitrary internal HTTP probe.

Writes only ever touch events Flowboard created: their names are made from the
task's id, and each request carries the version (ETag) it is meant to replace.
"""
from __future__ import annotations

import base64
import io
import ipaddress
import json
import re
import socket
import sys
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx
from defusedxml import ElementTree as DefusedET
from dateutil.rrule import rrulestr
from dateutil.tz import tzical

from ..models.calendar import CALDAV_READ_ONLY
from .ics import _esc, _fold, PRODID
from .providers import CalendarEventDetached, CalendarEventGone, CalendarProvider, CalendarProviderError

MAX_RESPONSE_BYTES = 2_000_000
MAX_QUERY_DAYS = 31  # one server request; longer ranges are split
MAX_RANGE_DAYS = 100  # the longest planning horizon is 90 days
MAX_BUSY_INTERVALS = 10_000  # more than this is refused, never cut short
PARSE_BUDGET_SEC = 5.0  # total time to expand events for one availability request
TIMEOUT = httpx.Timeout(15.0, connect=8.0)
MAX_RESPONSE_SEC = 30.0  # whole response; the timeout above restarts with every read
DAV_NS = "DAV:"
CAL_NS = "urn:ietf:params:xml:ns:caldav"
CARD_NS = "http://calendarserver.org/ns/"
MAX_CALENDAR_URL = 255  # what the database column holds; a cut-off address is a wrong one
EVENT_NAME = re.compile(r"flowboard-([0-9a-f-]{8,80})\.ics")
# What Flowboard rewrites in its own events. The rest, such as reminders, is the user's.
OWNED_PROPERTIES = {"SUMMARY", "DESCRIPTION", "X-ALT-DESC", "DTSTART", "DTEND", "DURATION", "DTSTAMP", "LAST-MODIFIED", "SEQUENCE", "X-MICROSOFT-CDO-ALLDAYEVENT"}
# Changing a repeating event would change every date, and changing one with guests
# makes many servers email them.
DETACHING_PROPERTIES = {"RRULE", "RDATE", "EXDATE", "RECURRENCE-ID", "ATTENDEE"}


class CalDAVError(CalendarProviderError):
    """Provider error with a safe, user-facing explanation."""

    def __init__(self, message: str, public_message: str, *, reauth: bool = False, status: int = 0, no_reply: bool = False):
        super().__init__(message, public_message, reauth=reauth)
        self.status = status
        self.no_reply = no_reply  # the request was sent, so the server may have acted on it


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child(element, name: str):
    return next((item for item in element.iter() if _local_name(item.tag) == name), None)


def _href(element) -> Optional[str]:
    node = _child(element, "href")
    return (node.text or "").strip() if node is not None and node.text else None


def _safe_ip(host: str, *, development: bool) -> List[str]:
    """Resolve a host, refusing it unless every address is public."""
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
    return list(dict.fromkeys(str(address) for address in addresses))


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


class _Zones:
    """Time zones for one calendar: IANA names, else the calendar's own VTIMEZONE."""

    def __init__(self, default: str = "UTC") -> None:
        self.default = default  # for whole days and times without a zone
        self.definitions: Dict[str, str] = {}
        self._known: Dict[str, Any] = {}

    def get(self, name: Optional[str], *, strict: bool = True):
        name = name or self.default
        if name not in self._known:
            self._known[name] = self._find(name)
        zone = self._known[name]
        if zone is None:
            if strict and name != self.default:
                # guessing would put the event at the wrong time
                raise CalDAVError("unknown time zone", "This calendar uses a time zone Flowboard does not recognise.")
            return timezone.utc
        return zone

    def _find(self, name: str):
        # some programs prefix the IANA name: /example.org/2005/America/New_York
        parts = name.strip("/").split("/")
        for candidate in [name] + ["/".join(parts[-n:]) for n in (3, 2) if len(parts) > n]:
            try:
                return ZoneInfo(candidate)
            except Exception:
                pass
        if name in self.definitions:
            try:
                return tzical(io.StringIO(self.definitions[name])).get()
            except (ValueError, KeyError, IndexError, TypeError, OverflowError):
                pass
        return None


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


def _parse_ical_dt(value: str, params: Dict[str, str], zones: _Zones) -> Tuple[datetime, bool]:
    is_date = params.get("VALUE", "").upper() == "DATE" or (len(value) == 8 and value.isdigit())
    if is_date:
        return datetime.strptime(value[:8], "%Y%m%d").replace(tzinfo=zones.get(None, strict=False)), True
    raw = value.strip()
    if raw.endswith("Z"):
        return datetime.strptime(raw[:-1], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc), False
    dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    return dt.replace(tzinfo=zones.get(params.get("TZID"))), False


def _parse_duration(value: str) -> timedelta:
    match = re.fullmatch(r"P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?", value or "")
    if not match:
        return timedelta(hours=1)
    weeks, days, hours, minutes, seconds = (float(part or 0) for part in match.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds)


def _parse_events(ics_text: str, zone: str) -> Tuple[List[Dict[str, Any]], _Zones]:
    zones = _Zones(zone)
    events: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    nested = 0  # inside a VALARM, whose DURATION is not the event's
    zone_lines: Optional[List[str]] = None
    zone_id = ""
    for line in _unfold_ics(ics_text):
        name, params, value = _property(line)
        if zone_lines is not None:
            zone_lines.append(line.strip())
            if name == "TZID":
                zone_id = value
            elif name == "END" and value.upper() == "VTIMEZONE":
                zones.definitions[zone_id] = "\n".join(zone_lines)
                zone_lines = None
        elif current is None:
            if name == "BEGIN" and value.upper() == "VEVENT":
                current, nested = {}, 0
            elif name == "BEGIN" and value.upper() == "VTIMEZONE":
                zone_lines, zone_id = [line.strip()], ""
            elif name == "X-WR-TIMEZONE":
                zones.default = value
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
    return events, zones


def _skipped(entries: List[Tuple[Dict[str, str], str]], all_day: bool, zones: _Zones) -> set:
    """Occurrences named by EXDATE or RECURRENCE-ID: UTC times, or dates for whole days.

    SOGo writes a time (midnight UTC) even when the event is all day, and some
    programs write only a date for an event that has a time.
    """
    out: set = set()
    for params, value in entries:
        for raw in value.split(","):
            try:
                when, is_date = _parse_ical_dt(raw.strip(), params, zones)
                out.add(when.date() if all_day or is_date else when.astimezone(timezone.utc))
            except (ValueError, OverflowError):
                pass
    return out


def _check_count(count: int) -> None:
    if count > MAX_BUSY_INTERVALS:
        raise CalDAVError("too many events", "This calendar has more events in that period than Flowboard can read.")


def _utc_until(rule_text: str, dtstart: datetime, all_day: bool) -> str:
    """The rule with its last date in UTC, the only form dateutil takes here.

    All-day events end on a date (`UNTIL=20270705`), and some programs write a
    date or a local time for other events too. A date includes that whole day.
    """
    def convert(match: "re.Match[str]") -> str:
        day, clock_time, utc = match.groups()
        if clock_time and utc and not all_day:
            return match.group(0)
        if all_day or not clock_time:
            clock_time = "T235959"
        last = datetime.strptime(day + clock_time.upper(), "%Y%m%dT%H%M%S").replace(tzinfo=dtstart.tzinfo)
        try:
            last = last.astimezone(timezone.utc)
        except OverflowError:  # 99991231, meaning "for ever"
            pass
        return f"UNTIL={last:%Y%m%dT%H%M%SZ}"

    return re.sub(r"UNTIL=(\d{8})(T\d{6})?(Z?)", convert, rule_text, flags=re.IGNORECASE)


def _repeats(rule_text: str, dtstart: datetime, duration: timedelta, start: datetime, end: datetime, all_day: bool) -> List[datetime]:
    out: List[datetime] = []
    for occurrence in rrulestr(_utc_until(rule_text, dtstart, all_day), dtstart=dtstart, cache=False):
        if occurrence >= end:
            break
        if occurrence + duration > start:
            out.append(occurrence)
            _check_count(len(out))
    return out


def _extra_dates(entries: List[Tuple[Dict[str, str], str]], duration: timedelta, zones: _Zones) -> List[Tuple[datetime, timedelta]]:
    """RDATE: extra occurrences, optionally as start/end or start/duration."""
    out: List[Tuple[datetime, timedelta]] = []
    for params, value in entries:
        for raw in value.split(","):
            first, _, last = raw.strip().partition("/")
            try:
                begins, _all_day = _parse_ical_dt(first, params, zones)
                if not last:
                    length = duration
                elif last.startswith("P"):
                    length = _parse_duration(last)
                else:
                    length = _parse_ical_dt(last, params, zones)[0] - begins
            except (ValueError, OverflowError):
                continue
            out.append((begins, max(timedelta(minutes=1), length)))
    return out


def _event_intervals(ics_text: str, start: datetime, end: datetime, deadline: Optional[float] = None, zone: str = "UTC") -> List[Tuple[datetime, datetime]]:
    """`zone`: where the user is, for whole days and times without a zone."""
    if deadline is None:
        deadline = time.monotonic() + PARSE_BUDGET_SEC
    # Time zone definitions hold repeat rules too, so the limit covers everything.
    with _time_limit(deadline):
        return _expand_events(ics_text, start, end, deadline, zone)


def _expand_events(ics_text: str, start: datetime, end: datetime, deadline: float, zone: str) -> List[Tuple[datetime, datetime]]:
    events, zones = _parse_events(ics_text, zone)

    # A moved or cancelled occurrence is its own VEVENT that names the original
    # time in RECURRENCE-ID.  It replaces that date in the repeating event.
    replaced: Dict[str, list] = {}
    for event in events:
        if "RECURRENCE-ID" in event:
            uid = event.get("UID", [({}, "")])[0][1]
            replaced.setdefault(uid, []).extend(event["RECURRENCE-ID"])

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
            dtstart, all_day = _parse_ical_dt(dtstart_entry[1], dtstart_entry[0], zones)
            if "DTEND" in event:
                dtend, _ = _parse_ical_dt(event["DTEND"][0][1], event["DTEND"][0][0], zones)
            elif "DURATION" in event:
                dtend = dtstart + _parse_duration(event["DURATION"][0][1])
            else:
                # RFC 5545: no end means the whole day for a date, no time at all otherwise
                dtend = dtstart + timedelta(days=1 if all_day else 0)
        except (ValueError, OverflowError):
            continue
        duration = max(timedelta(minutes=1), dtend - dtstart)
        occurrences = [(dtstart, duration)]
        excluded = _skipped(event.get("EXDATE", []), all_day, zones)
        if "RECURRENCE-ID" not in event:
            excluded |= _skipped(replaced.get(event.get("UID", [({}, "")])[0][1], []), all_day, zones)
            if "RRULE" in event:
                try:
                    occurrences = [(o, duration) for o in _repeats(event["RRULE"][0][1], dtstart, duration, start, end, all_day)]
                except (ValueError, OverflowError, TypeError):
                    pass  # unreadable rule: keep the first occurrence
            occurrences += _extra_dates(event.get("RDATE", []), duration, zones)
        for occurrence, length in occurrences:
            s = occurrence.astimezone(timezone.utc)
            e = (occurrence + length).astimezone(timezone.utc)
            if s not in excluded and occurrence.date() not in excluded and e > start and s < end:
                output.append((max(s, start), min(e, end)))
                _check_count(len(output))
    return output


# --- writing events ---------------------------------------------------------

def _clean(text: str) -> str:
    """Escaped property text. Control characters could end the line early."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    return _esc(re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", text))


def _utc_range(ev: Dict[str, Any]) -> Tuple[datetime, datetime]:
    try:
        zone: Any = ZoneInfo(ev.get("timezone") or "UTC")
    except Exception:
        zone = timezone.utc  # as services.clock does
    start, end = (ev[key].replace(tzinfo=zone).astimezone(timezone.utc) for key in ("start", "end"))
    if end <= start:  # the start falls in the hour that the clocks skip
        start = end - (ev["end"] - ev["start"])
    return start, end


def _event_lines(ev: Dict[str, Any], sequence: int) -> List[str]:
    if ev["all_day"]:
        times = [f"DTSTART;VALUE=DATE:{ev['start']:%Y%m%d}", f"DTEND;VALUE=DATE:{ev['end']:%Y%m%d}"]
    else:
        start, end = _utc_range(ev)
        times = [f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}"]
    now = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    return [f"DTSTAMP:{now}", f"LAST-MODIFIED:{now}", f"SEQUENCE:{sequence}", *times,
            f"SUMMARY:{_clean(ev['summary'])}", f"DESCRIPTION:{_clean(ev.get('description', ''))}"]


def _document(lines: List[str]) -> str:
    return "\r\n".join(_fold(line) for line in lines if line) + "\r\n"


def _new_event(uid: str, ev: Dict[str, Any]) -> str:
    # Free, not busy: the planner already counts the task itself.
    return _document(["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", "CALSCALE:GREGORIAN", "BEGIN:VEVENT", f"UID:{uid}",
                      *_event_lines(ev, 0), "TRANSP:TRANSPARENT", "END:VEVENT", "END:VCALENDAR"])


def _own_event(text: str, uid: str) -> Tuple[List[str], int, List[int], int]:
    """(lines, index of BEGIN:VEVENT, indexes Flowboard rewrites, sequence) of an
    event that is still Flowboard's to change."""
    lines = _unfold_ics(text.lstrip("\ufeff"))
    path: List[str] = []
    begins: List[int] = []
    owned: List[int] = []
    sequence, found_uid = 0, ""
    for index, line in enumerate(lines):
        name = re.split("[;:]", line, maxsplit=1)[0].strip().upper()
        value = line.partition(":")[2].strip()
        if name == "BEGIN":
            path.append(value.upper())
            if path == ["VCALENDAR", "VEVENT"]:
                begins.append(index)
        elif name == "END":
            if path:
                path.pop()
        elif path == ["VCALENDAR", "VEVENT"]:
            if name in DETACHING_PROPERTIES:
                raise CalendarEventDetached("repeats or has guests", "This event now repeats or has guests, so Flowboard leaves it alone. Change or delete it in your calendar.")
            if name in OWNED_PROPERTIES:
                owned.append(index)
            if name == "SEQUENCE" and value.isdigit():
                sequence = int(value[:9])
            elif name == "UID":
                found_uid = value
    if len(begins) != 1 or found_uid != uid:
        raise CalDAVError("not the event Flowboard made", "The calendar has a different event where Flowboard's should be, so nothing was changed.")
    return lines, begins[0], owned, sequence


def _changed_event(text: str, uid: str, ev: Dict[str, Any]) -> str:
    lines, begin, owned, sequence = _own_event(text, uid)
    skip = set(owned)
    kept = [line for index, line in enumerate(lines) if index > begin and index not in skip]
    return _document(lines[:begin + 1] + _event_lines(ev, sequence + 1) + kept)


class CalDAVProvider(CalendarProvider):
    id = "caldav"
    name = "CalDAV (mailcow / SOGo)"
    scopes = CALDAV_READ_ONLY  # what a connection gets unless the user allows more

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

    def _request(self, token: Dict[str, Any], method: str, url: str, *, headers: Optional[Dict[str, str]] = None, content: str = "", event: bool = False) -> httpx.Response:
        """`event`: the request reads or changes one of Flowboard's own events."""
        development = bool(token.get("development"))
        current = validate_url(url, development=development)
        allowed = _allowed_origins(token)
        request_headers = self._headers(token)
        request_headers.update(headers or {})
        # No connection reuse: open connections are matched by address, so one could
        # be reused for another name without checking that name's certificate.
        limits = httpx.Limits(max_keepalive_connections=0)
        with httpx.Client(timeout=TIMEOUT, limits=limits, follow_redirects=False, trust_env=False) as client:
            for _ in range(4):
                # Never hand the user's login to a server they did not enter,
                # whether it came from a redirect or a link in a response.
                if _origin(current) not in allowed:
                    raise CalDAVError("cross-origin request", "The calendar server pointed to a different server. If you trust that server, enter its address as the server URL.")
                response = self._send(client, method, current, request_headers, content, development)
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    # only 307 and 308 promise that the same request is repeated
                    if not location or (method in {"PUT", "DELETE"} and response.status_code not in {307, 308}):
                        break
                    current = validate_url(urljoin(current, location), development=development)
                    continue
                if event and response.status_code == 403:
                    raise CalDAVError("write refused", "The calendar server does not let Flowboard change this calendar. Choose another one in Settings → Calendars, or check your permissions.", status=403)
                if response.status_code in {401, 403}:
                    raise CalDAVError("authorization failed", "The calendar server rejected these credentials or permissions.", reauth=True)
                if response.status_code >= 400:
                    if event and response.status_code == 412:
                        msg = "The event was changed in the calendar at the same moment. Try again."
                    elif response.status_code == 404:
                        msg = "The calendar URL was not found. Check the server or SOGo calendar URL."
                    elif response.status_code == 405:
                        msg = "This server does not support the required CalDAV operation at that URL."
                    elif response.status_code >= 500:
                        msg = "The calendar server has a problem right now. Try again later."
                    else:
                        msg = "The calendar server returned an error. Check the URL and account permissions."
                    raise CalDAVError(f"HTTP {response.status_code}", msg, status=response.status_code)
                return response
        raise CalDAVError("redirect failure", "The calendar server returned an unsafe or incomplete redirect.")

    @staticmethod
    def _send(client: httpx.Client, method: str, url: str, headers: Dict[str, str], content: str, development: bool) -> httpx.Response:
        """One request, to an address that passed the check, with a bounded reply.

        Connecting by name would look the name up a second time, and that answer
        could be a private address.  The Host header and the TLS certificate
        check still use the real name.
        """
        target = httpx.URL(url)
        headers = {**headers, "Host": target.netloc.decode("ascii")}
        addresses = _safe_ip(target.host, development=development)
        for index, address in enumerate(addresses):
            try:
                with client.stream(method, target.copy_with(host=address), headers=headers, content=content, extensions={"sni_hostname": target.host}) as response:
                    deadline = time.monotonic() + MAX_RESPONSE_SEC
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        body += chunk
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise CalDAVError("response too large", "The calendar server returned more data than Flowboard allows.")
                        if time.monotonic() > deadline:
                            raise CalDAVError("response too slow", "The calendar server took too long to answer.")
                    kept = {k: v for k, v in response.headers.items() if k in ("content-type", "location", "etag")}
                    return httpx.Response(response.status_code, headers=kept, content=bytes(body))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if index + 1 == len(addresses):
                    raise CalDAVError("network failure", "The calendar server timed out or could not be reached.") from exc
            except httpx.HTTPError as exc:
                raise CalDAVError("network failure", "The calendar server timed out or could not be reached.", no_reply=True) from exc
        raise CalDAVError("no DNS addresses", "The calendar server name did not resolve.")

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
        body = '<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/"><d:prop><d:displayname/><d:resourcetype/><c:calendar-description/><c:supported-calendar-component-set/><c:calendar-timezone/><cs:calendar-color/><d:current-user-privilege-set/></d:prop></d:propfind>'
        rows = self._propfind(token, home, body, depth="1")
        out: List[Dict[str, Any]] = []
        for href, item in rows:
            resource = _child(item, "resourcetype")
            if resource is None or not any(_local_name(child.tag) == "calendar" for child in resource):
                continue
            if _origin(urljoin(home, href)) not in _allowed_origins(token):
                continue
            calendar_id = validate_url(urljoin(home, href), development=bool(token.get("development")))
            if len(calendar_id) > MAX_CALENDAR_URL:
                continue
            display = _child(item, "displayname")
            out.append({"id": calendar_id, "name": ((display.text if display is not None else "") or "Calendar")[:255], "primary": False, "writable": self._takes_events(item)})
        if out:
            next((c for c in out if c["writable"]), out[0])["primary"] = True
        else:
            out = self._sogo_api_calendars(token)
        if not out:
            raise CalDAVError("no calendars", "No readable calendars were found for this account.")
        return out

    @staticmethod
    def _takes_events(item) -> bool:
        """False if the server says events cannot be added here; many say nothing."""
        components = _child(item, "supported-calendar-component-set")
        names = {(child.get("name") or "").upper() for child in components} if components is not None else set()
        if names and "VEVENT" not in names:
            return False  # a task list
        privileges = _child(item, "current-user-privilege-set")
        granted = {_local_name(node.tag) for node in privileges.iter()} if privileges is not None else set()
        return "privilege" not in granted or bool(granted & {"all", "write", "write-content", "bind"})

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
                calendar_id = validate_url(raw_url, development=bool(token.get("development")))
            except CalDAVError:
                continue
            if len(calendar_id) > MAX_CALENDAR_URL or _origin(calendar_id) not in _allowed_origins(token):
                continue
            out.append({"id": calendar_id, "name": str(item.get("name") or "Calendar")[:255], "primary": not out, "writable": True})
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

    def free_busy(self, token: Dict[str, Any], calendar_id: str, start: datetime, end: datetime, *, zone: str = "UTC") -> List[Tuple[datetime, datetime]]:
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
            intervals.extend(_event_intervals(calendar, start, end, deadline, zone))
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

    # Events are addressed by the name Flowboard gave them inside the calendar,
    # so a stored id can never point anywhere else on the server.

    @staticmethod
    def _event(calendar_id: str, event_id: str) -> Tuple[str, str]:
        """(URL, UID) of a Flowboard event."""
        match = EVENT_NAME.fullmatch(event_id)
        if not match or not calendar_id:
            raise CalDAVError("invalid event name", "Flowboard could not find this event's place in the calendar.")
        return calendar_id.rstrip("/") + "/" + event_id, f"task-{match.group(1)}@flowboard.fyi"

    def _read_event(self, token: Dict[str, Any], url: str) -> Tuple[str, str]:
        """(iCalendar text, value for If-Match)

        If-Match needs a strong tag.  Without one a write could undo a change the
        user made a moment ago, so it is refused rather than sent unprotected.
        """
        # uncompressed, because some web servers weaken the ETag of a compressed reply
        headers = {"Accept": "text/calendar", "Accept-Encoding": "identity"}
        try:
            response = self._request(token, "GET", url, headers=headers, event=True)
            etag = response.headers.get("etag", "")
            if not etag.startswith('"'):
                # A proxy may have changed the header; the property comes from the
                # calendar server.  Ask first, then read: the text is then never
                # older than the tag.
                rows = self._propfind(token, url, '<d:propfind xmlns:d="DAV:"><d:prop><d:getetag/></d:prop></d:propfind>')
                node = _child(rows[0][1], "getetag") if rows else None
                etag = (node.text or "").strip() if node is not None else ""
                response = self._request(token, "GET", url, headers=headers, event=True)
        except CalDAVError as exc:
            if exc.status in {404, 410}:
                raise CalendarEventGone("event no longer exists") from exc
            raise
        if not etag.startswith('"'):
            raise CalDAVError("no strong ETag", "This calendar server does not say which version of an event it has, so Flowboard cannot change the event safely. Change or delete it in your calendar.")
        return response.content.decode("utf-8", "replace"), etag

    def _put_event(self, token: Dict[str, Any], url: str, text: str, condition: Dict[str, str]) -> None:
        self._request(token, "PUT", url, headers={"Content-Type": "text/calendar; charset=utf-8", **condition}, content=text, event=True)

    def create_event(self, token: Dict[str, Any], calendar_id: str, ev: Dict[str, Any]) -> Dict[str, str]:
        event_id = f"flowboard-{ev['key']}.ics"
        url, uid = self._event(calendar_id, event_id)
        # It may be there already, if an earlier attempt worked but its reply was
        # lost. Look first: SOGo ignores If-None-Match and would replace the event,
        # with whatever the user has added to it since.
        try:
            self.update_event(token, calendar_id, event_id, ev)
        except CalendarEventGone:
            try:
                self._put_event(token, url, _new_event(uid, ev), {"If-None-Match": "*"})
            except CalDAVError as exc:
                if exc.status == 412:
                    self.update_event(token, calendar_id, event_id, ev)
                elif not ((exc.no_reply or exc.status >= 500) and self._arrived(token, url, uid)):
                    raise
        return {"id": event_id, "url": ""}

    def _arrived(self, token: Dict[str, Any], url: str, uid: str) -> bool:
        """Whether a new event was saved although the reply never came.

        Reporting a failure would leave an event that no task is linked to.
        """
        try:
            _own_event(self._read_event(token, url)[0], uid)
        except CalendarProviderError:
            return False
        return True

    def update_event(self, token: Dict[str, Any], calendar_id: str, event_id: str, ev: Dict[str, Any]) -> None:
        url, uid = self._event(calendar_id, event_id)

        def change(text: str, match: str) -> None:
            self._put_event(token, url, _changed_event(text, uid, ev), {"If-Match": match})

        self._with_current(token, url, change)

    def delete_event(self, token: Dict[str, Any], calendar_id: str, event_id: str) -> None:
        url, uid = self._event(calendar_id, event_id)

        def remove(text: str, match: str) -> None:
            _own_event(text, uid)
            self._request(token, "DELETE", url, headers={"If-Match": match}, event=True)

        try:
            self._with_current(token, url, remove)
        except CalendarEventGone:
            pass

    def _with_current(self, token: Dict[str, Any], url: str, action: Callable[[str, str], None]) -> None:
        """Run `action` on the event as it is now; once more if it changed meanwhile."""
        for last_try in (False, True):
            text, match = self._read_event(token, url)
            try:
                return action(text, match)
            except CalDAVError as exc:
                if exc.status in {404, 410}:
                    raise CalendarEventGone("event no longer exists") from exc
                if exc.status != 412 or last_try:
                    raise


# Complete the provider registry when this module was imported first.
from . import providers as _provider_registry  # noqa: E402
_provider_registry.CALENDAR_PROVIDERS["caldav"] = CalDAVProvider


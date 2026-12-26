# SPDX-License-Identifier: AGPL-3.0-or-later
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.calendars import caldav
from app.calendars.caldav import CalDAVError, _event_intervals, validate_url
from app.calendars import providers as provider_module
from app.models import CalendarConnection


def test_caldav_rejects_private_addresses_and_plain_http():
    with pytest.raises(Exception, match="TLS"):
        validate_url("http://calendar.example.test", development=False)
    with pytest.raises(Exception, match="non-public"):
        validate_url("https://127.0.0.1/SOGo/dav/", development=False)


def test_caldav_busy_parser_handles_recurrence_transparency_and_cancelled():
    body = """BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
DTSTART:20261102T140000Z
DTEND:20261102T150000Z
RRULE:FREQ=DAILY;COUNT=3
END:VEVENT
BEGIN:VEVENT
DTSTART:20261102T160000Z
DTEND:20261102T170000Z
TRANSP:TRANSPARENT
END:VEVENT
BEGIN:VEVENT
DTSTART:20261102T180000Z
DTEND:20261102T190000Z
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""
    intervals = _event_intervals(body, datetime(2026, 11, 2, tzinfo=timezone.utc), datetime(2026, 11, 5, tzinfo=timezone.utc))
    assert len(intervals) == 3
    assert intervals[0][0].hour == 14 and intervals[-1][0].hour == 14


def test_caldav_connection_uses_encrypted_user_owned_secret(client, db, alice, monkeypatch):
    from app.calendars import links as cal_links

    def fake_connect(self, server_url, username, password, calendar_url="", *, development=False):
        assert server_url.startswith("https://")
        return ({"endpoint": server_url, "username": username, "password": password}, {"email": username, "id": server_url}, [{"id": server_url + "/Calendar/", "name": "Personal", "primary": True}])

    monkeypatch.setattr(provider_module.CalDAVProvider, "connect", fake_connect)
    client.login("alice@example.com")
    response = client.post("/calendar/connect/caldav", data={
        "csrf_token": client.csrf,
        "action": "connect",
        "server_url": "https://mail.example.test/SOGo/dav/",
        "username": "alice@example.com",
        "password": "secret-not-for-the-db",
        "calendar_url": "",
    }, follow_redirects=False)
    assert response.status_code == 303
    conn = db.query(CalendarConnection).filter_by(user_id=alice.id, provider="caldav").one()
    assert b"secret-not-for-the-db" not in conn.token_blob
    assert cal_links._token(conn)["password"] == "secret-not-for-the-db"
    assert provider_module.get_provider("caldav").supports_writes is False


# --- behaviour against a real local CalDAV server ---------------------------

WEEK = (datetime(2026, 11, 2, tzinfo=timezone.utc), datetime(2026, 11, 9, tzinfo=timezone.utc))
REPEATING = "BEGIN:VEVENT\nUID:1\nDTSTART:20261102T140000Z\nDTEND:20261102T150000Z\nRRULE:FREQ=DAILY;COUNT=3\nEND:VEVENT\n"


def _calendar(*events):
    return "BEGIN:VCALENDAR\n" + "\n".join(events) + "\nEND:VCALENDAR"


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _reply(self, status, body=b"", **headers):
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle(self):
        request = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.requests.append((self.command, self.path, self.headers.get("Authorization"), request, self.headers.get("Host")))
        other = self.server.other
        if self.path.startswith("/redirect/"):
            return self._reply(302, Location=other + "/dav/")
        if self.path == "/moved/":
            return self._reply(302, Location="/dav/")
        home = other + "/home/" if self.path.startswith("/elsewhere/") else "/home/"
        if self.command == "REPORT":
            inner = f"<d:response><d:href>/home/a/1.ics</d:href><c:calendar-data>{self.server.ics}</c:calendar-data></d:response>"
        elif self.path == "/home/":
            calendar = "<d:response><d:href>%s</d:href><d:displayname>%s</d:displayname><d:resourcetype><c:calendar/></d:resourcetype></d:response>"
            inner = calendar % (other + "/home/b/", "Foreign") + calendar % ("/home/a/", "Personal")
        else:
            inner = f"<d:response><d:href>{self.path}</d:href><c:calendar-home-set><d:href>{home}</d:href></c:calendar-home-set></d:response>"
        self._reply(207, f'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{inner}</d:multistatus>'.encode())

    do_PROPFIND = do_REPORT = do_GET = _handle


@pytest.fixture
def dav():
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    urls = [f"http://127.0.0.1:{s.server_port}" for s in servers]
    for server, other in zip(servers, reversed(urls)):
        server.requests, server.other, server.ics = [], other, _calendar(REPEATING)
        threading.Thread(target=server.serve_forever, daemon=True).start()
    yield servers[0], servers[1], urls[0], urls[1]
    for server in servers:
        server.shutdown()
        server.server_close()


def _connect(url, calendar_url=""):
    return provider_module.CalDAVProvider().connect(url, "alice", "secret", calendar_url, development=True)


@pytest.mark.parametrize("path", ["/dav/", "/moved/"])
def test_discovery_and_busy_time_on_one_server(dav, path):
    _, other, url, _ = dav
    token, _, calendars = _connect(url + path)
    assert [c["name"] for c in calendars] == ["Personal"]  # the calendar on the other server is skipped
    assert len(provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], *WEEK)) == 3
    assert other.requests == []


@pytest.mark.parametrize("path", ["/redirect/", "/elsewhere/"])
def test_login_is_never_sent_to_a_server_the_user_did_not_enter(dav, path):
    first, other, url, _ = dav
    with pytest.raises(CalDAVError) as error:
        _connect(url + path)
    assert "different server" in error.value.public_message
    assert first.requests and other.requests == []


def test_calendar_url_on_another_server_is_allowed_when_the_user_enters_it(dav):
    _, other, url, other_url = dav
    token, _, _ = _connect(url + "/dav/", other_url + "/home/")
    assert other.requests and token["calendar_url"] == other_url + "/home/"


def test_encoded_line_endings_are_read(dav):
    first, _, url, _ = dav
    first.ics = _calendar(REPEATING).replace("\n", "&#13;\n")
    token, _, calendars = _connect(url + "/dav/")
    assert len(provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], *WEEK)) == 3


def test_long_planning_range_is_split_not_refused(dav):
    first, _, url, _ = dav
    first.ics = _calendar(REPEATING.replace("FREQ=DAILY;COUNT=3", "FREQ=WEEKLY"))
    token, _, calendars = _connect(url + "/dav/")
    first.requests.clear()
    busy = provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], WEEK[0], WEEK[0] + timedelta(days=90))
    assert len(busy) == len(set(busy)) == 13
    assert len(first.requests) == 3
    with pytest.raises(CalDAVError):
        provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], WEEK[0], WEEK[0] + timedelta(days=400))


@pytest.mark.parametrize("extra, expected", [("", [14, 18, 14]), ("STATUS:CANCELLED\n", [14, 14])])
def test_moved_or_cancelled_occurrence_replaces_the_original(extra, expected):
    override = f"BEGIN:VEVENT\nUID:1\nRECURRENCE-ID:20261103T140000Z\nDTSTART:20261103T180000Z\nDTEND:20261103T190000Z\n{extra}END:VEVENT"
    busy = sorted(_event_intervals(_calendar(REPEATING, override), *WEEK))
    assert [s.hour for s, _ in busy] == expected
    # an override for a different event changes nothing
    assert len(_event_intervals(_calendar(REPEATING, override.replace("UID:1", "UID:2")), *WEEK)) == (4 if not extra else 3)


@pytest.mark.parametrize("rule", ["FREQ=SECONDLY", "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30"])
def test_endless_repeat_rule_is_stopped(monkeypatch, rule):
    monkeypatch.setattr(caldav, "PARSE_BUDGET_SEC", 0.3)
    event = f"BEGIN:VEVENT\nDTSTART:19700101T000000Z\nDTEND:19700101T000100Z\nRRULE:{rule}\nEND:VEVENT"
    began, trace = time.monotonic(), sys.gettrace()
    with pytest.raises(CalDAVError, match="timed out"):
        _event_intervals(_calendar(event), *WEEK)
    assert time.monotonic() - began < 3 and sys.gettrace() is trace


def test_event_length_edge_cases():
    no_end = "BEGIN:VEVENT\nDTSTART:20261102T140000Z\nBEGIN:VALARM\nTRIGGER:-PT15M\nDURATION:PT5H\nEND:VALARM\nEND:VEVENT"
    (start, end), = _event_intervals(_calendar(no_end), *WEEK)
    assert end - start == timedelta(minutes=1)
    all_day = "BEGIN:VEVENT\nDTSTART;VALUE=DATE;TZID=Not/AZone:20261103\nEND:VEVENT"
    (start, end), = _event_intervals(_calendar(all_day), *WEEK)
    assert end - start == timedelta(days=1)
    week = "BEGIN:VEVENT\nDTSTART:20261102T000000Z\nDURATION:P1W\nEND:VEVENT"
    assert _event_intervals(_calendar(week), *WEEK) == [WEEK]


ZONE = """BEGIN:VTIMEZONE
TZID:Custom Eastern
BEGIN:STANDARD
DTSTART:19701101T020000
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:19700308T020000
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
END:DAYLIGHT
END:VTIMEZONE"""


def _zoned(zone):
    return f"BEGIN:VEVENT\nDTSTART;TZID={zone}:20261030T090000\nDURATION:PT1H\nRRULE:FREQ=DAILY;COUNT=5\nEND:VEVENT"


@pytest.mark.parametrize("zone", ["Custom Eastern", "America/New_York", "/example.org/2005_1/America/New_York"])
def test_time_zones_including_the_calendars_own(zone):
    busy = _event_intervals(_calendar(ZONE, _zoned(zone)), datetime(2026, 10, 30, tzinfo=timezone.utc), WEEK[1])
    assert [s.hour for s, _ in busy] == [13, 13, 14, 14, 14]  # the clocks change on 1 November


def test_unknown_time_zone_is_refused_not_guessed():
    with pytest.raises(CalDAVError, match="time zone"):
        _event_intervals(_calendar(_zoned("Nowhere")), *WEEK)


def test_endless_rule_in_a_time_zone_is_stopped(monkeypatch):
    monkeypatch.setattr(caldav, "PARSE_BUDGET_SEC", 0.3)
    zone = ZONE.replace("FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "FREQ=SECONDLY")
    began = time.monotonic()
    with pytest.raises(CalDAVError, match="timed out"):
        _event_intervals(_calendar(zone, _zoned("Custom Eastern")), *WEEK)
    assert time.monotonic() - began < 3


def test_extra_dates_are_busy_unless_excluded():
    event = ("BEGIN:VEVENT\nUID:1\nDTSTART:20261102T140000Z\nDTEND:20261102T150000Z\n"
             "RDATE:20261104T140000Z,20261105T140000Z,20261106T140000Z\n"
             "RDATE;VALUE=PERIOD:20261107T100000Z/PT3H,20261108T100000Z/20261108T120000Z\n"
             "EXDATE:20261105T140000Z\nEND:VEVENT")
    moved = "BEGIN:VEVENT\nUID:1\nRECURRENCE-ID:20261106T140000Z\nDTSTART:20261106T200000Z\nDTEND:20261106T210000Z\nEND:VEVENT"
    busy = sorted(_event_intervals(_calendar(event, moved), *WEEK))
    assert [(s.day, s.hour, (e - s).seconds // 3600) for s, e in busy] == [(2, 14, 1), (4, 14, 1), (6, 20, 1), (7, 10, 3), (8, 10, 2)]


def test_frequent_events_are_complete_or_refused():
    event = "BEGIN:VEVENT\nDTSTART:20261102T000000Z\nDURATION:PT30M\nRRULE:FREQ=%s\nEND:VEVENT"
    window = (WEEK[0], WEEK[0] + timedelta(days=31))
    assert len(_event_intervals(_calendar(event % "HOURLY"), *window)) == 744
    with pytest.raises(CalDAVError, match="too many events"):
        _event_intervals(_calendar(event % "MINUTELY"), *window)


def test_large_and_slow_replies_are_cut_off(dav, monkeypatch):
    first, _, url, _ = dav
    token, _, calendars = _connect(url + "/dav/")
    first.ics = "x" * 200_000
    monkeypatch.setattr(caldav, "MAX_RESPONSE_BYTES", 100_000)
    with pytest.raises(CalDAVError, match="too large"):
        provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], *WEEK)
    monkeypatch.setattr(caldav, "MAX_RESPONSE_BYTES", 1_000_000)
    monkeypatch.setattr(caldav, "MAX_RESPONSE_SEC", -1)
    with pytest.raises(CalDAVError, match="too slow"):
        provider_module.CalDAVProvider().free_busy(token, calendars[0]["id"], *WEEK)


def test_connects_to_the_address_that_was_checked(dav, monkeypatch):
    first, _, url, _ = dav
    port = first.server_port
    real, lookups = socket.getaddrinfo, []

    def lookup(host, *args, **kwargs):
        if host in ("127.0.0.1", b"127.0.0.1"):
            return real(host, *args, **kwargs)
        lookups.append(host)
        return real("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(caldav.socket, "getaddrinfo", lookup)
    hosts = []
    original = provider_module.CalDAVProvider._send

    def send(client, method, target, *args):
        before = len(lookups)
        reply = original(client, method, target, *args)
        hosts.append(len(lookups) - before)
        return reply

    monkeypatch.setattr(provider_module.CalDAVProvider, "_send", staticmethod(send))
    _connect(f"http://localhost:{port}/dav/")
    assert hosts and set(hosts) == {1}  # one checked lookup per request, none by the HTTP client
    assert {r[4] for r in first.requests} == {f"localhost:{port}"}

# SPDX-License-Identifier: AGPL-3.0-or-later
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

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
    assert conn.can_write is False  # until the user allows it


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
        if self.command == "PROPFIND" and self.path in self.server.store:
            tag = f'"{self.server.store[self.path][0]}"' if self.server.getetag else ""
            return self._reply(207, f'<d:multistatus xmlns:d="DAV:"><d:response><d:href>{self.path}</d:href><d:getetag>{tag}</d:getetag></d:response></d:multistatus>'.encode())
        home = other + "/home/" if self.path.startswith("/elsewhere/") else "/home/"
        if self.command == "REPORT":
            inner = f"<d:response><d:href>/home/a/1.ics</d:href><c:calendar-data>{self.server.ics}</c:calendar-data></d:response>"
        elif self.path == "/home/":
            calendar = "<d:response><d:href>%s</d:href><d:displayname>%s</d:displayname><d:resourcetype><c:calendar/></d:resourcetype></d:response>"
            inner = calendar % (other + "/home/b/", "Foreign") + calendar % ("/home/a/", "Personal")
        else:
            inner = f"<d:response><d:href>{self.path}</d:href><c:calendar-home-set><d:href>{home}</d:href></c:calendar-home-set></d:response>"
        self._reply(207, f'<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">{inner}</d:multistatus>'.encode())

    def _handle_event(self):
        """Events under /home/a/ with ETags, as RFC 4791 describes."""
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        self.server.requests.append((self.command, self.path, self.headers.get("Authorization"), body, self.headers.get("Host")))
        store = self.server.store
        if self.server.before:
            before, self.server.before = self.server.before, None
            before(store, self.path)
        if self.server.answer.get(self.command):
            return self._reply(*self.server.answer[self.command][:1], **self.server.answer[self.command][1])
        etag = f'"{store[self.path][0]}"' if self.path in store else None
        if self.headers.get("If-None-Match") == "*" and etag and not self.server.like_sogo:
            return self._reply(412)
        wanted = self.headers.get("If-Match")
        if wanted and (etag is None or wanted not in ("*", etag)):
            return self._reply(412)
        if self.command == "PUT":
            self.server.version += 1
            store[self.path] = (self.server.version, body)
            if self.server.lose_reply:
                self.server.lose_reply = False
                return  # the connection closes without an answer
            return self._reply(204 if etag else 201)
        if etag is None:
            return self._reply(404)
        if self.command == "DELETE":
            del store[self.path]
            return self._reply(204)
        self._reply(200, store[self.path][1].encode(), ETag=("W/" if self.server.weak else "") + etag)

    do_PROPFIND = do_REPORT = _handle
    do_PUT = do_DELETE = _handle_event

    def do_GET(self):
        return self._handle_event() if self.path.startswith("/home/a/") else self._handle()


@pytest.fixture
def dav():
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), _Handler) for _ in range(2)]
    urls = [f"http://127.0.0.1:{s.server_port}" for s in servers]
    for server, other in zip(servers, reversed(urls)):
        server.requests, server.other, server.ics = [], other, _calendar(REPEATING)
        server.store, server.version, server.answer, server.before, server.weak, server.getetag = {}, 0, {}, None, False, True
        server.like_sogo, server.lose_reply = False, False  # SOGo ignores If-None-Match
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


MARCH = (datetime(2027, 3, 1, tzinfo=timezone.utc), datetime(2027, 4, 1, tzinfo=timezone.utc))
TIMED = "BEGIN:VEVENT\nUID:1\nDTSTART;TZID=America/New_York:20270308T200000\nDTEND;TZID=America/New_York:20270308T210000\n"
ALL_DAY = "BEGIN:VEVENT\nUID:1\nDTSTART;VALUE=DATE:20270308\nDTEND;VALUE=DATE:20270309\n"


@pytest.mark.parametrize("event, until", [
    (ALL_DAY, "20270312"), (ALL_DAY, "20270312T000000Z"),  # SOGo writes the first
    (TIMED, "20270312"), (TIMED, "20270312T200000"), (TIMED, "20270313T010000Z"),
])
def test_repeating_event_with_a_last_date(event, until):
    busy = _event_intervals(_calendar(event + f"RRULE:FREQ=DAILY;UNTIL={until}\nEND:VEVENT"), *MARCH)
    assert len(busy) == 5  # 8 to 12 March; the last one is included


def test_repeating_event_that_ends_in_the_year_9999():
    event = ALL_DAY + "RRULE:FREQ=WEEKLY;UNTIL=99991231\nEND:VEVENT"
    assert len(_event_intervals(_calendar(event), *MARCH, zone="America/New_York")) == 4


def test_dates_changed_in_sogo_replace_the_originals():
    # as SOGo saves an all-day series after removing the 10th and moving the 12th to the 13th
    series = ALL_DAY + "RRULE:FREQ=DAILY;UNTIL=20270314\nEXDATE;VALUE=DATE:20270310\nEND:VEVENT"
    moved = "BEGIN:VEVENT\nUID:1\nRECURRENCE-ID:20270312T000000Z\nDTSTART;VALUE=DATE:20270320\nDTEND;VALUE=DATE:20270321\nEND:VEVENT"
    for zone in ("UTC", "America/New_York", "Pacific/Auckland"):
        busy = _event_intervals(_calendar(series, moved), *MARCH, zone=zone)
        assert sorted(s.astimezone(ZoneInfo(zone)).day for s, _ in busy) == [8, 9, 11, 13, 14, 20]


def test_exception_given_as_a_date_removes_that_day_of_a_timed_event():
    busy = _event_intervals(_calendar(TIMED + "RRULE:FREQ=DAILY;COUNT=3\nEXDATE;VALUE=DATE:20270309\nEND:VEVENT"), *MARCH)
    assert [s.day for s, _ in busy] == [9, 11]  # 20:00 in New York on the 8th and 10th


@pytest.mark.parametrize("zone, start_hour", [("America/Los_Angeles", 8), ("Pacific/Auckland", 11)])
def test_whole_days_and_times_without_a_zone_are_the_users(zone, start_hour):
    (start, end), = _event_intervals(_calendar(ALL_DAY + "END:VEVENT"), *MARCH, zone=zone)
    assert start.hour == start_hour and end - start == timedelta(days=1)
    assert start.astimezone(ZoneInfo(zone)) == datetime(2027, 3, 8, tzinfo=ZoneInfo(zone))
    floating = "BEGIN:VEVENT\nDTSTART:20270308T090000\nDTEND:20270308T100000\nEND:VEVENT"
    (start, _end), = _event_intervals(_calendar(floating), *MARCH, zone=zone)
    assert start.astimezone(ZoneInfo(zone)).hour == 9


def test_availability_follows_the_chosen_calendar_and_time_zone(db, alice, monkeypatch):
    from app.calendars import busy, links as cal_links

    conn = cal_links.store_connection(db, alice, "caldav", {"endpoint": "https://dav.example/"}, {"email": "alice", "id": "1"}, "caldav read-only")
    conn.target_calendar_id = "https://dav.example/a/"
    asked = []

    def free_busy(self, token, calendar_id, start, end, *, zone="UTC"):
        asked.append((calendar_id[-2:], zone))
        return []

    monkeypatch.setattr(provider_module.CalDAVProvider, "free_busy", free_busy)
    look = lambda: busy.connection_intervals(db, conn, *WEEK)
    look(), look()
    conn.target_calendar_id = "https://dav.example/b/"
    look(), look()
    alice.profile.timezone = "America/New_York"
    look(), look()
    assert asked == [("a/", "UTC"), ("b/", "UTC"), ("b/", "America/New_York")]


# --- writing events ---------------------------------------------------------

PATH = "/home/a/flowboard-0a1b2c3d-1111.ics"
EVENT = {
    "key": "0a1b2c3d-1111", "summary": "[Calls] Ring Zoë; then, lunch", "description": "Line one\nLine two",
    "start": datetime(2027, 7, 1, 9, 0), "end": datetime(2027, 7, 1, 9, 45), "all_day": False, "timezone": "America/New_York",
}


@pytest.fixture
def writer(dav):
    """(server, create, update, delete) for one event in Alice's calendar."""
    server, _other, url, _other_url = dav
    provider = provider_module.CalDAVProvider()
    token, _account, calendars = provider.connect(url + "/dav/", "alice", "secret", development=True)
    calendar, name = calendars[0]["id"], PATH.rsplit("/", 1)[1]
    server.requests.clear()
    return (server, lambda **c: provider.create_event(token, calendar, {**EVENT, **c}),
            lambda **c: provider.update_event(token, calendar, name, {**EVENT, **c}),
            lambda: provider.delete_event(token, calendar, name))


def _lines(server):
    return server.store[PATH][1].replace("\r\n ", "").split("\r\n")


def _amend(server, old, new):
    version, text = server.store[PATH]
    assert old in text
    server.store[PATH] = (version + 100, text.replace(old, new, 1))


def test_create_writes_one_free_event_in_utc(writer):
    server, create, _update, _delete = writer
    assert create() == {"id": "flowboard-0a1b2c3d-1111.ics", "url": ""}
    lines = _lines(server)
    assert "DTSTART:20270701T130000Z" in lines and "DTEND:20270701T134500Z" in lines
    assert "UID:task-0a1b2c3d-1111@flowboard.fyi" in lines and "TRANSP:TRANSPARENT" in lines
    assert "SUMMARY:[Calls] Ring Zoë\\; then\\, lunch" in lines and "DESCRIPTION:Line one\\nLine two" in lines
    assert not any(line.startswith("METHOD") for line in lines)
    assert all(len(line.encode()) <= 75 for line in server.store[PATH][1].split("\r\n"))
    assert _event_intervals(server.store[PATH][1], datetime(2027, 7, 1, tzinfo=timezone.utc), datetime(2027, 7, 2, tzinfo=timezone.utc)) == []


def test_all_day_and_clock_change_times(writer):
    server, create, update, _delete = writer
    create(all_day=True, start=datetime(2027, 7, 1).date(), end=datetime(2027, 7, 2).date())
    assert "DTSTART;VALUE=DATE:20270701" in _lines(server) and "DTEND;VALUE=DATE:20270702" in _lines(server)
    # 02:45 does not exist on this night; the event must still end after it starts
    update(start=datetime(2027, 3, 14, 2, 45), end=datetime(2027, 3, 14, 3, 15))
    assert "DTSTART:20270314T064500Z" in _lines(server) and "DTEND:20270314T071500Z" in _lines(server)


def test_task_text_cannot_add_calendar_lines(writer):
    server, create, _update, _delete = writer
    create(summary="Hi\rATTENDEE:mailto:x@example.com", description="a\r\nEND:VEVENT\x00\x0b\x1b")
    lines = _lines(server)
    assert "SUMMARY:Hi\\nATTENDEE:mailto:x@example.com" in lines and "DESCRIPTION:a\\nEND:VEVENT" in lines
    assert lines.count("END:VEVENT") == 1 and not any(line.startswith("ATTENDEE") for line in lines)


def test_creating_again_after_a_lost_reply_does_not_duplicate(writer):
    server, create, _update, _delete = writer
    create()
    create(summary="Second try")
    assert list(server.store) == [PATH] and "SUMMARY:Second try" in _lines(server)


@pytest.mark.parametrize("like_sogo", [False, True])
def test_creating_again_keeps_what_the_user_added(writer, like_sogo):
    server, create, _update, _delete = writer
    server.like_sogo = like_sogo
    create()
    _amend(server, "END:VEVENT", "LOCATION:Room 4\r\nEND:VEVENT")
    create(summary="Second try")
    assert "LOCATION:Room 4" in _lines(server) and "SUMMARY:Second try" in _lines(server)
    _amend(server, "END:VEVENT", "RRULE:FREQ=DAILY\r\nEND:VEVENT")
    before = dict(server.store)
    with pytest.raises(provider_module.CalendarEventDetached):
        create()
    assert server.store == before


def test_lost_reply_is_not_reported_as_a_failure(writer):
    server, create, _update, _delete = writer
    server.lose_reply = True
    assert create()["id"] and [r[0] for r in server.requests] == ["GET", "PUT", "GET"]


@pytest.mark.parametrize("status", [502, 503, 504])
def test_event_that_never_arrived_is_a_failure(writer, status):
    server, create, _update, _delete = writer
    server.answer["PUT"] = (status, {})
    with pytest.raises(CalDAVError) as error:
        create()
    assert server.store == {} and "Try again later" in error.value.public_message


@pytest.mark.parametrize("weak", [False, True])
def test_update_keeps_what_the_user_added(writer, weak):
    server, create, update, _delete = writer
    server.weak = weak  # the header only; the getetag property stays strong
    create()
    alarm = "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Reminder\r\nTRIGGER:-PT15M\r\nEND:VALARM\r\n"
    _amend(server, "END:VEVENT", "LOCATION:Room 4\r\n" + alarm + "END:VEVENT")
    update(summary="New title")
    lines = _lines(server)
    assert "SUMMARY:New title" in lines and "SEQUENCE:1" in lines and "LOCATION:Room 4" in lines
    assert "DESCRIPTION:Reminder" in lines and "TRIGGER:-PT15M" in lines
    assert sum(line.startswith("DTSTART") for line in lines) == 1


def test_a_change_at_the_same_moment_is_not_overwritten(writer):
    server, create, update, _delete = writer
    create()
    def meanwhile(store, path):
        server.before = lambda s, p: _amend(server, "END:VEVENT", "LOCATION:Room 4\r\nEND:VEVENT")

    server.before = meanwhile  # fires on the GET, then changes the event just before the PUT
    update(summary="New title")
    assert "LOCATION:Room 4" in _lines(server) and "SUMMARY:New title" in _lines(server)
    assert [r[0] for r in server.requests] == ["GET", "PUT", "GET", "PUT", "GET", "PUT"]
    server.answer["PUT"] = (412, {})
    with pytest.raises(CalDAVError) as error:
        update()
    assert "same moment" in error.value.public_message


def test_nothing_is_changed_without_a_strong_etag(writer):
    server, create, update, delete = writer
    create()
    server.weak, server.getetag = True, False
    before = dict(server.store)
    for change in (update, delete):
        with pytest.raises(CalDAVError, match="no strong ETag"):
            change()
    assert server.store == before


@pytest.mark.parametrize("extra", ["RRULE:FREQ=WEEKLY", "ATTENDEE;CN=\"A: B\":mailto:a@example.com"])
def test_repeating_events_and_events_with_guests_are_left_alone(writer, extra):
    server, create, update, delete = writer
    create()
    _amend(server, "END:VEVENT", extra + "\r\nEND:VEVENT")
    before = dict(server.store)
    for change in (update, delete):
        with pytest.raises(provider_module.CalendarEventDetached):
            change()
    assert server.store == before


def test_another_event_under_our_name_is_not_touched(writer):
    server, _create, update, delete = writer
    server.store[PATH] = (1, _calendar("BEGIN:VEVENT\nUID:someone-else\nDTSTART:20270701T130000Z\nEND:VEVENT"))
    for change in (update, delete, _create):
        with pytest.raises(CalDAVError, match="not the event"):
            change()


def test_event_deleted_in_the_calendar(writer):
    _server, _create, update, delete = writer
    with pytest.raises(provider_module.CalendarEventGone):
        update()
    delete()  # already gone is what was wanted


def test_delete(writer):
    server, create, _update, delete = writer
    create()
    delete()
    assert server.store == {}


def test_read_only_calendar_is_not_reported_as_a_bad_login(writer):
    server, create, _update, _delete = writer
    server.answer["PUT"] = (403, {})
    with pytest.raises(CalDAVError) as error:
        create()
    assert not error.value.reauth and "does not let Flowboard change" in error.value.public_message


@pytest.mark.parametrize("status, written", [(302, False), (307, True)])
def test_writes_follow_only_redirects_that_repeat_the_request(writer, status, written):
    server, create, _update, _delete = writer

    def redirect_once(store, path):
        server.answer["PUT"] = (status, {"Location": path})
        server.before = lambda s, p: server.answer.clear()

    def after_the_get(store, path):
        server.before = redirect_once

    server.before = after_the_get
    if written:
        create()
    else:
        with pytest.raises(CalDAVError, match="redirect"):
            create()
    assert (PATH in server.store) is written


def test_writes_never_follow_a_redirect_to_another_server(writer, dav):
    server, create, _update, _delete = writer
    server.answer["PUT"] = (307, {"Location": dav[3] + PATH})
    with pytest.raises(CalDAVError, match="cross-origin"):
        create()
    assert dav[1].requests == []


@pytest.mark.parametrize("name", ["../b/x.ics", "https://evil.example/flowboard-0a1b2c3d.ics", "flowboard-../../x.ics", ""])
def test_a_stored_name_cannot_leave_the_calendar(name):
    with pytest.raises(CalDAVError, match="invalid event name"):
        provider_module.CalDAVProvider._event("https://dav.example/home/a/", name)


def test_calendars_that_take_no_events_are_not_the_default(dav, monkeypatch):
    item = """<d:response xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav"><d:href>/home/{0}/</d:href><d:displayname>{0}</d:displayname>
      <d:resourcetype><c:calendar/></d:resourcetype><c:supported-calendar-component-set><c:comp name="{1}"/></c:supported-calendar-component-set>
      <d:current-user-privilege-set><d:privilege><d:{2}/></d:privilege></d:current-user-privilege-set></d:response>"""
    rows = [(f"/home/{n}/", caldav.DefusedET.fromstring(item.format(n, c, p))) for n, c, p in
            [("todo", "VTODO", "write"), ("shared", "VEVENT", "read"), ("mine", "VEVENT", "write"), ("x" * 300, "VEVENT", "write")]]
    provider = provider_module.CalDAVProvider()
    monkeypatch.setattr(provider, "_propfind", lambda *a, **k: rows)
    found = provider.list_calendars({"endpoint": dav[2] + "/dav/", "calendar_home_set": dav[2] + "/home/", "development": True})
    assert [(c["name"], c["writable"], c["primary"]) for c in found] == [("todo", False, False), ("shared", False, False), ("mine", True, True)]


# --- the whole way: settings, + Calendar, edits, removal --------------------

def test_tasks_reach_a_caldav_calendar_only_after_the_user_allows_it(client, db, alice, dav, monkeypatch):
    from app.config import settings
    from app.models import CalendarEventLink
    from app.services import boards as board_service, tasks as task_service

    server, _other, url, _other_url = dav
    monkeypatch.setattr(type(settings), "is_dev", property(lambda self: True))
    alice.profile.timezone = "America/New_York"
    board = board_service.list_boards_for_user(db, alice)[0]
    task = task_service.create_task(db, board, {"title": "Dentist", "due": "2027-07-01 09:00", "estimate_min": 30})
    db.commit()
    client.login("alice@example.com")
    form = {"action": "connect", "server_url": url + "/dav/", "username": "alice", "password": "secret"}
    assert client.post("/calendar/connect/caldav", data=form, follow_redirects=False).status_code == 303
    conn = db.query(CalendarConnection).one()
    htmx = {"HX-Request": "true"}
    push = lambda: client.post(f"/boards/personal/tasks/{task.id}/calendar", data={"connection_id": conn.id}, headers=htmx)

    assert "+ Calendar</button>" not in client.get("/boards/personal/").text
    assert "Allow adding events" in push().text and server.store == {}

    client.post(f"/calendar/connections/{conn.id}/writes", data={"allow": "1"})
    assert "+ Calendar</button>" in client.get("/boards/personal/").text
    assert "Remove from CalDAV" in push().text
    link = db.query(CalendarEventLink).one()
    path = "/home/a/" + link.external_event_id
    assert "DTEND:20270701T130000Z" in server.store[path][1]

    client.post(f"/boards/personal/tasks/{task.id}/edit", data={"title": "Dentist (moved)", "due": "2027-07-02 09:00", "estimate_min": 30}, headers=htmx)
    assert "Dentist (moved)" in server.store[path][1] and "DTEND:20270702T130000Z" in server.store[path][1]

    # guests added in the calendar: updates stop, and the reason shows on the card
    version, text = server.store[path]
    server.store[path] = (version, text.replace("END:VEVENT", "ATTENDEE:mailto:a@example.com\r\nEND:VEVENT"))
    for title in ("One", "Two"):
        server.requests.clear()
        client.post(f"/boards/personal/tasks/{task.id}/edit", data={"title": title, "due": "2027-07-02 09:00"}, headers=htmx)
        assert [r[0] for r in server.requests] == (["GET"] if title == "One" else [])
    assert "has guests" in client.get("/boards/personal/").text
    server.store[path] = (version, text)
    push()
    assert "[General] Two" in server.store[path][1]

    # stopping leaves the event in place and sends nothing more
    client.post(f"/calendar/connections/{conn.id}/writes", data={})
    server.requests.clear()
    client.post(f"/boards/personal/tasks/{task.id}/edit", data={"title": "Three", "due": "2027-07-02 09:00"}, headers=htmx)
    assert server.requests == [] and path in server.store
    client.post(f"/calendar/connections/{conn.id}/writes", data={"allow": "1"})
    assert client.delete(f"/boards/personal/tasks/{task.id}", headers=htmx).status_code == 200
    assert server.store == {}


def test_only_the_owner_can_allow_writes(client, db, alice, bob):
    from app.calendars import links as cal_links

    conn = cal_links.store_connection(db, alice, "caldav", {"endpoint": "https://dav.example/"}, {"email": "alice", "id": "1"}, "caldav read-only")
    db.commit()
    client.login("bob@example.com")
    assert client.post(f"/calendar/connections/{conn.id}/writes", data={"allow": "1"}).status_code == 404
    db.refresh(conn)
    assert conn.can_write is False

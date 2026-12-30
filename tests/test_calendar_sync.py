# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keeping linked calendar events up to date after tasks change."""
import json
from datetime import timedelta

import pytest

from app.calendars import links as cal_links
from app.calendars import providers as prov_mod
from app.models import AIChangeSet, BoardMembership, CalendarEventLink, TaskActivity, utcnow
from app.services import boards as board_service
from app.services import tasks as task_service

HTMX = {"HX-Request": "true"}


class FakeCalendar(prov_mod.CalendarProvider):
    id = "google"
    name = "Fake Calendar"

    def __init__(self):
        self.events, self.calls, self.fail, self.during = {}, [], None, None
        self.created = 0

    def _call(self, what, event_id):
        self.calls.append((what, event_id))
        if self.during:
            during, self.during = self.during, None
            during()
        if self.fail:
            raise self.fail

    def list_calendars(self, token):
        return [{"id": "primary", "name": "Primary", "primary": True}]

    def create_event(self, token, calendar_id, ev):
        self.created += 1
        event_id = f"e{self.created}"
        self._call("create", event_id)
        self.events[event_id] = ev
        return {"id": event_id, "url": f"https://cal/{event_id}"}

    def update_event(self, token, calendar_id, event_id, ev):
        self._call("update", event_id)
        if event_id not in self.events:
            raise prov_mod.CalendarEventGone("event no longer exists")
        self.events[event_id] = ev

    def delete_event(self, token, calendar_id, event_id):
        self._call("delete", event_id)
        self.events.pop(event_id, None)


@pytest.fixture
def cal(monkeypatch):
    fake = FakeCalendar()
    monkeypatch.setattr(cal_links, "get_provider", lambda _id: fake)
    return fake


def _connect(db, user):
    conn = cal_links.store_connection(db, user, "google", {"access_token": "x", "expires_at": 9999999999}, {"email": user.email, "id": user.id}, "s")
    db.commit()
    return conn


@pytest.fixture
def linked(client, db, alice, cal):
    """Alice's board with one task that is in her calendar, and Alice signed in."""
    board = board_service.list_boards_for_user(db, alice)[0]
    task = task_service.create_task(db, board, {"title": "Dentist", "due": "2027-10-05 09:00", "estimate_min": 30})
    link = cal_links.push_task(db, alice, board, task, _connect(db, alice))
    db.commit()
    assert link.sync_status == "synced" and cal.events[link.external_event_id]["summary"] == "[General] Dentist"
    client.login("alice@example.com")
    cal.calls.clear()
    return board, task, link


def _post(client, path, **data):
    r = client.post(f"/boards/personal/{path}", data=data, headers=HTMX)
    assert r.status_code == 200, r.text
    return r


def _edit(client, task, **changes):
    return _post(client, f"tasks/{task.id}/edit", **{"title": task.title, "estimate_min": task.estimate_min, "due": "2027-10-05 09:00", **changes})


def _link(db, link_id):
    db.expire_all()
    return db.get(CalendarEventLink, link_id)


def test_edit_updates_the_event_and_no_change_sends_nothing(client, db, cal, linked):
    _board, task, link = linked
    _edit(client, task, title="Dentist (moved)", due="2027-10-06 09:00")
    event = cal.events[link.external_event_id]
    assert event["summary"] == "[General] Dentist (moved)" and event["start"].day == 6
    assert _link(db, link.id).sync_status == "synced"
    cal.calls.clear()
    _post(client, f"tasks/{task.id}/done")
    client.get("/boards/personal/")
    assert cal.calls == []


@pytest.fixture
def scheduled(client, db, cal, linked):
    """The same task with a planned day and no due date."""
    _board, task, link = linked
    _post(client, f"tasks/{task.id}/schedule", scheduled_date="2027-10-07", scheduled_start="10:00")
    _edit(client, task, due="")
    assert cal.events[link.external_event_id]["start"].isoformat() == "2027-10-07T10:00:00"
    return linked


def test_set_day_moves_the_event(client, db, cal, scheduled):
    _board, task, link = scheduled
    _post(client, f"tasks/{task.id}/schedule", scheduled_date="2027-10-08", scheduled_start="11:30")
    assert cal.events[link.external_event_id]["start"].isoformat() == "2027-10-08T11:30:00"


def test_auto_schedule_moves_the_event(client, db, cal, scheduled):
    _board, task, link = scheduled
    _post(client, "schedule/auto", reschedule_all="1")
    db.expire_all()
    assert task.scheduled_date.isoformat() != "2027-10-07"
    start = cal.events[link.external_event_id]["start"]
    assert getattr(start, "date", lambda: start)() == task.scheduled_date


def test_rollover_on_page_view_moves_the_event(client, db, cal, scheduled):
    _board, task, link = scheduled
    task.scheduled_date = utcnow().date() - timedelta(days=5)
    db.commit()
    client.get("/boards/personal/")
    db.expire_all()
    start = cal.events[link.external_event_id]["start"]
    assert task.rollover_count == 1 and getattr(start, "date", lambda: start)() == task.scheduled_date


def test_assistant_changes_reach_the_calendar(client, db, alice, cal, linked):
    board, task, link = linked
    other = task_service.create_task(db, board, {"title": "Other", "due": "2027-10-09"})
    conn = db.get(cal_links.CalendarConnection, link.connection_id)
    other_link = cal_links.push_task(db, alice, board, other, conn)
    ops = [{"op": "update_task", "task_id": task.id, "fields": {"title": "Renamed"}}, {"op": "delete_task", "task_id": other.id}]
    cs = AIChangeSet(board_id=board.id, user_id=alice.id, operations_json=json.dumps(ops), status="proposed")
    db.add(cs)
    db.commit()
    _post(client, f"ai/changesets/{cs.id}/apply")
    assert cal.events[link.external_event_id]["summary"] == "[General] Renamed"
    assert other_link.external_event_id not in cal.events


def test_clearing_the_board_removes_its_events(client, db, cal, linked):
    _post(client, "tasks/clear")
    assert cal.events == {} and db.query(CalendarEventLink).count() == 0


def test_failed_removal_is_recorded(client, db, cal, linked):
    _board, task, link = linked
    cal.fail = prov_mod.CalendarProviderError("internal detail")
    assert client.delete(f"/boards/personal/tasks/{task.id}", headers=HTMX).status_code == 200
    note = db.query(TaskActivity).filter_by(action="calendar_error").one()
    assert "Dentist" in note.summary and "internal detail" not in note.summary


def test_date_removed_then_added_again(client, db, cal, linked):
    _board, task, link = linked
    old = link.external_event_id
    _edit(client, task, due="")
    assert cal.events == {} and _link(db, link.id).sync_status == "orphaned"
    client.get("/boards/personal/")
    assert [c[0] for c in cal.calls] == ["delete"]
    _edit(client, task, due="2027-11-01")
    fresh = _link(db, link.id)
    assert fresh.sync_status == "synced" and fresh.external_event_id != old and list(cal.events) == [fresh.external_event_id]


def test_event_deleted_in_the_calendar_stays_deleted_until_asked_for(client, db, cal, linked):
    _board, task, link = linked
    cal.events.clear()
    _edit(client, task, title="Changed")
    _edit(client, task, title="Changed again")
    gone = _link(db, link.id)
    assert cal.events == {} and gone.sync_status == "orphaned" and "deleted in the calendar" in gone.last_error
    assert [c[0] for c in cal.calls] == ["update"]
    _post(client, f"tasks/{task.id}/calendar", connection_id=link.connection_id)
    back = _link(db, link.id)
    assert back.sync_status == "synced" and cal.events[back.external_event_id]["summary"] == "[General] Changed again"


def test_errors_show_on_the_link_and_are_retried_by_the_next_change(client, db, cal, linked):
    _board, task, link = linked
    cal.fail = prov_mod.CalendarProviderError("internal detail")
    _edit(client, task, title="Changed")
    failed = _link(db, link.id)
    assert failed.sync_status == "error" and "internal detail" not in failed.last_error
    client.get("/boards/personal/")
    assert len(cal.calls) == 1  # a page view does not hammer a broken calendar
    cal.fail = None
    task_service.create_task(db, _board, {"title": "Unrelated"})
    db.commit()
    _post(client, "schedule/auto")
    assert _link(db, link.id).sync_status == "synced" and cal.events[link.external_event_id]["summary"] == "[General] Changed"


def test_edit_during_an_update_is_not_lost(client, db, cal, linked):
    _board, task, link = linked
    cal.during = lambda: _edit(client, task, title="Second")
    _edit(client, task, title="First")
    assert cal.events[link.external_event_id]["summary"] == "[General] Second"
    assert _link(db, link.id).sync_status == "synced" and len(cal.calls) == 2


def test_update_left_by_a_stopped_process_is_picked_up(client, db, cal, linked):
    _board, task, link = linked
    task.title = "Changed"
    link.sync_status, link.updated_at = "syncing", utcnow() - timedelta(minutes=1)
    db.commit()
    client.get("/boards/personal/")
    assert cal.calls == []
    link.updated_at = utcnow() - timedelta(hours=1)
    db.commit()
    client.get("/boards/personal/")
    assert cal.events[link.external_event_id]["summary"] == "[General] Changed"


# --- shared boards ----------------------------------------------------------

def _switch_user(client, email):
    client.cookies.clear()
    client.headers.pop("X-CSRF-Token")
    client.login(email)


@pytest.fixture
def shared(client, db, bob, linked):
    """Bob can edit Alice's board and is signed in."""
    board, task, link = linked
    board.owner.profile.timezone = "America/New_York"
    bob.profile.timezone = "Asia/Tokyo"
    db.add(BoardMembership(board_id=board.id, user_id=bob.id, role="editor", accepted=True))
    db.commit()
    _switch_user(client, "bob@example.com")
    return linked


def test_a_members_edit_uses_the_calendar_owners_time_zone(client, db, cal, shared):
    board, task, link = shared
    r = client.post(f"/boards/{board.id}/tasks/{task.id}/edit", data={"title": "By Bob", "due": "2027-10-05 09:00"}, headers=HTMX)
    assert r.status_code == 200
    event = cal.events[link.external_event_id]
    assert event["summary"] == "[General] By Bob" and event["timezone"] == "America/New_York"


def test_a_member_can_delete_a_task_in_someone_elses_calendar(client, db, cal, shared):
    board, task, _link_row = shared
    assert client.delete(f"/boards/{board.id}/tasks/{task.id}", headers=HTMX).status_code == 200
    assert cal.events == {}


def test_a_removed_member_gets_no_more_updates(client, db, bob, cal, shared):
    board, task, link = shared
    mine = cal_links.push_task(db, bob, board, task, _connect(db, bob))
    db.commit()
    assert client.post(f"/boards/{board.id}/members/leave", follow_redirects=False).status_code == 303
    _switch_user(client, "alice@example.com")
    _edit(client, task, title="After Bob left")
    assert cal.events[link.external_event_id]["summary"] == "[General] After Bob left"
    assert cal.events[mine.external_event_id]["summary"] == "[General] Dentist"


def test_unlink_keeps_the_link_when_the_event_could_not_be_deleted(client, db, cal, linked):
    _board, task, link = linked
    cal.fail = prov_mod.CalendarProviderError("internal detail")
    r = _post(client, f"tasks/{task.id}/calendar/{link.id}/unlink", delete_remote="1")
    assert "could not complete" in r.text and _link(db, link.id) is not None
    cal.fail = None
    _post(client, f"tasks/{task.id}/calendar/{link.id}/unlink", delete_remote="1")
    assert _link(db, link.id) is None and cal.events == {}


def test_permission_withdrawn_after_queuing_stops_the_update(client, db, alice, cal, linked):
    _board, task, link = linked
    conn = db.get(cal_links.CalendarConnection, link.connection_id)
    conn.provider = "caldav"
    conn.token_blob, conn.key_version = cal_links.get_cipher().encrypt_json({}, cal_links._aad(alice.id, "caldav"))
    cal.token_expired = lambda token: False
    conn.scopes = "caldav read-only"
    task.title, link.sync_status = "Changed", "pending"
    db.commit()
    cal_links.sync_links([link.id])
    refused = _link(db, link.id)
    assert cal.calls == [] and refused.sync_status == "error" and "only read this calendar" in refused.last_error
    db.get(cal_links.CalendarConnection, link.connection_id).scopes = "caldav read-write"
    db.commit()
    _post(client, "schedule/auto")
    assert cal.events[link.external_event_id]["summary"] == "[General] Changed"

# SPDX-License-Identifier: AGPL-3.0-or-later
"""Planning follows the clock of the person a task belongs to, not the server's,
and a due date that can't be read is refused."""
from datetime import date, datetime, timezone

import pytest

from app.ai import assistant
from app.models import BoardRole, Task
from app.services import auth, boards, clock, schedule, tasks

LA, TOKYO = "America/Los_Angeles", "Asia/Tokyo"
HTMX = {"HX-Request": "true"}
SUN, MON, TUE = date(2027, 1, 31), date(2027, 2, 1), date(2027, 2, 2)


@pytest.fixture
def at(monkeypatch):
    return lambda *when: monkeypatch.setattr(clock, "now_utc", lambda: datetime(*when, tzinfo=timezone.utc))


@pytest.fixture
def shared(db, alice, bob):
    """Alice's board in Los Angeles, with Bob in Tokyo as an editor."""
    board = auth.ensure_default_board(db, alice)
    boards.add_member(db, board, bob, BoardRole.EDITOR)
    for user, zone in ((alice, LA), (bob, TOKYO)):
        user.profile.timezone = zone
        schedule.save_schedule(db, user, {f"enabled_{i}": "on" for i in range(7)} | {"auto_rollover": "on"})
    db.commit()
    return board


def _make(db, board, user, **data):
    scheduled = data.pop("scheduled", None)
    task = tasks.create_task(db, board, {"title": "Meds", **data}, actor_id=user.id)
    task.scheduled_date = scheduled
    db.commit()
    return task


def test_an_evening_is_not_rolled_over(db, alice, bob, shared, at):
    at(2027, 2, 1, 2)  # Sunday 18:00 in Los Angeles, Monday 11:00 in Tokyo
    hers = _make(db, shared, alice, scheduled=SUN)
    his = _make(db, shared, alice, scheduled=SUN)
    his.assigned_to_id = bob.id
    db.flush()
    schedule.rollover(db, bob, shared)  # whoever opens the board
    assert (hers.scheduled_date, hers.rollover_count) == (SUN, 0)
    assert (his.scheduled_date, his.rollover_count) == (MON, 1)
    at(2027, 2, 1, 16)  # Monday 08:00 in Los Angeles
    schedule.rollover(db, alice, shared)
    assert (hers.scheduled_date, hers.rollover_count) == (MON, 1)


@pytest.mark.parametrize("zone, when, day, start", [
    (TOKYO, (2027, 1, 31, 23), MON, "12:00"),      # Monday 08:00; the server still has Sunday (medium energy starts at noon)
    (TOKYO, (2027, 2, 1, 4, 50), MON, "14:00"),    # Monday 13:50: not at an hour that has passed
    (TOKYO, (2027, 2, 1, 7, 40), TUE, "12:00"),    # Monday 16:40: too little left of the day
    (LA, (2027, 2, 2, 2), TUE, "12:00"),           # Monday 18:00 there
])
def test_auto_schedule_starts_at_the_users_own_clock(db, alice, shared, at, zone, when, day, start):
    at(*when)
    alice.profile.timezone = zone
    task = _make(db, shared, alice, estimate_min=30)
    schedule.auto_schedule(db, alice, shared)
    assert (task.scheduled_date, task.scheduled_start) == (day, start)


def test_someone_further_east_does_not_cost_the_owner_a_day(db, alice, bob, shared, at):
    at(2027, 2, 1, 2)
    task = _make(db, shared, alice, due="2027-01-31", repeat="FREQ=DAILY")
    tasks.complete_task(db, shared, task, actor_id=bob.id)
    following = tasks.next_occurrence(db, task)
    assert following.due == "2027-02-01"
    following.assigned_to_id = bob.id  # now it is Bob's, and his Monday has begun
    tasks.complete_task(db, shared, following, actor_id=alice.id)
    assert tasks.next_occurrence(db, following).due == "2027-02-02"


def test_pages_and_assistant_show_the_users_own_day(client, db, alice, shared, at):
    at(2027, 2, 1, 2)
    _make(db, shared, alice, scheduled=SUN)
    client.login("alice@example.com")
    page = client.get("/boards/personal/").text
    assert 'class="tag bad" title="Scheduled day' not in page and "Sun 31" in page
    page = client.get("/boards/personal/schedule").text
    assert "?start=2027-01-31&days=7" in page and "Jan 31" in page
    assert "DTSTART:20270131T180000" in client.get("/boards/personal/plan.ics").text
    assert "2027-01-31" in assistant.build_messages(shared, [], "hi", user=alice, db=db)[0].content


@pytest.mark.parametrize("due", ["2027-02-31", "02/15/2027", "tomorrow"])
def test_a_due_date_that_cannot_be_read_is_refused(client, db, alice, shared, due):
    task = _make(db, shared, alice, due="2027-02-28", repeat="FREQ=MONTHLY;BYMONTHDAY=31")
    client.login("alice@example.com")
    for url in ("/boards/personal/tasks", f"/boards/personal/tasks/{task.id}/edit"):
        r = client.post(url, data={"title": "Changed", "due": due}, headers=HTMX)
        assert r.status_code == 400 and due in r.json()["detail"]
    db.expire_all()
    assert (task.title, task.due) == ("Meds", "2027-02-28")
    assert db.query(Task).filter_by(title="Changed").count() == 0
    assert client.post(f"/boards/personal/tasks/{task.id}/edit", data={"title": "No date", "due": " "}, headers=HTMX).status_code == 200

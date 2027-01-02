# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tasks that repeat: the dates of a rule, and what completing, undoing,
skipping, planning and calendars do with them."""
import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, timedelta

import pytest

from app.ai import assistant
from app.models import AIChangeSet, CalendarEventLink, Task
from app.services import auth, clock, digest, planner, reflections, repeats, schedule, tasks

HTMX = {"HX-Request": "true"}
D = date.fromisoformat


@pytest.mark.parametrize("rule, anchor, after, expected", [
    ("FREQ=DAILY", "2027-01-01", "2027-01-01", "2027-01-02"),
    ("FREQ=DAILY;INTERVAL=3", "2027-01-01", "2027-01-05", "2027-01-07"),     # keeps its rhythm after missed days
    ("FREQ=DAILY;INTERVAL=3", "2027-01-10", "2027-01-05", "2027-01-10"),
    ("FREQ=WEEKLY;BYDAY=MO,TH", "2027-01-04", "2027-01-04", "2027-01-07"),
    ("FREQ=WEEKLY;BYDAY=MO,TH", "2027-01-07", "2027-01-07", "2027-01-11"),
    ("FREQ=WEEKLY", "2027-01-06", "2027-01-06", "2027-01-13"),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH", "2027-01-07", "2027-01-07", "2027-01-18"),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO", "2027-01-04", "2027-01-12", "2027-01-18"),
    ("FREQ=WEEKLY;BYDAY=MO", "2027-01-06", "2027-01-01", "2027-01-11"),       # never before the anchor
    ("FREQ=MONTHLY;BYMONTHDAY=31", "2027-01-31", "2027-01-31", "2027-02-28"),
    ("FREQ=MONTHLY;BYMONTHDAY=31", "2027-02-28", "2027-02-28", "2027-03-31"),  # no drift to the 28th
    ("FREQ=MONTHLY;INTERVAL=3;BYMONTHDAY=15", "2026-12-15", "2027-04-01", "2027-06-15"),
    ("FREQ=YEARLY;INTERVAL=1", "2028-02-29", "2028-02-29", "2029-02-28"),
])
def test_next_date(rule, anchor, after, expected):
    assert repeats.parse(rule).next_after(D(anchor), D(after)) == D(expected)


@pytest.mark.parametrize("bad", ["weekly", "FREQ=HOURLY", "FREQ=DAILY;COUNT=3", "FREQ=WEEKLY;UNTIL=20270101", "FREQ=MONTHLY;BYDAY=1MO",
                                 "FREQ=DAILY;INTERVAL=0", "FREQ=DAILY;INTERVAL=x", "FREQ=MONTHLY;BYMONTHDAY=32", "FREQ=DAILY;BYMONTHDAY=3", "FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=SU"])
def test_rules_it_cannot_follow_are_refused(bad):
    with pytest.raises(ValueError):
        repeats.parse(bad)


def test_rules_in_words_and_round_trip():
    for rule, words in [("FREQ=DAILY", "every day"), ("RRULE:FREQ=WEEKLY;BYDAY=FR,MO,TU,WE,TH", "every weekday"), ("FREQ=WEEKLY;INTERVAL=2;BYDAY=TH,MO", "every 2 weeks on Mon, Thu"),
                        ("FREQ=MONTHLY;BYMONTHDAY=-1", "every month on day 31"), (None, "does not repeat")]:
        assert repeats.describe(rule) == words
        assert rule is None or repeats.parse(str(repeats.parse(rule))) == repeats.parse(rule)


@pytest.fixture
def board(db, alice):
    return auth.ensure_default_board(db, alice)


@pytest.fixture
def today(alice):
    return clock.local_today(alice)


def _make(db, board, user, due=None, repeat="FREQ=DAILY", **data):
    t = tasks.create_task(db, board, {"title": "Water plants", "due": due.isoformat() if isinstance(due, date) else due, "repeat": repeat, **data}, actor_id=user.id)
    db.commit()
    return t


def _done(db, board, user, t):
    tasks.complete_task(db, board, t, actor_id=user.id)
    db.commit()
    return tasks.next_occurrence(db, t)


def test_completing_keeps_the_task_and_creates_the_next(db, alice, bob, board, today):
    t = _make(db, board, alice, f"{today} 18:30", description="Balcony too", estimate_min=10, importance=4, contexts=["Home"], tags=["green"])
    t.instructions, t.assigned_to_id, t.assigned_by_id, t.assigned_at = "1. Fill can", alice.id, bob.id, datetime(2026, 1, 1)
    t.scheduled_date, t.scheduled_start, t.rollover_count = today, "09:00", 2
    n = _done(db, board, alice, t)
    assert t.done and t.due == f"{today} 18:30"
    assert (n.done, n.status, n.completed_at, n.rollover_count) == (False, "open", None, 0)
    assert n.due == f"{today + timedelta(days=1)} 18:30" and n.due_at.hour == 18
    assert (n.scheduled_date, n.scheduled_start) == (today + timedelta(days=1), "09:00")
    for name in ("title", "description", "estimate_min", "importance", "contexts", "tags", "instructions", "assigned_to_id", "assigned_by_id", "assigned_at", "repeat", "completions"):
        assert getattr(n, name) == getattr(t, name), name
    tasks.complete_task(db, board, t, actor_id=alice.id)  # pressed twice
    assert db.query(Task).filter(Task.repeat_from_id == t.id).count() == 1


def test_missed_days_do_not_pile_up_and_early_completion_moves_on(db, alice, board, today):
    late = _make(db, board, alice, today - timedelta(days=5))
    assert _done(db, board, alice, late).due == str(today + timedelta(days=1))
    early = _make(db, board, alice, today + timedelta(days=3), repeat="FREQ=DAILY;INTERVAL=7")
    assert _done(db, board, alice, early).due == str(today + timedelta(days=10))


def test_a_task_without_repeat_creates_nothing(db, alice, board):
    t = _make(db, board, alice, repeat=None)
    assert _done(db, board, alice, t) is None and t.due is None


def test_repeating_needs_a_date_and_gets_one(db, alice, board, today):
    t = _make(db, board, alice)
    assert (t.due, t.repeat_anchor) == (str(today), today)
    tasks.update_task(db, board, t, {"due": None}, actor_id=alice.id)
    assert t.due == str(today)


def test_moving_one_occurrence_leaves_the_rest(db, alice, board, today):
    monday = today - timedelta(days=today.weekday()) + timedelta(days=7)
    t = _make(db, board, alice, monday, repeat="FREQ=WEEKLY")
    assert t.repeat.endswith("BYDAY=MO")
    tasks.update_task(db, board, t, {"due": str(monday + timedelta(days=2))}, actor_id=alice.id)
    assert _done(db, board, alice, t).due == str(monday + timedelta(days=7))
    every3 = _make(db, board, alice, today, repeat="FREQ=DAILY;INTERVAL=3")
    tasks.update_task(db, board, every3, {"due": str(today + timedelta(days=1))}, actor_id=alice.id)
    assert _done(db, board, alice, every3).due == str(today + timedelta(days=4))


def test_undo_takes_the_next_one_back(client, db, alice, board, today):
    t = _make(db, board, alice, today)
    other = _make(db, board, alice, today, title="Feed plants", depends_on=[t.id])
    client.login("alice@example.com")
    url = f"/boards/personal/tasks/{t.id}"
    assert f"Next one: <b>{today + timedelta(days=1)}" in client.post(url + "/done", headers=HTMX).text
    first = tasks.next_occurrence(db, t).id
    page = client.post(url + "/undone", headers=HTMX).text
    assert "back on the board" in page and "stays because" not in page
    db.expire_all()
    assert db.get(Task, first) is None and not t.done and t.completions == 0
    client.post(url + "/done", headers=HTMX)
    db.expire_all()
    n = tasks.next_occurrence(db, t)
    client.post(f"/boards/personal/tasks/{n.id}/edit", data={"title": "Water all plants", "due": n.due}, headers=HTMX)
    assert "stays because" in client.post(url + "/undone", headers=HTMX).text
    client.post(url + "/done", headers=HTMX)
    db.expire_all()
    assert tasks.next_occurrence(db, t).title == "Water all plants"
    assert other.depends_on == [t.id]


@pytest.mark.parametrize("first_done", ["a", "b"])
def test_a_repeating_chain_stays_linked(db, alice, board, today, first_done):
    a = _make(db, board, alice, today, title="a")
    b = _make(db, board, alice, today, title="b", depends_on=[a.id])
    for t in ((a, b) if first_done == "a" else (b, a)):
        _done(db, board, alice, t)
    next_a, next_b = tasks.next_occurrence(db, a), tasks.next_occurrence(db, b)
    assert next_b.depends_on == [next_a.id] and b.depends_on == [a.id]
    tasks.undo_completion(db, board, a, actor_id=alice.id)
    assert next_b.depends_on == [a.id]


def test_skip_moves_on_without_completing(client, db, alice, board, today):
    t = _make(db, board, alice, today)
    missed = _make(db, board, alice, today - timedelta(days=4))
    plain = _make(db, board, alice, today, repeat=None)
    client.login("alice@example.com")
    for x in (t, missed, plain):
        assert client.post(f"/boards/personal/tasks/{x.id}/skip", headers=HTMX).status_code == 200
    db.expire_all()
    assert (t.due, t.done, t.completions) == (str(today + timedelta(days=1)), False, 0)
    assert missed.due == str(today)
    assert plain.due == str(today)


def test_answers_reach_the_next_one(db, alice, board, today):
    t = _make(db, board, alice, today)
    n = _done(db, board, alice, t)
    reflections.record(db, alice, board, t, actual_min=42, actual_energy=None, clarity=None, difficulty=None)
    assert n.last_actual_min == 42


def test_status_edit_and_assistant_complete_and_reopen(db, alice, board, today):
    t = _make(db, board, alice, today)
    tasks.update_task(db, board, t, {"status": "done"}, actor_id=alice.id)
    assert tasks.next_occurrence(db, t) is not None
    tasks.update_task(db, board, t, {"status": "open"}, actor_id=alice.id)
    assert tasks.next_occurrence(db, t) is None
    for op, expected in (("complete_task", True), ("reopen_task", False)):
        cs = AIChangeSet(board_id=board.id, user_id=alice.id, operations_json=json.dumps([{"op": op, "task_id": t.id}]), status="proposed")
        db.add(cs)
        db.flush()
        assert not assistant.apply_change_set(db, alice, board, cs)["errors"]
        assert (tasks.next_occurrence(db, t) is not None) is expected


def test_assistant_rules_are_checked(db, alice, board, today):
    t = _make(db, board, alice, today)
    ops = assistant._validate_operations([
        {"op": "create_task", "fields": {"title": "Bins", "repeat": "FREQ=WEEKLY;BYDAY=TU"}},
        {"op": "create_task", "fields": {"title": "Odd", "repeat": "every blue moon"}},
        {"op": "update_task", "task_id": t.id, "fields": {"repeat": None}},
    ], {t.id: t})
    assert [o["fields"].get("repeat", "absent") for o in ops] == ["FREQ=WEEKLY;INTERVAL=1;BYDAY=TU", "absent", None]
    assert '"repeat": "FREQ=DAILY' in assistant.serialise_board([t], now=clock.local_naive(alice))
    tasks.update_task(db, board, t, {"repeat": None}, actor_id=alice.id)
    assert _done(db, board, alice, t) is None


def test_forms(client, db, alice, board, today):
    client.login("alice@example.com")
    r = client.post("/boards/personal/tasks", data={"title": "Gym", "repeat_freq": "WEEKLY", "repeat_every": "2", "repeat_days": ["MO", "TH"], "repeat_day": ""}, headers=HTMX)
    assert "every 2 weeks on Mon, Thu" in r.text
    t = db.query(Task).filter(Task.title == "Gym").one()
    assert t.due_at.weekday() in (0, 3)
    url = f"/boards/personal/tasks/{t.id}/edit"
    form = client.get(url).text
    assert form.count("checked") == 2 and 'value="WEEKLY" selected' in form
    client.post(url, data={"title": "Gym", "due": t.due}, headers=HTMX)  # an older page, without the fields
    db.expire_all()
    assert t.repeat == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,TH"
    assert client.post(url, data={"title": "Gym", "due": t.due, "repeat_freq": "DAILY", "repeat_every": "0"}, headers=HTMX).status_code == 400
    client.post(url, data={"title": "Gym", "due": t.due, "repeat_freq": "WEEKDAYS"}, headers=HTMX)
    db.expire_all()
    assert t.repeat_rule.text == "every weekday"
    assert "every weekday" in client.get("/boards/personal/").text
    client.post(url, data={"title": "Gym", "due": t.due, "repeat_freq": "none"}, headers=HTMX)
    db.expire_all()
    assert t.repeat is None


def _all_days(db, user):
    day = {"enabled": True, "start": "09:00", "end": "17:00", "max_min": 60, "max_high_min": 60}
    user.profile.work_schedule_json = json.dumps({"days": {str(i): day for i in range(7)}, "calendar_busy": False})
    db.flush()


def test_planning_waits_for_the_day(db, alice, board):
    _all_days(db, alice)
    today = clock.local_today(alice)
    friday = today + timedelta(days=5)
    full = _make(db, board, alice, repeat=None, title="Big", estimate_min=60)
    full.scheduled_date = friday
    db.flush()
    t = _make(db, board, alice, friday, repeat="FREQ=WEEKLY", estimate_min=30)
    monthly = _make(db, board, alice, today + timedelta(days=60), repeat="FREQ=MONTHLY")
    schedule.auto_schedule(db, alice, board, today=today)
    assert t.scheduled_date == friday - timedelta(days=1)  # its own day is full
    assert monthly.scheduled_date is None
    monthly.scheduled_date, monthly.scheduled_start = today, "09:00"
    db.flush()
    schedule.auto_schedule(db, alice, board, today=today, reschedule_all=True)
    assert (monthly.scheduled_date, monthly.scheduled_start) == (None, None)  # its slot was given away
    t.scheduled_date, full.scheduled_date = friday - timedelta(days=1), friday
    plan = planner.plan_schedule(tasks.tasks_by_id(db, board))[0]
    assert plan == [full]
    full.done = True
    alice.profile.digest_json = json.dumps({"boards": [board.id]})
    db.flush()
    assert digest.gather(db, alice)["top"] is None
    t.scheduled_date = today
    assert planner.plan_schedule(tasks.tasks_by_id(db, board))[0] == [t]


def test_rollover_moves_a_missed_one_once(db, alice, board):
    _all_days(db, alice)
    today = clock.local_today(alice)
    t = _make(db, board, alice, today - timedelta(days=3))
    t.scheduled_date = today - timedelta(days=3)
    schedule.rollover(db, alice, board, today=today)
    assert t.scheduled_date == today and t.rollover_count == 1
    assert len(tasks.list_tasks(db, board)) == 1


def test_each_occurrence_gets_its_own_calendar_event(client, db, alice, board, today, monkeypatch):
    from app.calendars import links

    calls = []

    class Provider:
        supports_writes = True

        def token_expired(self, token):
            return False

        def create_event(self, token, calendar, payload):
            calls.append(("create", payload["start"]))
            return {"id": f"event-{len(calls)}"}

        def delete_event(self, token, calendar, event):
            calls.append(("delete", event))

    monkeypatch.setattr(links, "get_provider", lambda _id: Provider())
    conn = links.store_connection(db, alice, "google", {"access_token": "x"}, {"email": "a@example.com", "id": "a"}, "")
    conn.target_calendar_id = "cal"
    t = _make(db, board, alice, today)
    links.push_task(db, alice, board, t, conn)
    gone = _make(db, board, alice, today, title="Event deleted by hand")
    db.add(CalendarEventLink(task_id=gone.id, board_id=board.id, user_id=alice.id, connection_id=conn.id, provider="google", external_calendar_id="cal", external_event_id="old", sync_status="orphaned"))
    db.commit()
    client.login("alice@example.com")
    client.post(f"/boards/personal/tasks/{t.id}/done", headers=HTMX)
    client.post(f"/boards/personal/tasks/{gone.id}/done", headers=HTMX)
    assert calls == [("create", today), ("create", today + timedelta(days=1))]
    client.post(f"/boards/personal/tasks/{t.id}/undone", headers=HTMX)
    assert calls[2:] == [("delete", "event-2")]
    client.post(f"/boards/personal/tasks/{t.id}/done", headers=HTMX)
    client.post(f"/boards/personal/tasks/{t.id}/edit", data={"title": t.title, "due": t.due, "status": "open"}, headers=HTMX)  # a form left open
    assert calls[3:] == [("create", today + timedelta(days=1)), ("delete", "event-4")]


@pytest.mark.parametrize("zone", ["Pacific/Kiritimati", "Pacific/Pago_Pago"])  # a day or more apart, so one always differs from the server
def test_plan_uses_the_users_own_day(client, db, alice, board, zone):
    alice.profile.timezone = zone
    today = clock.local_today(alice)
    _make(db, board, alice, today, title="Due today here")
    _make(db, board, alice, today + timedelta(days=1), title="Due tomorrow here")
    client.login("alice@example.com")
    for page in (client.post("/boards/personal/plan", headers=HTMX).text, client.get("/boards/personal/plan.ics").text):
        assert "Due today here" in page and "Due tomorrow here" not in page


def test_add_task_from_the_command_line(db, alice, capsys):
    from app import cli

    args = ["add-task", "--user", "alice", "--title", "Backups", "--json"]
    assert cli.main([*args, "--repeat", "FREQ=MONTHLY;BYMONTHDAY=1"]) == 0
    assert json.loads(capsys.readouterr().out)["created"][0]["due"].endswith("-01")
    assert cli.main([*args, "--repeat", "sometimes"]) == 2


def test_migration_up_and_down(tmp_path):
    env = {**os.environ, "FLOWBOARD_DATA_DIR": str(tmp_path)}

    def columns(revision, direction="upgrade"):
        subprocess.run([sys.executable, "-m", "alembic", direction, revision], check=True, env=env, capture_output=True)
        with sqlite3.connect(tmp_path / "flowboard.sqlite3") as conn:
            return {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}

    new = {"repeat", "repeat_anchor", "repeat_from_id"}
    assert new <= columns("0009")
    assert not new & columns("0008", "downgrade")

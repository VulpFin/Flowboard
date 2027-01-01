# SPDX-License-Identifier: AGPL-3.0-or-later
"""A task is overdue once its due day, or its due time, has passed where the user is."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import Task
from app.services import auth, clock, digest, tasks


@pytest.mark.parametrize("due, now, overdue", [
    ("2027-01-01", "2027-01-01 00:01", False),
    ("2027-01-01", "2027-01-01 23:59", False),
    ("2027-01-01", "2027-01-02 00:00", True),
    ("2027-01-01 18:00", "2027-01-01 17:59", False),
    ("2027-01-01 18:00", "2027-01-01 18:01", True),
    (None, "2027-01-01 18:01", False),
])
def test_overdue(due, now, overdue):
    task = Task(title="x", due=due, due_at=tasks.parse_due(due), done=False)
    assert task.is_overdue(datetime.fromisoformat(now)) is overdue
    task.done = True
    assert not task.is_overdue(datetime.fromisoformat(now))


def test_digest_uses_the_users_own_day(db, alice):
    alice.profile.timezone = "America/Chicago"
    board = auth.ensure_default_board(db, alice)
    tasks.create_task(db, board, {"title": "Today", "due": "2027-01-01"}, actor_id=alice.id)
    tasks.create_task(db, board, {"title": "Yesterday", "due": "2026-12-31"}, actor_id=alice.id)
    db.flush()
    data = digest.gather(db, alice, now=datetime(2027, 1, 2, 3, 0, tzinfo=timezone.utc))  # 21:00 on Jan 1 there
    assert [t.title for t, _b in data["due_today"]] == ["Today"]
    assert [t.title for t, _b in data["overdue"]] == ["Yesterday"]


def test_board_counts_and_marks_overdue(client, db, alice):
    board = auth.ensure_default_board(db, alice)
    today = clock.local_today(alice)
    tasks.create_task(db, board, {"title": "Due today", "due": str(today)}, actor_id=alice.id)
    db.commit()
    client.login("alice@example.com")
    page = client.get("/boards/personal/").text
    assert "· 0 overdue ·" in page and 'class="card overdue' not in page
    tasks.create_task(db, board, {"title": "Late", "due": str(today - timedelta(days=1))}, actor_id=alice.id)
    db.commit()
    page = client.get("/boards/personal/").text
    assert "· 1 overdue ·" in page and page.count('class="card overdue') == 1

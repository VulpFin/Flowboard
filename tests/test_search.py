# SPDX-License-Identifier: AGPL-3.0-or-later
"""Search across boards: what it finds, and above all what it must never show."""
import re
from datetime import datetime

import pytest

from app.models import BoardMembership, BoardRole
from app.services import boards as board_service
from app.services import search as search_service
from app.services import tasks as task_service
from app.services.search import Filters

NOW = datetime(2027, 3, 10, 15, 0)


def add(db, board, title, **data):
    t = task_service.create_task(db, board, {"title": title, **data})
    db.commit()
    return t


def titles(db, user, **filters):
    page = filters.pop("page", 1)
    return [h.task.title for h in search_service.search(db, user, Filters(**filters), page=page, now=NOW).hits]


@pytest.fixture
def work(db, alice):
    return board_service.create_board(db, alice, name="Work")


@pytest.fixture
def home(db, alice):
    return board_service.create_board(db, alice, name="Home")


# --- who sees what ----------------------------------------------------------

def test_other_peoples_boards_are_never_searched(db, alice, bob, work):
    add(db, work, "zebra secret")
    assert titles(db, alice, q="zebra") == ["zebra secret"]
    assert titles(db, bob, q="zebra") == []
    assert titles(db, bob, q="zebra", board=work.id, status="all", archived=True) == []


@pytest.mark.parametrize("role", [BoardRole.VIEWER, BoardRole.EDITOR, BoardRole.ADMIN])
def test_shared_board_is_searched_until_you_leave(client, db, alice, bob, work, role):
    board_service.add_member(db, work, bob, role)
    t = add(db, work, "zebra shared", tags=["stripes"])
    t.assigned_to_id = bob.id
    db.commit()
    client.login("bob@example.com")
    page = client.get("/search?q=zebra").text
    assert "zebra shared" in page and f"/boards/alice~work/?task={t.id}" in page
    assert client.post("/boards/alice~work/members/leave", follow_redirects=False).status_code == 303
    for url in ("/search?q=zebra&status=all&archived=1", f"/search?q=zebra&board={work.id}", "/search?mine=1", "/search?tag=stripes"):
        text = client.get(url).text
        assert "zebra shared" not in text and ">Work" not in text
        assert '<option value="stripes">' not in text  # tags of other boards are not suggested either


def test_being_removed_hides_the_board(db, alice, bob, work):
    board_service.add_member(db, work, bob, BoardRole.EDITOR)
    add(db, work, "zebra")
    assert titles(db, bob, q="zebra") == ["zebra"]
    board_service.remove_member(db, work, bob.id)
    db.commit()
    assert titles(db, bob, q="zebra") == []


def test_unaccepted_membership_and_deleted_board_are_hidden(db, alice, bob, work):
    add(db, work, "zebra")
    db.add(BoardMembership(board_id=work.id, user_id=bob.id, role="editor", accepted=False))
    db.commit()
    assert titles(db, bob, q="zebra") == []
    board_service.delete_board(db, work, deleted_by_id=alice.id)
    db.commit()
    assert titles(db, alice, q="zebra", status="all", archived=True) == []
    assert titles(db, alice, q="zebra", board=work.id) == []


def test_hidden_and_missing_board_look_the_same(client, db, alice, bob, work):
    add(db, work, "zebra")
    client.login("bob@example.com")
    missing = "00000000-0000-4000-8000-000000000000"
    hidden = client.get(f"/search?board={work.id}").text.replace(work.id, "X")
    assert "you no longer have access" in hidden
    assert hidden == client.get(f"/search?board={missing}").text.replace(missing, "X")


def test_search_needs_sign_in(client):
    r = client.get("/search?q=x", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


# --- what it finds ----------------------------------------------------------

def test_words_match_across_fields_and_boards(db, alice, work, home):
    add(db, work, "Order paint", description="for the kitchen")
    add(db, home, "Kitchen shelf")
    t = add(db, home, "Call Sam")
    t.instructions = "Ask about the kitchen sink"
    db.commit()
    assert titles(db, alice, q="KITCHEN") == ["Kitchen shelf", "Call Sam", "Order paint"]  # title matches first
    assert titles(db, alice, q="kitchen paint") == ["Order paint"]  # every word, any field
    assert titles(db, alice, q="kitchen", board=home.id) == ["Kitchen shelf", "Call Sam"]


def test_accents_and_wildcards(db, alice, work):
    add(db, work, "Réserver le CAFÉ", tags=["Été"])
    add(db, work, "100% done_ish")
    assert titles(db, alice, q="cafe") == titles(db, alice, q="café") == titles(db, alice, tag="été") == ["Réserver le CAFÉ"]
    assert titles(db, alice, q="100%") == titles(db, alice, q="done_") == ["100% done_ish"]
    assert titles(db, alice, q="1%0") == []


def test_due_filters(db, alice, work):
    for title, due in [("late", "2027-03-09"), ("earlier today", "2027-03-10 14:00"), ("later today", "2027-03-10 16:00"),
                       ("today", "2027-03-10"), ("edge", "2027-03-17"), ("beyond", "2027-03-18"), ("undated", None)]:
        add(db, work, title, due=due)
    only = {"board": work.id}
    assert titles(db, alice, due="overdue", **only) == ["late", "earlier today"]
    assert titles(db, alice, due="today", **only) == ["today", "earlier today", "later today"]
    assert titles(db, alice, due="week", **only) == ["today", "earlier today", "later today", "edge"]
    assert titles(db, alice, due="none", **only) == ["undated"]
    assert titles(db, alice, **only)[-1] == "undated"


def test_due_uses_the_users_own_day(client, db, alice, work, monkeypatch):
    alice.profile.timezone = "Pacific/Auckland"  # already March 11 there
    add(db, work, "tomorrow in UTC", due="2027-03-11")
    monkeypatch.setattr("app.services.clock.now_utc", lambda: NOW)
    hits = search_service.search(db, alice, Filters(due="today", board=work.id)).hits
    assert [h.task.title for h in hits] == ["tomorrow in UTC"]


def test_status_assignee_and_tag(db, alice, bob, work):
    board_service.add_member(db, work, bob)
    a, b = add(db, work, "mine", contexts=["Errand"]), add(db, work, "theirs", tags=["errand"])
    a.assigned_to_id, b.assigned_to_id = alice.id, bob.id
    done = add(db, work, "finished", contexts=["Errand"])
    task_service.complete_task(db, work, done, actor_id=alice.id)
    db.commit()
    assert titles(db, alice, mine=True) == ["mine"]
    assert titles(db, alice, tag="ERRAND") == ["mine", "theirs"]
    assert titles(db, alice, tag="errand", status="done") == ["finished"]
    assert titles(db, alice, tag="errand", status="all") == ["mine", "theirs", "finished"]


def test_archived_boards_only_when_asked(db, alice, work):
    add(db, work, "zebra")
    board_service.update_board(db, work, is_archived=True)
    db.commit()
    assert titles(db, alice, q="zebra") == []
    assert titles(db, alice, q="zebra", archived=True) == titles(db, alice, q="zebra", board=work.id) == ["zebra"]


def test_pages_cover_everything_once(client, db, alice, work):
    for i in range(search_service.PAGE_SIZE + 3):
        task_service.create_task(db, work, {"title": f"zebra {i:03}"})
    db.commit()
    first, second = titles(db, alice, q="zebra"), titles(db, alice, q="zebra", page=2)
    assert len(first) == search_service.PAGE_SIZE and len(second) == 3 and not set(first) & set(second)
    client.login("alice@example.com")
    link = re.search(r'href="([^"]+)">Next<', client.get("/search?q=zebra").text).group(1).replace("&amp;", "&")
    assert "zebra 052" in client.get(link).text


# --- the page ---------------------------------------------------------------

def test_odd_input_is_harmless(client, db, alice, work):
    add(db, work, "<script>alert(1)</script>")
    client.login("alice@example.com")
    for query in ("page=-4", "page=abc", "page=99999999999", "due=nope&status=nope", "board=x", "q=" + "a" * 5000, "q=%00"):
        assert client.get("/search?" + query).status_code == 200, query
    page = client.get("/search?q=<script>").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;alert(1)" in page


def test_tag_suggestions_refresh_with_the_results(client, db, alice, work, home):
    add(db, work, "a", tags=["worktag"])
    add(db, home, "b", tags=["hometag"])
    client.login("alice@example.com")
    swapped = client.get(f"/search?board={work.id}").text.split('<section id="results"')[1].split("</section>")[0]  # what hx-select keeps
    assert '<option value="worktag">' in swapped and "hometag" not in swapped


def test_result_opens_its_card(client, db, alice, bob, work):
    t = add(db, work, "zebra")
    other = add(db, board_service.create_board(db, bob, name="Bob"), "hidden")
    client.login("alice@example.com")
    assert f'data-expand="{t.id}"' in client.get(f"/boards/work/?task={t.id}").text
    assert "data-expand" not in client.get(f"/boards/work/?task={other.id}").text


def test_reopen_from_results(client, db, alice, bob, work):
    board_service.add_member(db, work, bob, BoardRole.VIEWER)
    t = add(db, work, "zebra")
    task_service.complete_task(db, work, t, actor_id=alice.id)
    db.commit()
    client.login("bob@example.com")
    assert ">Reopen<" not in client.get("/search?q=zebra&status=done").text  # can only view this board
    client.cookies.clear()
    client.headers.pop("X-CSRF-Token")
    client.login("alice@example.com")
    assert ">Reopen<" in client.get("/search?q=zebra&status=done").text
    client.post(f"/boards/work/tasks/{t.id}/undone", data={"csrf_token": client.csrf})
    assert "zebra" in client.get("/search?board=" + work.id).text

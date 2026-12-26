# SPDX-License-Identifier: AGPL-3.0-or-later
"""Undoing a completion, and tasks added by agents through `app.cli add-task`."""
import json

import pytest

from app import cli
from app.models import BoardRole, Task, TaskReflection
from app.services import auth, boards, reflections, tasks

HTMX = {"HX-Request": "true"}


def _task(db, user, **values):
    task = tasks.create_task(db, auth.ensure_default_board(db, user), {"title": "Water plants"}, actor_id=user.id)
    for key, value in values.items():
        setattr(task, key, value)
    db.commit()
    return task


def _post(client, task, action, **data):
    response = client.post(f"/boards/personal/tasks/{task.id}/{action}", data=data, headers=HTMX)
    assert response.status_code == 200
    return response.text


def test_undo_reopens_once_and_says_so(client, db, alice):
    task = _task(db, alice, completions=3)
    client.login("alice@example.com")
    assert "Recently completed" in _post(client, task, "done")
    assert "back on the board" in _post(client, task, "undone")
    _post(client, task, "undone")  # a double click must not take a second completion
    db.expire_all()
    assert (task.done, task.completed_at, task.completions) == (False, None, 3)


def test_undo_drops_only_the_undone_completions_answers(client, db, alice):
    task = _task(db, alice)
    client.login("alice@example.com")
    _post(client, task, "done")
    _post(client, task, "reflect", actual_min="30")
    _post(client, task, "done")
    _post(client, task, "reflect", actual_min="600")
    db.expire_all()
    assert reflections.get_profile(alice)["samples"] == 2
    _post(client, task, "undone")
    db.expire_all()
    assert [r.actual_min for r in db.query(TaskReflection)] == [30]
    assert reflections.get_profile(alice)["samples"] == 1
    assert task.last_actual_min == 30


def _add(capsys, *args):
    code = cli.main(["add-task", "--user", "alice", "--title", "From agent", "--json", *args])
    out = capsys.readouterr()
    return code, (json.loads(out.out)["created"] if code == 0 else out.err)


def _shared(db, owner, member, name, role=BoardRole.EDITOR):
    board = boards.create_board(db, owner, name=name)
    boards.add_member(db, board, member, role)
    return board


def test_add_task_prefers_the_users_own_board(db, alice, bob, capsys):
    theirs = _shared(db, bob, alice, "Launch")
    mine = boards.create_board(db, alice, name="Launch")
    db.commit()
    for ref, board in (("Launch", mine), ("launch", mine), ("bob~launch", theirs)):
        code, created = _add(capsys, "--board", ref)
        assert code == 0 and db.get(Task, created[0]["id"]).board_id == board.id
        assert db.get(Task, created[0]["id"]).ai_generated


def test_add_task_refuses_ambiguous_and_read_only_boards(db, alice, bob, capsys):
    from conftest import make_user

    _shared(db, bob, alice, "Launch")
    _shared(db, make_user(db, email="cyd@example.com", username="cyd"), alice, "Launch")
    _shared(db, bob, alice, "Readonly", BoardRole.VIEWER)
    db.commit()
    before = db.query(Task).count()
    code, err = _add(capsys, "--board", "Launch")
    assert code == 2 and "bob~launch" in err and "cyd~launch" in err
    code, err = _add(capsys, "--board", "Readonly")
    assert code == 2 and "not add tasks" in err
    assert _add(capsys, "--board", "Nope")[0] == 2
    assert db.query(Task).count() == before


def test_add_task_batch_is_all_or_nothing(db, alice, capsys, tmp_path):
    before = db.query(Task).count()
    batch = tmp_path / "batch.json"
    batch.write_text('[{"title": "ok"}, {"title": ""}]', encoding="utf-8")
    assert cli.main(["add-task", "--user", "alice", "--from-json", str(batch)]) == 2
    assert "Nothing was created" in capsys.readouterr().err
    db.expire_all()
    assert db.query(Task).count() == before


@pytest.mark.parametrize("previous", [None, 45])
@pytest.mark.parametrize("answer", [None, "90"])
def test_undo_restores_the_time_the_focus_timer_replaced(client, db, alice, previous, answer):
    task = _task(db, alice, last_actual_min=previous)
    client.login("alice@example.com")
    _post(client, task, "done", actual_min="2")
    db.expire_all()
    assert task.last_actual_min == 2
    if answer:
        _post(client, task, "reflect", actual_min=answer)
    page = _post(client, task, "undone")
    assert 'id="reflect-slot" hx-swap-oob' in page and "reflectcard" not in page  # the open questions are closed
    db.expire_all()
    assert task.last_actual_min == previous


def test_answers_sent_after_undo_are_not_saved(client, db, alice):
    task = _task(db, alice)
    client.login("alice@example.com")
    _post(client, task, "done")
    _post(client, task, "undone")
    assert "calibration profile was updated" not in _post(client, task, "reflect", actual_min="600")
    assert db.query(TaskReflection).count() == 0


def test_undo_of_a_status_edit_ignores_older_completions(client, db, alice):
    task = _task(db, alice, last_actual_min=45)
    board = auth.ensure_default_board(db, alice)
    client.login("alice@example.com")
    _post(client, task, "done", actual_min="2")
    db.expire_all()
    tasks.complete_task(db, board, task, done=False)
    tasks.update_task(db, board, task, {"last_actual_min": 60})
    tasks.update_task(db, board, task, {"status": "done"})
    db.commit()
    assert task.done and task.completions == 1
    _post(client, task, "undone")
    db.expire_all()
    assert (task.done, task.completions, task.last_actual_min) == (False, 1, 60)

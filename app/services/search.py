# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Search tasks across every board a user can see.

The boards come from `boards.list_boards_for_user` and nowhere else, so search
follows the same rule as the board list: an accepted membership on a board that
is not deleted.  Leaving a board takes its tasks out of search at once.

Words are compared in Python rather than with SQL LIKE.  SQLite ignores case
only for ASCII, and contexts and tags are stored as JSON with other letters
escaped, so LIKE would miss "É" for "é" and every accented tag.
"""
from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Board, Task, User
from . import boards as board_service
from . import clock

PAGE_SIZE = 50
MAX_QUERY = 200
STATUSES = {"open": "Open", "done": "Done", "all": "Open and done"}
DUE = {"": "Any due date", "overdue": "Overdue", "today": "Due today", "week": "Due in the next 7 days", "none": "No due date"}


@dataclass
class Filters:
    q: str = ""
    board: str = ""  # board id
    tag: str = ""
    due: str = ""
    status: str = "open"
    mine: bool = False
    archived: bool = False

    def __post_init__(self) -> None:
        self.q = (self.q or "").strip()[:MAX_QUERY]
        self.tag = (self.tag or "").strip()
        if self.due not in DUE:
            self.due = ""
        if self.status not in STATUSES:
            self.status = "open"

    def params(self) -> Dict[str, str]:
        """Only what differs from the defaults, for links."""
        out = {k: getattr(self, k) for k in ("q", "board", "tag", "due") if getattr(self, k)}
        if self.status != "open":
            out["status"] = self.status
        out.update({k: "1" for k in ("mine", "archived") if getattr(self, k)})
        return out


@dataclass
class Hit:
    task: Task
    board: Board
    overdue: bool


@dataclass
class Results:
    hits: List[Hit] = field(default_factory=list)
    total: int = 0
    page: int = 1
    pages: int = 1
    tags: List[str] = field(default_factory=list)  # every tag in use on the boards searched


def fold(text: str) -> str:
    """Ignore case and accents: "Café" and "cafe" are the same word."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _labels(*columns: str) -> List[str]:
    out: List[str] = []
    for raw in columns:
        try:
            out.extend(str(v) for v in json.loads(raw or "[]"))
        except (TypeError, ValueError):
            continue
    return out


def is_overdue(task, now: datetime) -> bool:
    """`now` is the user's local time, which is how due dates are typed in.  A
    task due on a day without a time is overdue once that day has passed."""
    if task.done or task.due_at is None:
        return False
    timed = task.due_at.time() != time.min
    return task.due_at < (now if timed else datetime.combine(now.date(), time.min))


def _matches_due(row, due: str, now: datetime) -> bool:
    if not due:
        return True
    if due == "none":
        return row.due_at is None
    if row.due_at is None:
        return False
    if due == "overdue":
        return is_overdue(row, now)
    days = (row.due_at.date() - now.date()).days
    return days == 0 if due == "today" else 0 <= days <= 7


def search(db: Session, user: User, filters: Filters, *, page: int = 1, now: Optional[datetime] = None) -> Results:
    boards = {b.id: b for b in board_service.list_boards_for_user(db, user, include_archived=True)}
    if filters.board:  # picking an archived board is enough to search it
        boards = {k: b for k, b in boards.items() if k == filters.board}
    elif not filters.archived:
        boards = {k: b for k, b in boards.items() if not b.is_archived}
    if not boards:
        return Results()
    now = (now or clock.local_now(user)).replace(tzinfo=None)

    rows = db.execute(
        select(
            Task.id, Task.title, Task.description, Task.instructions, Task.contexts_json, Task.tags_json,
            Task.due_at, Task.done, Task.completed_at, Task.importance, Task.assigned_to_id, Task.created_at,
        ).where(Task.board_id.in_(list(boards)))
    ).all()

    words = fold(filters.q).split()
    want_tag = fold(filters.tag)
    tags: Dict[str, str] = {}
    found = []
    for row in rows:
        labels = _labels(row.contexts_json, row.tags_json)
        for label in labels:
            tags.setdefault(fold(label), label)
        if filters.status != "all" and row.done != (filters.status == "done"):
            continue
        if filters.mine and row.assigned_to_id != user.id:
            continue
        if want_tag and want_tag not in {fold(label) for label in labels}:
            continue
        if not _matches_due(row, filters.due, now):
            continue
        title = fold(row.title)
        if words:
            text = "\n".join([title, fold(row.description), fold(row.instructions), fold("\n".join(labels))])
            if not all(w in text for w in words):
                continue
        in_title = all(w in title for w in words)
        found.append((row, in_title))

    def order(item):
        row, in_title = item
        if row.done:  # open work first, then the latest finished
            finished = row.completed_at or row.created_at
            return (1, not in_title, -(finished - datetime(1970, 1, 1)).total_seconds(), 0, row.title)
        due = (row.due_at - datetime(1970, 1, 1)).total_seconds() if row.due_at else float("inf")
        return (0, not in_title, due, -row.importance, row.title)

    found.sort(key=order)
    total = len(found)
    pages = max(1, -(-total // PAGE_SIZE))
    page = max(1, min(page, pages))
    ids = [row.id for row, _ in found[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]]
    tasks = {t.id: t for t in db.scalars(select(Task).where(Task.id.in_(ids)))} if ids else {}
    hits = [Hit(task=tasks[i], board=boards[tasks[i].board_id], overdue=is_overdue(tasks[i], now)) for i in ids]
    return Results(hits=hits, total=total, page=page, pages=pages, tags=sorted(tags.values(), key=fold))

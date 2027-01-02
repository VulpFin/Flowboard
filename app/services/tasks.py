# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Task service.  Every function takes an already-authorized `Board`."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Board, CalendarEventLink, Task, TaskActivity, User, utcnow
from . import clock, repeats

VALID_ENERGY = {"low", "medium", "high"}
DUE_FORMATS = ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d", "%Y-%m-%dT%H:%M")


def parse_due(due: Optional[str]) -> Optional[datetime]:
    if not due:
        return None
    due = due.strip()
    for fmt in DUE_FORMATS:
        try:
            return datetime.strptime(due, fmt)
        except ValueError:
            continue
    return None


def normalize_due(due: Optional[str]) -> Optional[str]:
    dt = parse_due(due)
    if dt is None:
        return None
    return dt.strftime("%Y-%m-%d %H:%M") if (dt.hour or dt.minute) else dt.strftime("%Y-%m-%d")


def clamp_int(val: Any, lo: int, hi: int, default: int) -> int:
    try:
        return max(lo, min(hi, int(val)))
    except Exception:
        return default


KEYWORD_CONTEXTS = {
    "excel": "Excel", "spreadsheet": "Excel", "csv": "Excel", "sheet": "Excel",
    "email": "Email", "inbox": "Email", "outlook": "Email", "gmail": "Email",
    "slides": "Slides", "powerpoint": "Slides", "deck": "Slides",
    "word": "Docs", "document": "Docs", "write": "Docs", "docx": "Docs",
    "python": "Coding", "django": "Coding", "flask": "Coding", "sql": "Coding", "git": "Coding", "github": "Coding", "code": "Coding",
    "errand": "Errand", "pickup": "Errand", "post office": "Errand", "drop": "Errand",
    "call": "Calls", "phone": "Calls", "zoom": "Calls", "meeting": "Meetings",
    "design": "Design", "figma": "Design", "mockup": "Design",
    "printer": "Office", "lab": "Lab", "warehouse": "Warehouse",
}


def auto_contexts(text: str) -> List[str]:
    t = (text or "").lower()
    found = {v for k, v in KEYWORD_CONTEXTS.items() if k in t}
    return sorted(found) or ["General"]


def list_tasks(db: Session, board: Board, include_done: bool = False) -> List[Task]:
    q = select(Task).where(Task.board_id == board.id)
    if not include_done:
        q = q.where(Task.done.is_(False))
    return list(db.scalars(q.order_by(Task.manual_order, Task.created_at)))


def tasks_by_id(db: Session, board: Board) -> Dict[str, Task]:
    return {t.id: t for t in list_tasks(db, board, include_done=True)}


def get_task(db: Session, board: Board, task_id: str) -> Optional[Task]:
    """Board-scoped lookup - a task id from another board returns None."""
    t = db.get(Task, task_id)
    if t is None or t.board_id != board.id:
        # allow legacy 8-char ids as well
        t = db.scalar(select(Task).where(Task.board_id == board.id, Task.legacy_id == task_id))
    return t


def _resolve_dep_ids(db: Session, board: Board, deps: Iterable[str]) -> List[str]:
    out = []
    for d in deps:
        d = (d or "").strip()
        if not d:
            continue
        t = get_task(db, board, d)
        if t is not None:
            out.append(t.id)
    return out


def create_task(db: Session, board: Board, data: Dict[str, Any], *, actor_id: Optional[str] = None, actor_kind: str = "user") -> Task:
    title = (data.get("title") or "").strip()
    if not title:
        raise ValueError("Title is required")
    energy = (data.get("energy") or "medium").strip().lower()
    contexts = data.get("contexts") or auto_contexts(f"{title} {data.get('description', '')}")
    due = normalize_due(data.get("due"))
    rule = repeats.parse(data.get("repeat"))
    task = Task(
        board_id=board.id,
        created_by_id=actor_id,
        title=title[:300],
        description=(data.get("description") or "").strip(),
        estimate_min=clamp_int(data.get("estimate_min"), 1, 1440, 30),
        importance=clamp_int(data.get("importance"), 1, 5, 3),
        energy=energy if energy in VALID_ENERGY else "medium",
        due=due,
        due_at=parse_due(due),
        manual_order=clamp_int(data.get("manual_order"), 0, 100000, 0),
        parent_id=data.get("parent_id"),
        ai_generated=actor_kind == "ai",
        status="open",
    )
    task.contexts = [str(c)[:32] for c in contexts][:3]
    task.depends_on = _resolve_dep_ids(db, board, data.get("depends_on") or [])
    task.tags = data.get("tags") or []
    if rule is not None:
        today = _local_today(db, actor_id)
        task.repeat = str(rule.filled(task.due_at.date() if task.due_at else today))
        _settle_repeat(task, today, restart=True)
    db.add(task)
    db.flush()
    log_activity(db, board, task_id=task.id, actor_id=actor_id, actor_kind=actor_kind, action="created", summary=f"Created “{task.title}”")
    return task


UPDATABLE = {"title", "description", "estimate_min", "importance", "energy", "due", "contexts", "depends_on", "tags", "manual_order", "status", "parent_id", "last_actual_min", "scheduled_date", "scheduled_start", "instructions", "assigned_to_id", "repeat"}


def normalize_hhmm(value: Any) -> Optional[str]:
    """"9:5" / "09:05" -> "09:05"; anything else -> None."""
    if not value:
        return None
    try:
        h, m = str(value).strip().split(":")[:2]
        h, m = int(h), int(m)
    except (ValueError, TypeError):
        return None
    if not (0 <= h <= 23 and 0 <= m <= 59):
        return None
    return f"{h:02d}:{m:02d}"


def update_task(db: Session, board: Board, task: Task, patch: Dict[str, Any], *, actor_id: Optional[str] = None, actor_kind: str = "user") -> Task:
    assert task.board_id == board.id
    changes = {}
    # the repeat rule is read last: it takes the days it leaves out from the due date
    for key, value in sorted(patch.items(), key=lambda kv: kv[0] == "repeat"):
        if key not in UPDATABLE:
            continue
        if key == "title":
            value = (value or "").strip()[:300]
            if not value:
                continue
        elif key == "estimate_min":
            value = clamp_int(value, 1, 1440, task.estimate_min)
        elif key == "importance":
            value = clamp_int(value, 1, 5, task.importance)
        elif key == "manual_order":
            value = clamp_int(value, 0, 100000, task.manual_order)
        elif key == "last_actual_min":
            value = clamp_int(value, 1, 1440, 0) or None
        elif key == "energy":
            value = (value or "").strip().lower()
            if value not in VALID_ENERGY:
                continue
        elif key == "due":
            value = normalize_due(value) if value else None
            task.due_at = parse_due(value)
        elif key == "contexts":
            value = [str(c)[:32] for c in (value or [])][:3]
        elif key == "depends_on":
            value = _resolve_dep_ids(db, board, value or [])
        elif key == "status":
            if value not in {"open", "blocked", "done", "archived"}:
                continue
        elif key == "description":
            value = (value or "").strip()
        elif key == "instructions":
            value = (value or "").strip()[:20000]
        elif key == "scheduled_date":
            if isinstance(value, str):
                try:
                    value = date.fromisoformat(value.strip()[:10]) if value.strip() else None
                except ValueError:
                    continue
            elif value is not None and not isinstance(value, date):
                continue
        elif key == "scheduled_start":
            value = normalize_hhmm(value)
        elif key == "assigned_to_id":
            value = (str(value).strip()[:36] or None) if value else None
        elif key == "repeat":
            try:
                rule = repeats.parse(value)
            except ValueError:
                continue
            value = str(rule.filled(task.due_at.date() if task.due_at else _local_today(db, actor_id))) if rule else None
        old = getattr(task, key)
        if old != value:
            changes[key] = {"from": old, "to": value}
            setattr(task, key, value)
    if task.repeat and ("repeat" in changes or "due" in changes):
        before = task.due
        # "every 3 days" counts from the day it was moved to; weekdays and days of
        # the month stay as chosen, so moving one of those moves only that one
        _settle_repeat(task, _local_today(db, actor_id), restart="repeat" in changes or task.repeat_rule.freq == "DAILY")
        if task.due != before:
            changes["due"] = {"from": changes.get("due", {}).get("from"), "to": task.due}
    if changes:
        if "status" in changes:
            task.done = task.status == "done"
            task.completed_at = utcnow() if task.done else None
        if "assigned_to_id" in changes:
            # who handed it over and when - the digest tells people what landed
            # on their plate since the last one
            task.assigned_at = utcnow() if task.assigned_to_id else None
            task.assigned_by_id = actor_id if task.assigned_to_id else None
        db.flush()
        log_activity(db, board, task_id=task.id, actor_id=actor_id, actor_kind=actor_kind, action="updated", summary=f"Updated “{task.title}” ({', '.join(changes)})", data=changes)
        if task.done and "status" in changes:
            _create_next(db, board, task)
        elif changes.get("status", {}).get("from") == "done":
            _withdraw_next(db, board, task)
    return task


# --- repeating tasks ------------------------------------------------------
# Completing a repeating task leaves it done, with its date, time and answers,
# and creates the next occurrence as a task of its own.  History, undo and the
# calendar event of each day therefore work as they do for any other task.

def _local_today(db: Session, user_id: Optional[str]) -> date:
    return clock.local_today(db.get(User, user_id) if user_id else None)


def _owner_today(db: Session, board: Board, task: Task) -> date:
    """Today for whoever the task belongs to.  Someone in another time zone can
    complete or skip it without costing them a day."""
    return _local_today(db, task.assigned_to_id or board.owner_id)


def _set_due_date(task: Task, day: date) -> None:
    """Move the due date, keeping the time of day."""
    at = task.due_at.time() if task.due_at else datetime.min.time()
    task.due_at = datetime.combine(day, at)
    task.due = normalize_due(task.due_at.strftime("%Y-%m-%d %H:%M"))


def _settle_repeat(task: Task, today: date, *, restart: bool) -> None:
    """Give a repeating task the dates it needs: it always has a due date."""
    if task.due_at is None:
        _set_due_date(task, task.repeat_rule.next_after(today, today - timedelta(days=1)))
        restart = True
    if restart or task.repeat_anchor is None:
        task.repeat_anchor = task.due_at.date()


def next_occurrence(db: Session, task: Task) -> Optional[Task]:
    """The task created when this one was completed."""
    return db.scalar(select(Task).where(Task.repeat_from_id == task.id, Task.board_id == task.board_id))


def _current_occurrence(db: Session, board: Board, task_id: str) -> str:
    """Follow completed repeating tasks to the one that is open now."""
    task = get_task(db, board, task_id)
    while task is not None and task.done:
        following = next_occurrence(db, task)
        if following is None:
            break
        task = following
    return task.id if task is not None else task_id


def _replace_dependency(tasks: Iterable[Task], old_id: str, new_id: str) -> None:
    for t in tasks:
        if old_id in t.depends_on:
            t.depends_on = [new_id if d == old_id else d for d in t.depends_on]


def _create_next(db: Session, board: Board, task: Task) -> Optional[Task]:
    """Create the occurrence after a completed one.  Call after a flush: on
    SQLite that holds the write lock, so two requests can't both create it."""
    rule = task.repeat_rule
    if rule is None or next_occurrence(db, task) is not None:
        return None
    today = _owner_today(db, board, task)
    anchor = task.repeat_anchor or (task.due_at.date() if task.due_at else today)
    try:
        day = rule.next_after(anchor, max(anchor, today))  # missed days are skipped, not piled up
    except (ValueError, OverflowError):  # past the last year there is
        return None
    copied = ("board_id", "created_by_id", "title", "description", "estimate_min", "importance", "energy", "due_at", "contexts_json", "tags_json",
              "manual_order", "last_actual_min", "completions", "parent_id", "ai_generated", "instructions",
              "assigned_to_id", "assigned_at", "assigned_by_id", "repeat")
    following = Task(**{name: getattr(task, name) for name in copied}, status="open", repeat_anchor=day, repeat_from_id=task.id)
    following.depends_on = [_current_occurrence(db, board, d) for d in task.depends_on]
    _set_due_date(following, day)
    if task.scheduled_date:
        following.scheduled_date, following.scheduled_start = day, task.scheduled_start
    db.add(following)
    db.flush()
    # a later occurrence that was created while this one was still open
    _replace_dependency(
        [t for t in list_tasks(db, board) if t.repeat_from_id and t.due_at and t.id != following.id and t.due_at.date() > anchor],
        task.id, following.id)
    for link in db.scalars(select(CalendarEventLink).where(CalendarEventLink.task_id == task.id, CalendarEventLink.auto_update.is_(True), CalendarEventLink.sync_status != "orphaned")):
        # no event yet; queue_board_sync() creates it
        db.add(CalendarEventLink(task_id=following.id, board_id=board.id, user_id=link.user_id, connection_id=link.connection_id, provider=link.provider,
                                 external_calendar_id=link.external_calendar_id, external_event_id="", sync_status="pending"))
    db.flush()
    log_activity(db, board, task_id=following.id, actor_kind="system", action="repeated", summary=f"“{task.title}” repeats {rule.text}; next due {following.due}")
    return following


def _withdraw_next(db: Session, board: Board, task: Task) -> None:
    """Remove the next occurrence after its completion was undone, unless
    someone has already worked on it."""
    following = next_occurrence(db, task)
    if following is None or following.done:
        return
    if db.scalar(select(TaskActivity.id).where(TaskActivity.task_id == following.id, TaskActivity.action != "repeated").limit(1)) is not None:
        return
    _replace_dependency(list_tasks(db, board), following.id, task.id)
    db.delete(following)
    db.flush()


def skip_occurrence(db: Session, board: Board, task: Task, *, actor_id: Optional[str] = None) -> bool:
    """Move an open repeating task to its next date without completing it."""
    assert task.board_id == board.id
    rule = task.repeat_rule
    if rule is None or task.done:
        return False
    today = _owner_today(db, board, task)
    anchor = task.repeat_anchor or task.due_at.date()
    try:
        day = rule.next_after(anchor, max(anchor, today - timedelta(days=1)))
    except (ValueError, OverflowError):
        return False
    before = task.due
    _set_due_date(task, day)
    task.repeat_anchor = day
    task.rollover_count = 0
    if task.scheduled_date:
        task.scheduled_date = day
    db.flush()
    log_activity(db, board, task_id=task.id, actor_id=actor_id, action="skipped", summary=f"Skipped “{task.title}” ({before}); next due {task.due}")
    return True


def complete_task(db: Session, board: Board, task: Task, *, actor_id: Optional[str] = None, actor_kind: str = "user", done: bool = True, timed_min: Optional[int] = None) -> Task:
    """`timed_min` is the focus timer's measurement.  The value it replaces is
    kept in the activity log so that undo_completion() can put it back."""
    assert task.board_id == board.id
    data = {"previous_actual_min": task.last_actual_min} if done else None
    if done and timed_min:
        task.last_actual_min = timed_min
    task.done = done
    task.status = "done" if done else "open"
    task.completed_at = utcnow() if done else None
    if done:
        task.completions = (task.completions or 0) + 1
    db.flush()
    log_activity(db, board, task_id=task.id, actor_id=actor_id, actor_kind=actor_kind, action="completed" if done else "reopened", summary=f"{'Completed' if done else 'Reopened'} “{task.title}”", data=data)
    if done:
        _create_next(db, board, task)
    else:
        _withdraw_next(db, board, task)
    return task


def recently_completed(db: Session, board: Board, limit: int = 6) -> List[Task]:
    """Most recently completed tasks, newest first - the board's undo shelf.

    SQLite sorts NULLs last under DESC, so a task with no completed_at (an old
    import, say) falls to the bottom rather than crowding out real completions.
    """
    return list(db.scalars(
        select(Task)
        .where(Task.board_id == board.id, Task.done.is_(True))
        .order_by(Task.completed_at.desc())
        .limit(max(1, min(25, limit)))
    ))


def undo_completion(db: Session, board: Board, task: Task, *, actor_id: Optional[str] = None, actor_kind: str = "user") -> Task:
    """Reverse an accidental completion.

    complete_task() counts every completion, because repeat-completions feed the
    calibration profile.  An undo therefore has to give that count back, or a
    mis-click permanently inflates how often this task appears to get done.  Any
    answers saved about this completion go too; earlier ones are kept.  Undoing a
    task that is already open (a double click, another tab) changes nothing.
    """
    from . import reflections as reflection_service

    assert task.board_id == board.id
    if not task.done:
        return task
    if task.completed_at is not None:
        reflection_service.discard_since(db, task, task.completed_at)
        # Only complete_task() counts a completion and logs it.  A task marked
        # done by editing its status has neither, so an older entry must not match.
        completion = db.scalar(
            select(TaskActivity)
            .where(TaskActivity.task_id == task.id, TaskActivity.action == "completed", TaskActivity.created_at >= task.completed_at)
            .order_by(TaskActivity.created_at.desc())
            .limit(1)
        )
        if completion is not None:
            task.completions = max(0, (task.completions or 0) - 1)
            data = json.loads(completion.data_json or "{}")
            if "previous_actual_min" in data:  # not logged before 2.7.2
                task.last_actual_min = data["previous_actual_min"]
    task.done = False
    task.status = "open"
    task.completed_at = None
    db.flush()
    log_activity(db, board, task_id=task.id, actor_id=actor_id, actor_kind=actor_kind, action="reopened", summary=f"Undid completion of “{task.title}”")
    _withdraw_next(db, board, task)
    return task


def delete_task(db: Session, board: Board, task: Task, *, actor_id: Optional[str] = None, actor_kind: str = "user") -> None:
    assert task.board_id == board.id
    title = task.title
    db.delete(task)
    db.flush()
    log_activity(db, board, task_id=None, actor_id=actor_id, actor_kind=actor_kind, action="deleted", summary=f"Deleted “{title}”")


def reorder(db: Session, board: Board, context: Optional[str], ordered_ids: List[str], *, actor_id: Optional[str] = None) -> None:
    for i, tid in enumerate(ordered_ids):
        t = get_task(db, board, tid)
        if t is None:
            continue
        t.manual_order = i
        if context and t.contexts[:1] != [context]:
            t.contexts = [context] + [c for c in t.contexts if c != context]
    db.flush()


def clear_board(db: Session, board: Board, *, actor_id: Optional[str] = None) -> int:
    n = 0
    for t in list_tasks(db, board, include_done=True):
        db.delete(t)
        n += 1
    db.flush()
    log_activity(db, board, actor_id=actor_id, action="cleared", summary=f"Removed all {n} tasks")
    return n


def as_columns(tasks: List[Task]) -> Dict[str, List[Task]]:
    cols: Dict[str, List[Task]] = {}
    for t in tasks:
        if t.done:
            continue
        cols.setdefault(t.primary_context, []).append(t)
    far = utcnow() + timedelta(days=9999)
    for lst in cols.values():
        lst.sort(key=lambda t: (t.manual_order, t.due_at or far, -t.importance, t.estimate_min))
    return dict(sorted(cols.items(), key=lambda kv: kv[0].lower()))


def log_activity(db: Session, board: Board, *, action: str, summary: str, task_id: Optional[str] = None, actor_id: Optional[str] = None, actor_kind: str = "user", data: Optional[Dict] = None) -> None:
    db.add(TaskActivity(board_id=board.id, task_id=task_id, actor_id=actor_id, actor_kind=actor_kind, action=action, summary=summary[:500], data_json=json.dumps(data or {}, default=str)))


def recent_activity(db: Session, board: Board, limit: int = 50) -> List[TaskActivity]:
    return list(db.scalars(select(TaskActivity).where(TaskActivity.board_id == board.id).order_by(TaskActivity.created_at.desc()).limit(limit)))


def board_stats(tasks: List[Task], now: datetime) -> Dict[str, Any]:
    """`now` is the user's own clock, see Task.is_overdue."""
    open_tasks = [t for t in tasks if not t.done]
    return {
        "total": len(tasks),
        "open": len(open_tasks),
        "done": len(tasks) - len(open_tasks),
        "overdue": sum(1 for t in open_tasks if t.is_overdue(now)),
        "blocked": sum(1 for t in open_tasks if t.status == "blocked"),
        "minutes_open": sum(t.estimate_min for t in open_tasks),
    }

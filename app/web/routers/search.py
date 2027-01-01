# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Task search across all of the signed-in user's boards."""
from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ...db import get_db
from ...models import BoardMembership, BoardRole, User
from ...services import boards as board_service
from ...services import clock
from ...services import search as search_service
from .. import deps

router = APIRouter(tags=["search"])


@router.get("/search")
def search_page(request: Request, q: str = "", board: str = "", tag: str = "", due: str = "", status: str = "open", mine: str = "", archived: str = "", page: str = "1", user: User = Depends(deps.get_current_user), db: Session = Depends(get_db)):
    filters = search_service.Filters(q=q, board=board, tag=tag, due=due, status=status, mine=bool(mine), archived=bool(archived))
    results = search_service.search(db, user, filters, page=int(page) if page.isdecimal() and len(page) < 7 else 1)
    boards = board_service.list_boards_for_user(db, user, include_archived=True)
    board_ids = [b.id for b in boards]
    # "Assigned to me" only means something once a board has other people on it
    shared = bool(db.scalar(
        select(BoardMembership.board_id)
        .where(BoardMembership.board_id.in_(board_ids), BoardMembership.accepted.is_(True))
        .group_by(BoardMembership.board_id).having(func.count() > 1).limit(1)
    )) if board_ids else False
    roles = {m.board_id: m.role_enum for m in db.scalars(select(BoardMembership).where(BoardMembership.user_id == user.id, BoardMembership.accepted.is_(True)))}
    people = {h.task.assigned_to_id for h in results.hits if h.task.assigned_to_id}
    names = {u.id: u.display_name or u.username for u in db.scalars(select(User).where(User.id.in_(people)))} if people else {}

    def page_url(n: int) -> str:
        return "/search?" + urlencode({**filters.params(), "page": n})

    return deps.render(request, "search.html", {
        "f": filters, "results": results, "search_boards": boards, "shared": shared or filters.mine,
        "unknown_board": bool(filters.board) and filters.board not in board_ids,
        "can_edit_ids": {i for i in board_ids if roles.get(i, BoardRole.VIEWER).can_edit},
        "names": names, "due_options": search_service.DUE, "status_options": search_service.STATUSES,
        "page_url": page_url, "today": clock.local_today(user), "filtered": bool(filters.params()),
    }, db=db)

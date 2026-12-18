"""Selection side chats are user branches rather than spawned workers."""

import sqlite3
from contextlib import closing
from pathlib import Path

from ai_r.parsers import zcode


def test_selection_branch_preserves_origin(fake_zcode_db: Path) -> None:
    with closing(sqlite3.connect(fake_zcode_db)) as conn, conn:
        conn.execute(
            "UPDATE session SET task_type='selection_side_chat' WHERE id=?",
            ("sess_test-zc-2-sub",),
        )
    sid = "sess_test-zc-2-sub"
    for branch in (
        zcode.read_session(sid),
        next(s for s in zcode.list_sessions() if s.uuid == sid),
    ):
        assert branch.kind == "agent"
        assert branch.parent_uuid is None
        assert branch.extra["forked_from"] == "sess_test-zc-1"

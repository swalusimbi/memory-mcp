"""Shared resume logic for append-only JSONL transcripts tracked by byte offset."""

from __future__ import annotations

import os

from memory_mcp.models import WatermarkRecord


def plan_jsonl_resume(
    wm: WatermarkRecord | None, st: os.stat_result
) -> tuple[int, bool] | None:
    """Return (start_offset, replace_messages) for a JSONL file, or None when already indexed.

    A missing watermark, a new inode or a file that shrank below the saved offset means
    the file was replaced or rewritten, so it is re-read from the start and the session's
    stored turns are replaced. Otherwise only the bytes after the saved offset are read
    and appended.
    """
    if (
        wm is not None
        and wm.last_error is None
        and wm.inode == st.st_ino
        and wm.file_size == st.st_size
        and wm.mtime_ns == st.st_mtime_ns
        and wm.byte_offset == st.st_size
    ):
        return None

    if (
        wm is None
        or wm.inode != st.st_ino
        or wm.byte_offset is None
        or st.st_size < wm.byte_offset
    ):
        return 0, True
    return wm.byte_offset, False

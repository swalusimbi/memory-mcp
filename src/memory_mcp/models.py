"""Core data models shared across readers, database queries and CLI/MCP interfaces."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any


@dataclass(frozen=True)
class SessionRecord:
    session_key: str
    source: str
    external_id: str
    title: str | None = None
    cwd: str | None = None
    git_branch: str | None = None
    url: str | None = None
    resume_cmd: str | None = None
    source_path: str | None = None
    created_at: int | None = None
    updated_at: int | None = None


@dataclass(frozen=True)
class MessageRecord:
    role: str
    content: str
    created_at: int | None = None
    turn_index: int | None = None


@dataclass(frozen=True)
class FileRecord:
    path: str
    action: str = "reference"
    basename: str = ""
    ext: str = ""

    def __post_init__(self) -> None:
        normalized = self.path.replace("\\", "/")
        pure = PurePosixPath(normalized)
        basename = pure.name or normalized
        ext = pure.suffix.lower() if pure.suffix else ""
        object.__setattr__(self, "basename", basename)
        object.__setattr__(self, "ext", ext)


@dataclass(frozen=True)
class WatermarkRecord:
    source_key: str
    cursor_type: str
    inode: int | None = None
    file_size: int | None = None
    mtime_ns: int | None = None
    byte_offset: int | None = None
    cursor_value: str | None = None
    last_error: str | None = None
    updated_at: int = 0


@dataclass(frozen=True)
class SearchHit:
    session_key: str
    source: str
    external_id: str
    title: str | None
    cwd: str | None
    git_branch: str | None
    url: str | None
    resume_cmd: str | None
    created_at: int | None
    updated_at: int | None
    score: float
    snippet: str
    matched_turn: int | None
    files_touched: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "source": self.source,
            "external_id": self.external_id,
            "title": self.title,
            "cwd": self.cwd,
            "git_branch": self.git_branch,
            "url": self.url,
            "resume_cmd": self.resume_cmd,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "score": round(self.score, 4),
            "snippet": self.snippet,
            "matched_turn": self.matched_turn,
            "files_touched": self.files_touched,
        }


@dataclass(frozen=True)
class FileMatch:
    session_key: str
    source: str
    title: str | None
    cwd: str | None
    url: str | None
    resume_cmd: str | None
    updated_at: int | None
    matched_files: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "source": self.source,
            "title": self.title,
            "cwd": self.cwd,
            "url": self.url,
            "resume_cmd": self.resume_cmd,
            "updated_at": self.updated_at,
            "matched_files": self.matched_files,
        }


@dataclass(frozen=True)
class TranscriptSlice:
    session: SessionRecord
    total_turns: int
    start_turn: int
    turns: list[MessageRecord]
    files_touched: list[dict[str, str]] = field(default_factory=list)
    total_files_touched: int | None = None
    matched_turn: int | None = None
    # None when no around_query was given, else whether it matched any turn
    around_query_matched: bool | None = None
    # turn_index to pass as offset for the next page, or None at the end
    next_offset: int | None = None
    # turn_index -> full content length for turns shortened to fit max_chars
    truncated: dict[int, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session.session_key,
            "source": self.session.source,
            "external_id": self.session.external_id,
            "title": self.session.title,
            "cwd": self.session.cwd,
            "git_branch": self.session.git_branch,
            "url": self.session.url,
            "resume_cmd": self.session.resume_cmd,
            "created_at": self.session.created_at,
            "updated_at": self.session.updated_at,
            "total_turns": self.total_turns,
            "start_turn": self.start_turn,
            "next_offset": self.next_offset,
            "matched_turn": self.matched_turn,
            "around_query_matched": self.around_query_matched,
            "truncated_turns": len(self.truncated),
            "total_files_touched": (
                self.total_files_touched
                if self.total_files_touched is not None
                else len(self.files_touched)
            ),
            "files_touched": self.files_touched,
            "turns": [self._turn_dict(turn) for turn in self.turns],
        }

    def _turn_dict(self, turn: MessageRecord) -> dict[str, Any]:
        data: dict[str, Any] = {
            "turn_index": turn.turn_index,
            "role": turn.role,
            "content": turn.content,
            "created_at": turn.created_at,
        }
        full_chars = self.truncated.get(turn.turn_index) if turn.turn_index is not None else None
        if full_chars is not None:
            data["truncated"] = True
            data["full_chars"] = full_chars
        return data


@dataclass
class SyncStats:
    source: str
    scanned: int = 0
    updated: int = 0
    skipped: int = 0
    messages_added: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "scanned": self.scanned,
            "updated": self.updated,
            "skipped": self.skipped,
            "messages_added": self.messages_added,
            "errors": self.errors,
        }

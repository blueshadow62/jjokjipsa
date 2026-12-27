"""쪽집사 로컬 상태 저장소 (%LOCALAPPDATA%\\Jjokjipsa\\state.db, SQLite 3개 표)."""

from __future__ import annotations

import base64
import hashlib
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterable, Iterator, Optional

from app.models import ExtractedTodo, LifecycleStatus, RawMessage, SyncStatus


def get_default_data_dir() -> Path:
    """프로젝트 폴더와 분리된 사용자 로컬 데이터 디렉토리 반환."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "Jjokjipsa"
    return Path.home() / ".jjokjipsa"


def get_default_state_db_path() -> Path:
    return get_default_data_dir() / "state.db"


def make_deterministic_event_id(
    message_key: int,
    due_date: Optional[date],
    due_phrase: str,
) -> str:
    """Google Calendar API 규격(0-9a-v, 5~1024자)에 맞는 결정적 이벤트 ID 생성.

    순번(idx)을 넣지 않아 추출 순서가 바뀌어도 동일 할 일은 항상 같은 ID를 유지.
    동일 ID 재등록 시 409 충돌로 중복 등록 및 사용자 삭제 일정 재생성을 방지.
    """
    due_str = due_date.isoformat() if due_date else "nodate"
    norm_phrase = " ".join((due_phrase or "").strip().lower().split())
    payload = f"jjokjipsa|{message_key}|{due_str}|{norm_phrase}".encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    # RFC 4648 base32hex uses 0-9 and A-V -> lower() yields 0-9a-v exactly!
    encoded = base64.b32hexencode(digest).decode("ascii").lower().rstrip("=")
    return f"jj{encoded[:30]}"


def compute_content_hash(title: str, text: str) -> str:
    payload = f"{title}\n{text}".encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


class StateStore:
    """SQLite 3개 표(meta, messages, todos) 기반 원자적 상태 관리."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path) if db_path else get_default_state_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    message_key INTEGER PRIMARY KEY,
                    receive_date TEXT NOT NULL,
                    sender_dept TEXT NOT NULL,
                    normalized_title TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    collected_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS todos (
                    todo_id TEXT PRIMARY KEY,
                    message_key INTEGER NOT NULL REFERENCES messages(message_key),
                    due_date TEXT,
                    due_time TEXT,
                    due_phrase TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    display_title TEXT NOT NULL,
                    needs_check INTEGER NOT NULL DEFAULT 0,
                    update_kind TEXT NOT NULL DEFAULT 'none',
                    lifecycle_status TEXT NOT NULL DEFAULT 'candidate',
                    sync_status TEXT NOT NULL DEFAULT 'pending',
                    event_id TEXT UNIQUE NOT NULL,
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_todos_due_date ON todos(due_date);
                CREATE INDEX IF NOT EXISTS idx_todos_sync_status ON todos(sync_status);
                CREATE INDEX IF NOT EXISTS idx_messages_dept_title
                    ON messages(sender_dept, normalized_title);
                """
            )

    # ---- meta helpers ----

    def get_meta(self, key: str, default: Optional[str] = None) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_last_message_key(self) -> Optional[int]:
        val = self.get_meta("last_message_key")
        return int(val) if val is not None else None

    def set_last_message_key(self, message_key: int) -> None:
        self.set_meta("last_message_key", str(int(message_key)))

    # ---- transactional batch ingest ----

    def save_batch_and_advance_cursor(
        self,
        items: Iterable[tuple[RawMessage, list[ExtractedTodo], list[str]]],
        new_cursor: int,
        *,
        collected_at: Optional[datetime] = None,
    ) -> int:
        """수집된 쪽지·할 일(1:N)과 커서 갱신을 단일 SQLite 트랜잭션으로 저장.

        Args:
            items: (raw_message, extracted_todos, display_titles_matching_todos) 리스트
            new_cursor: 갱신할 last_message_key
        Returns:
            새로 추가된 todo 건수
        """
        now_iso = (collected_at or datetime.now()).isoformat(timespec="seconds")
        inserted_todos = 0

        with self._connect() as conn:
            for msg, todos, display_titles in items:
                norm_title = todos[0].normalized_title if todos else msg.title.strip()
                conn.execute(
                    """
                    INSERT OR IGNORE INTO messages
                        (message_key, receive_date, sender_dept, normalized_title, content_hash, collected_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg.message_key,
                        msg.receive_dt.isoformat(timespec="seconds") if msg.receive_dt else msg.receive_date_raw,
                        msg.sender_dept,
                        norm_title,
                        compute_content_hash(msg.title, msg.message_text),
                        now_iso,
                    ),
                )

                for todo, disp_title in zip(todos, display_titles):
                    event_id = make_deterministic_event_id(
                        msg.message_key, todo.due_date, todo.due_phrase
                    )
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO todos (
                            todo_id, message_key, due_date, due_time, due_phrase,
                            task_type, display_title, needs_check, update_kind,
                            lifecycle_status, sync_status, event_id, retry_count, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'candidate', 'pending', ?, 0, ?)
                        """,
                        (
                            event_id,
                            msg.message_key,
                            todo.due_date.isoformat() if todo.due_date else None,
                            todo.due_time,
                            todo.due_phrase,
                            todo.task_type,
                            disp_title,
                            1 if todo.needs_check else 0,
                            todo.update_kind,
                            event_id,
                            now_iso,
                        ),
                    )
                    if cur.rowcount > 0:
                        inserted_todos += 1

            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('last_message_key', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(int(new_cursor)),),
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('last_collect_ok_at', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (now_iso,),
            )
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('consecutive_failures', '0') "
                "ON CONFLICT(key) DO UPDATE SET value = '0'"
            )

        return inserted_todos

    # ---- queries for sync & briefing & update matching ----

    def list_synced_event_ids(self) -> list[str]:
        """구글 캘린더에 이미 동기화된 고유 event_id 목록."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT event_id
                FROM todos
                WHERE sync_status = 'synced' AND event_id IS NOT NULL AND event_id != ''
                ORDER BY message_key ASC
                """
            ).fetchall()
            return [str(r["event_id"]) for r in rows]

    def list_pending_sync_todos(self) -> list[dict]:
        """캘린더/외부 동기화가 필요한 pending 또는 failed 할 일 목록."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, m.sender_dept, m.receive_date, m.normalized_title
                FROM todos t
                JOIN messages m ON m.message_key = t.message_key
                WHERE t.sync_status IN ('pending', 'failed')
                  AND t.lifecycle_status NOT IN ('done', 'cancelled', 'ignored')
                ORDER BY t.due_date ASC NULLS LAST, t.message_key ASC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_sync_status(
        self,
        todo_id: str,
        sync_status: SyncStatus,
        *,
        increment_retry: bool = False,
    ) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            if increment_retry:
                conn.execute(
                    "UPDATE todos SET sync_status = ?, retry_count = retry_count + 1, updated_at = ? "
                    "WHERE todo_id = ?",
                    (sync_status, now_iso, todo_id),
                )
            else:
                conn.execute(
                    "UPDATE todos SET sync_status = ?, updated_at = ? WHERE todo_id = ?",
                    (sync_status, now_iso, todo_id),
                )

    def update_lifecycle_status(self, todo_id: str, status: LifecycleStatus) -> None:
        now_iso = datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE todos SET lifecycle_status = ?, updated_at = ? WHERE todo_id = ?",
                (status, now_iso, todo_id),
            )

    def find_matching_todos(
        self,
        sender_dept: str,
        normalized_title: str,
        *,
        within_days: int = 14,
        exclude_message_key: Optional[int] = None,
        reference_dt: Optional[datetime] = None,
    ) -> list[dict]:
        """수정/취소 쪽지 처리를 위해 최근 N일 내 동일 부서 + 정규화 제목의 기존 할 일 조회."""
        ref = reference_dt or datetime.now()
        cutoff_iso = (ref - timedelta(days=within_days)).isoformat(timespec="seconds")
        with self._connect() as conn:
            sql = """
                SELECT t.*, m.sender_dept, m.receive_date, m.normalized_title
                FROM todos t
                JOIN messages m ON m.message_key = t.message_key
                WHERE m.sender_dept = ?
                  AND m.normalized_title = ?
                  AND m.receive_date >= ?
                  AND t.lifecycle_status NOT IN ('done', 'cancelled', 'ignored')
            """
            params: list = [sender_dept, normalized_title, cutoff_iso]
            if exclude_message_key is not None:
                sql += " AND t.message_key != ?"
                params.append(exclude_message_key)
            sql += " ORDER BY m.receive_date DESC"
            return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def list_upcoming_todos(self, ref_date: Optional[date] = None, days: int = 7) -> list[dict]:
        """브리핑/리마인더용: 미완료 할 일 중 기한 경과 + 향후 N일 + 기한 미상 목록."""
        today = ref_date or date.today()
        end_str = (today + timedelta(days=days)).isoformat()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT t.*, m.sender_dept, m.receive_date, m.normalized_title
                FROM todos t
                JOIN messages m ON m.message_key = t.message_key
                WHERE t.lifecycle_status NOT IN ('done', 'cancelled', 'ignored')
                  AND (t.due_date IS NULL OR t.due_date <= ?)
                ORDER BY t.due_date ASC NULLS LAST, t.due_time ASC NULLS LAST
                """,
                (end_str,),
            ).fetchall()
            return [dict(r) for r in rows]

"""쿨메신저 DB 읽기 전용 수집기 (mode=ro 단일 경로, 복사 Fallback 없음)."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional
from urllib.parse import quote

from app.discovery import REQUIRED_COLUMNS
from app.models import RawMessage

_RECV_DATE_RE = re.compile(r"^(\d{4})[/-](\d{1,2})[/-](\d{1,2})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?")
_SENDER_PAREN_RE = re.compile(r"^([^()]+?)\s*\(([^()]+)\)\s*$")
_DEPT_HINT_RE = re.compile(
    r"(?<![가-힣])([가-힣]{0,8}(?:기획부|연구부|정보부|생활부|과정부|지원부|지도부|안전부|진로부|교무부|행정실|보건실|상담실|도서실|홍보팀|일과계|생활기록부계|선도위원회|운영위원회|학년부))"
)


class SchemaChangedError(RuntimeError):
    """쿨메신저 DB 테이블 구조가 변경되었을 때 발생."""


class DBLockedError(RuntimeError):
    """쿨메신저 DB가 잠겨 있어 이번 주기 조회를 건너뛰어야 할 때 발생."""


def _connect_ro(db_path: Path, timeout: float = 5.0) -> sqlite3.Connection:
    posix_path = str(db_path.resolve()).replace(os.sep, "/")
    uri = f"file:{quote(posix_path, safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    conn.execute("PRAGMA query_only = ON")
    return conn


def _verify_schema(conn: sqlite3.Connection) -> set[str]:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tbl_recv)").fetchall()}
    missing = REQUIRED_COLUMNS - cols
    if missing:
        raise SchemaChangedError(f"tbl_recv 필수 열 누락: {', '.join(sorted(missing))}")
    return cols


def parse_receive_date(raw: Optional[str]) -> Optional[datetime]:
    """'2026/12/17 16:22:34 (목)' 형식 문자열에서 요일을 떼고 datetime으로 파싱."""
    if not raw:
        return None
    m = _RECV_DATE_RE.match(raw.strip())
    if not m:
        return None
    try:
        year, month, day, hour, minute = (int(m.group(i)) for i in range(1, 6))
        second = int(m.group(6)) if m.group(6) else 0
        return datetime(year, month, day, hour, minute, second)
    except ValueError:
        return None


def extract_sender_name(sender: Optional[str]) -> str:
    """'홍길동(교무기획부)' 또는 '홍길동(홍길동)'에서 보낸 사람 이름만 깔끔하게 추출."""
    s = (sender or "").strip()
    if not s:
        return ""
    m = _SENDER_PAREN_RE.match(s)
    if m:
        return m.group(1).strip()
    return s


def extract_sender_dept(
    sender: Optional[str],
    title: str = "",
    message_text: str = "",
) -> str:
    """발신자 문자열에서 부서명 추출.

    - '홍길동(교무기획부)'처럼 앞뒤가 다르면 괄호 안을 부서명으로 사용.
    - '홍길동(홍길동)'처럼 실명이 중복된 학교 설정이면 실명을 노출하지 않고
      제목/본문 앞부분에서 부서명('교육연구부', '행정실' 등)을 추론, 없으면 '미지정'.
    """
    s = (sender or "").strip()
    m = _SENDER_PAREN_RE.match(s)
    if m:
        outside, inside = m.group(1).strip(), m.group(2).strip()
        if inside and inside != outside:
            return inside

    # 실명 중복이거나 괄호가 없을 때 제목·본문 앞부분에서 부서명 추론
    probe = f"{title or ''}\n{(message_text or '')[:120]}"
    dm = _DEPT_HINT_RE.search(probe)
    if dm:
        return dm.group(1)
    return "미지정"


def _row_to_raw_message(row: tuple) -> RawMessage:
    mkey, rdate, sender, title, text, mtype, fpath = row
    sender_str = sender or ""
    title_str = title or ""
    text_str = text or ""
    return RawMessage(
        message_key=int(mkey),
        receive_date_raw=rdate or "",
        receive_dt=parse_receive_date(rdate),
        sender=sender_str,
        sender_dept=extract_sender_dept(sender_str, title_str, text_str),
        title=title_str,
        message_text=text_str,
        message_type=int(mtype) if mtype is not None else 0,
        has_attachment=bool(fpath and str(fpath).strip()),
    )


def get_max_message_key(db_path: Path, timeout: float = 5.0) -> int:
    """현재 DB의 MAX(MessageKey) 반환 (비어 있으면 0)."""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_ro(db_path, timeout=timeout)
        _verify_schema(conn)
        val = conn.execute("SELECT MAX(MessageKey) FROM tbl_recv").fetchone()[0]
        return int(val) if val is not None else 0
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DBLockedError(str(exc)) from exc
        raise
    finally:
        if conn is not None:
            conn.close()


def compute_bootstrap_cursor(db_path: Path, lookback_days: int = 3, timeout: float = 5.0) -> int:
    """첫 실행 부트스트랩: 과거 수만 건 소급 방지를 위해 최근 N일 직전의 MessageKey 반환."""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_ro(db_path, timeout=timeout)
        _verify_schema(conn)
        if lookback_days <= 0:
            val = conn.execute("SELECT MAX(MessageKey) FROM tbl_recv").fetchone()[0]
            return int(val) if val is not None else 0

        cutoff = (date.today() - timedelta(days=lookback_days)).strftime("%Y/%m/%d")
        row = conn.execute(
            "SELECT MIN(MessageKey) FROM tbl_recv WHERE ReceiveDate >= ?",
            (cutoff,),
        ).fetchone()
        if row and row[0] is not None:
            return max(0, int(row[0]) - 1)

        val = conn.execute("SELECT MAX(MessageKey) FROM tbl_recv").fetchone()[0]
        return int(val) if val is not None else 0
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise DBLockedError(str(exc)) from exc
        raise
    finally:
        if conn is not None:
            conn.close()


def fetch_new_messages(
    db_path: Path,
    last_message_key: int,
    *,
    timeout: float = 5.0,
    retries: int = 1,
    retry_delay: float = 0.5,
    lookback_days_on_rotation: int = 3,
) -> tuple[list[RawMessage], int, bool]:
    """last_message_key 이후의 새 쪽지를 읽기 전용으로 수집.

    Returns:
        (messages, new_cursor, rotated)
        - rotated=True이면 DB 파일 교체(MAX(MessageKey) < last_message_key)가 감지되어
          자동 재초기화되었음을 의미.
    """
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = _connect_ro(db_path, timeout=timeout)
            cols = _verify_schema(conn)
            has_deleted = "DeletedDate" in cols
            has_filepath = "FilePath" in cols

            max_val = conn.execute("SELECT MAX(MessageKey) FROM tbl_recv").fetchone()[0]
            max_key = int(max_val) if max_val is not None else 0

            rotated = False
            effective_cursor = last_message_key
            if last_message_key > 0 and max_key < last_message_key:
                # DB 회전(아카이빙 후 새 DB 생성) 감지
                rotated = True
                cutoff = (date.today() - timedelta(days=lookback_days_on_rotation)).strftime("%Y/%m/%d")
                r = conn.execute(
                    "SELECT MIN(MessageKey) FROM tbl_recv WHERE ReceiveDate >= ?",
                    (cutoff,),
                ).fetchone()
                effective_cursor = max(0, int(r[0]) - 1) if (r and r[0] is not None) else 0

            fp_expr = "FilePath" if has_filepath else "''"
            del_filter = "AND (DeletedDate IS NULL OR DeletedDate = '')" if has_deleted else ""
            sql = (
                f"SELECT MessageKey, ReceiveDate, Sender, Title, MessageText, MessageType, {fp_expr} "
                f"FROM tbl_recv "
                f"WHERE MessageKey > ? {del_filter} "
                f"ORDER BY MessageKey ASC"
            )
            rows = conn.execute(sql, (effective_cursor,)).fetchall()
            messages = [_row_to_raw_message(r) for r in rows]
            new_cursor = max(effective_cursor, max_key)
            return messages, new_cursor, rotated
        except sqlite3.OperationalError as exc:
            last_exc = exc
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                if attempt < retries:
                    time.sleep(retry_delay)
                    continue
                raise DBLockedError(str(exc)) from exc
            raise
        finally:
            if conn is not None:
                conn.close()

    raise DBLockedError(str(last_exc))


def fetch_messages_by_date_range(
    db_path: Path,
    start_date: date,
    end_date: date,
    *,
    timeout: float = 5.0,
) -> list[RawMessage]:
    """로컬 30일 모의고사(dry_run)용: 특정 날짜 범위의 쪽지를 읽기 전용으로 조회."""
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = _connect_ro(db_path, timeout=timeout)
        cols = _verify_schema(conn)
        has_deleted = "DeletedDate" in cols
        has_filepath = "FilePath" in cols

        start_str = start_date.strftime("%Y/%m/%d")
        end_exclusive = (end_date + timedelta(days=1)).strftime("%Y/%m/%d")

        fp_expr = "FilePath" if has_filepath else "''"
        del_filter = "AND (DeletedDate IS NULL OR DeletedDate = '')" if has_deleted else ""
        sql = (
            f"SELECT MessageKey, ReceiveDate, Sender, Title, MessageText, MessageType, {fp_expr} "
            f"FROM tbl_recv "
            f"WHERE ReceiveDate >= ? AND ReceiveDate < ? {del_filter} "
            f"ORDER BY MessageKey ASC"
        )
        rows = conn.execute(sql, (start_str, end_exclusive)).fetchall()
        return [_row_to_raw_message(r) for r in rows]
    finally:
        if conn is not None:
            conn.close()

"""쿨메신저 DB 3단계 자동 탐색 및 스키마 호환성 점검."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote

from app.models import DBInfo

REQUIRED_COLUMNS = frozenset(
    {
        "MessageKey",
        "Title",
        "MessageText",
        "Sender",
        "ReceiveDate",
        "MessageType",
    }
)


def _to_ro_uri(db_path: Path) -> str:
    posix_path = str(db_path.resolve()).replace(os.sep, "/")
    return f"file:{quote(posix_path, safe='/:')}?mode=ro"


def check_db_compatibility(db_path: Path, timeout: float = 3.0) -> DBInfo:
    """지정된 .udb 파일이 쪽집사와 호환되는 SQLite DB인지 읽기 전용으로 점검."""
    try:
        st = db_path.stat()
    except OSError as exc:
        return DBInfo(
            path=db_path,
            size_bytes=0,
            mtime=0.0,
            compatible=False,
            error=f"파일 접근 불가: {exc}",
        )

    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(_to_ro_uri(db_path), uri=True, timeout=timeout)
        conn.execute("PRAGMA query_only = ON")
        cols = {
            row[1]
            for row in conn.execute("PRAGMA table_info(tbl_recv)").fetchall()
        }
        if not cols:
            return DBInfo(
                path=db_path,
                size_bytes=st.st_size,
                mtime=st.st_mtime,
                compatible=False,
                error="tbl_recv 테이블이 없습니다.",
            )
        missing = REQUIRED_COLUMNS - cols
        if missing:
            return DBInfo(
                path=db_path,
                size_bytes=st.st_size,
                mtime=st.st_mtime,
                compatible=False,
                error=f"필수 열 누락: {', '.join(sorted(missing))}",
            )
        row_count = conn.execute("SELECT COUNT(*) FROM tbl_recv").fetchone()[0]
        return DBInfo(
            path=db_path,
            size_bytes=st.st_size,
            mtime=st.st_mtime,
            compatible=True,
            row_count=int(row_count),
        )
    except sqlite3.Error as exc:
        return DBInfo(
            path=db_path,
            size_bytes=st.st_size,
            mtime=st.st_mtime,
            compatible=False,
            error=f"SQLite 점검 실패: {exc}",
        )
    finally:
        if conn is not None:
            conn.close()


def _iter_candidate_dirs() -> Iterable[Path]:
    """1~2단계 표준/보조 쿨메신저 데이터 경로 후보를 순서대로 반환."""
    seen: set[Path] = set()

    def _emit(p: Path) -> Optional[Path]:
        try:
            rp = p.resolve()
        except OSError:
            return None
        if rp in seen or not rp.is_dir():
            return None
        seen.add(rp)
        return rp

    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        # 1단계: 표준 경로
        for sub in ("CoolMessenger/Memo", "CoolMessenger"):
            d = _emit(Path(local_app) / sub)
            if d:
                yield d

    app_data = os.environ.get("APPDATA")
    if app_data:
        d = _emit(Path(app_data) / "CoolMessenger" / "Memo")
        if d:
            yield d

    user_profile = os.environ.get("USERPROFILE")
    if user_profile:
        for sub in ("Documents/CoolMessenger Files", "문서/CoolMessenger Files"):
            d = _emit(Path(user_profile) / sub)
            if d:
                yield d

    # 2단계: Windows 레지스트리 보조 탐색
    try:
        import winreg  # type: ignore

        reg_paths = [
            (winreg.HKEY_CURRENT_USER, r"Software\JiranSoft\CoolMessenger"),
            (winreg.HKEY_CURRENT_USER, r"Software\JiranComms\CoolMessenger"),
            (winreg.HKEY_CURRENT_USER, r"Software\CoolMessenger"),
        ]
        for root, key_path in reg_paths:
            try:
                with winreg.OpenKey(root, key_path) as key:
                    for val_name in ("DataPath", "MemoPath", "InstallPath", "Path"):
                        try:
                            val, _ = winreg.QueryValueEx(key, val_name)
                            if isinstance(val, str) and val:
                                d = _emit(Path(val))
                                if d:
                                    yield d
                        except OSError:
                            continue
            except OSError:
                continue
    except ImportError:
        pass


def find_coolmsg_dbs(extra_dirs: Optional[Iterable[Path]] = None) -> list[DBInfo]:
    """시스템에서 호환 가능한 쿨메신저 .udb 파일을 탐색해 최신 수정순으로 반환."""
    candidates: list[Path] = []
    seen_files: set[Path] = set()

    dirs = list(_iter_candidate_dirs())
    if extra_dirs:
        for d in extra_dirs:
            if d.is_dir():
                dirs.append(d)

    for folder in dirs:
        try:
            for udb in folder.glob("*.udb"):
                # Memo_old 등 옛 아카이브 제외, 자동저장 파일 제외
                if udb.name.startswith("~"):
                    continue
                rp = udb.resolve()
                if rp not in seen_files and rp.is_file():
                    seen_files.add(rp)
                    candidates.append(rp)
        except OSError:
            continue

    infos = [check_db_compatibility(p) for p in candidates]
    # 호환 DB 우선, 그다음 최근 수정순
    infos.sort(key=lambda info: (not info.compatible, -info.mtime))
    return infos


def find_best_db(extra_dirs: Optional[Iterable[Path]] = None) -> Optional[DBInfo]:
    """가장 적합한(호환 + 최신 수정) 쿨메신저 DB 1개를 반환."""
    for info in find_coolmsg_dbs(extra_dirs=extra_dirs):
        if info.compatible:
            return info
    return None

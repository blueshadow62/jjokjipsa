"""Google Calendar API v3 연동 (표준 라이브러리 전용 단일 OAuth + 결정적 event_id).

설계 원칙 (3자 합의안):
- 전용/징검다리 계정의 기본(primary) 캘린더 사용
- 결정적 event_id (0-9a-v, 5~1024자)로 409 중복 등록 및 사용자 삭제 일정 재생성 방지
- [수정]/[기한연장]: 14일 내 동일 부서+정규화 제목 매칭 후보가 정확히 1건이고 기한 변경 명시 시만 PATCH
- [취소]: 자동 삭제 금지, 매칭 1건 시 기존 일정 제목에 '[취소확인]' 패치
- token.json은 %LOCALAPPDATA%\\Jjokjipsa\\에 분리 보관
"""

from __future__ import annotations

import http.server
import json
import logging
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from app.state import StateStore, get_default_data_dir

logger = logging.getLogger(__name__)

CALENDAR_SCOPE = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
)
_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_CAL_API_ROOT = "https://www.googleapis.com/calendar/v3"
_CAL_BASE = f"{_CAL_API_ROOT}/calendars/primary/events"


class GoogleAuthError(RuntimeError):
    """OAuth 토큰 누락·만료(invalid_grant) 등으로 재인증이 필요할 때 발생."""


class GoogleCalendarError(RuntimeError):
    """Google Calendar API 호출 실패."""


def get_default_token_path() -> Path:
    return get_default_data_dir() / "google_token.json"


def get_default_client_secret_path() -> Path:
    return get_default_data_dir() / "client_secret.json"


def load_client_secret(secret_path: Path) -> tuple[str, str]:
    """Google Cloud OAuth client_secret.json(installed 또는 web)에서 (client_id, client_secret) 추출."""
    if not secret_path.is_file():
        raise GoogleAuthError(f"OAuth 클라이언트 비밀 파일이 없습니다: {secret_path}")
    try:
        data = json.loads(secret_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise GoogleAuthError(f"client_secret.json 읽기 실패: {exc}") from exc
    block = data.get("installed") or data.get("web") or data
    cid = (block.get("client_id") or "").strip()
    csec = (block.get("client_secret") or "").strip()
    if not cid or not csec:
        raise GoogleAuthError("client_secret.json에 client_id 또는 client_secret이 없습니다.")
    return cid, csec


def _default_http_request(
    method: str,
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    body: Optional[bytes] = None,
    timeout: float = 12.0,
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(url, data=body, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            parsed = {"raw": raw[:200]}
        return exc.code, parsed
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise GoogleCalendarError(f"네트워크/응답 오류: {type(exc).__name__}") from exc


def run_oauth_loopback_flow(
    client_secret_path: Path,
    *,
    token_path: Optional[Path] = None,
    timeout_sec: int = 180,
    http_request: Callable[..., tuple[int, dict[str, Any]]] = _default_http_request,
) -> dict[str, Any]:
    """브라우저 OAuth 2.0 루프백 로그인으로 Refresh Token 발급 후 저장."""
    client_id, client_secret = load_client_secret(client_secret_path)
    state = secrets.token_urlsafe(16)
    result_box: dict[str, Optional[str]] = {"code": None, "error": None}
    done = threading.Event()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            if qs.get("state", [None])[0] != state:
                result_box["error"] = "OAuth state 불일치"
            elif "error" in qs:
                result_box["error"] = qs["error"][0]
            elif "code" in qs:
                result_box["code"] = qs["code"][0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            msg = (
                "<h2>쪽집사 구글 캘린더 인증 완료</h2><p>이 창을 닫고 쪽집사로 돌아가십시오.</p>"
                if result_box["code"]
                else f"<h2>인증 실패</h2><p>{result_box['error'] or '취소됨'}</p>"
            )
            self.wfile.write(msg.encode("utf-8"))
            done.set()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    auth_params = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": CALENDAR_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
    )
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    try:
        webbrowser.open(f"{_AUTH_URL}?{auth_params}")
        if not done.wait(timeout=timeout_sec):
            raise GoogleAuthError("구글 로그인 시간이 초과되었습니다.")
    finally:
        server.shutdown()
        server.server_close()

    if result_box["error"] or not result_box["code"]:
        raise GoogleAuthError(f"구글 인증이 완료되지 않았습니다: {result_box['error'] or '취소'}")

    form = urllib.parse.urlencode(
        {
            "code": result_box["code"],
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    status, data = http_request(
        "POST",
        _TOKEN_URL,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        body=form,
    )
    if status != 200 or "access_token" not in data:
        raise GoogleAuthError(f"토큰 발급 실패 (HTTP {status}): {data.get('error', '')}")

    token_data = {
        "access_token": data["access_token"],
        "refresh_token": data.get("refresh_token", ""),
        "expires_at": int(time.time()) + int(data.get("expires_in", 3600)) - 60,
        "client_id": client_id,
        "client_secret": client_secret,
        "scope": data.get("scope", CALENDAR_SCOPE),
    }
    target = token_path or get_default_token_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(token_data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return token_data


class GoogleCalendarClient:
    """Google Calendar API v3 경량 클라이언트."""

    def __init__(
        self,
        *,
        token_path: Optional[Path] = None,
        client_secret_path: Optional[Path] = None,
        calendar_id: str = "primary",
        http_request: Callable[..., tuple[int, dict[str, Any]]] = _default_http_request,
    ) -> None:
        self.token_path = token_path or get_default_token_path()
        self.client_secret_path = client_secret_path
        self.calendar_id = (calendar_id or "").strip() or "primary"
        self._http = http_request

    def _events_base(self, calendar_id: Optional[str] = None) -> str:
        cid = (calendar_id if calendar_id is not None else self.calendar_id).strip() or "primary"
        return f"{_CAL_API_ROOT}/calendars/{urllib.parse.quote(cid, safe='')}/events"

    def _load_token(self) -> dict[str, Any]:
        if not self.token_path.is_file():
            raise GoogleAuthError("구글 계정이 연결되지 않았습니다. 설정에서 로그인하십시오.")
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise GoogleAuthError(f"토큰 파일 손상: {exc}") from exc

    def _save_token(self, token_data: dict[str, Any]) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(token_data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.token_path)

    def _ensure_access_token(self) -> str:
        tok = self._load_token()
        if tok.get("access_token") and int(tok.get("expires_at", 0)) > int(time.time()):
            return str(tok["access_token"])

        refresh = (tok.get("refresh_token") or "").strip()
        if not refresh:
            raise GoogleAuthError("Refresh Token이 없습니다. 다시 로그인하십시오.")

        cid = tok.get("client_id") or ""
        csec = tok.get("client_secret") or ""
        if (not cid or not csec) and self.client_secret_path and self.client_secret_path.is_file():
            cid, csec = load_client_secret(self.client_secret_path)

        form = urllib.parse.urlencode(
            {
                "client_id": cid,
                "client_secret": csec,
                "refresh_token": refresh,
                "grant_type": "refresh_token",
            }
        ).encode("utf-8")
        status, data = self._http(
            "POST",
            _TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            body=form,
        )
        if status != 200 or "access_token" not in data:
            err = data.get("error", "")
            if err == "invalid_grant" or status in (400, 401):
                raise GoogleAuthError("구글 인증이 만료되었습니다(invalid_grant). 다시 로그인하십시오.")
            raise GoogleCalendarError(f"토큰 갱신 실패 (HTTP {status})")

        tok["access_token"] = data["access_token"]
        tok["expires_at"] = int(time.time()) + int(data.get("expires_in", 3600)) - 60
        self._save_token(tok)
        return str(tok["access_token"])

    def _api(self, method: str, url: str, payload: Optional[dict[str, Any]] = None) -> tuple[int, dict[str, Any]]:
        access_token = self._ensure_access_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        status, data = self._http(method, url, headers=headers, body=body)
        if status == 401:
            raise GoogleAuthError("구글 인증이 유효하지 않습니다. 다시 로그인하십시오.")
        return status, data

    def test_connection(self) -> str:
        """calendar.events 권한으로 대상 캘린더 이벤트 목록(1건)을 조회해 연결 정상 여부 확인."""
        status, data = self._api("GET", f"{self._events_base()}?maxResults=1")
        if status != 200:
            raise GoogleCalendarError(f"캘린더 연결 실패 (HTTP {status})")
        return str(data.get("summary") or self.calendar_id)

    def list_calendars(self) -> list[dict[str, Any]]:
        """쓰기 가능한 내 구글 캘린더 목록을 반환한다 (기본 캘린더 우선)."""
        status, data = self._api("GET", f"{_CAL_API_ROOT}/users/me/calendarList?minAccessRole=writer")
        if status == 403:
            raise GoogleCalendarError(
                "캘린더 목록 읽기 권한이 없습니다. '구글 계정 로그인'을 한 번 다시 하거나, 캘린더 ID를 직접 입력하십시오."
            )
        if status != 200:
            raise GoogleCalendarError(f"캘린더 목록 조회 실패 (HTTP {status})")
        items = data.get("items") or []
        calendars: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            calendars.append(
                {
                    "id": str(item["id"]),
                    "summary": str(item.get("summaryOverride") or item.get("summary") or item["id"]),
                    "primary": bool(item.get("primary")),
                }
            )
        calendars.sort(key=lambda c: (not c["primary"], c["summary"].lower()))
        return calendars

    def move_event(
        self,
        event_id: str,
        destination_calendar_id: str,
        *,
        source_calendar_id: str = "primary",
    ) -> Literal["moved", "not_found"]:  # type: ignore[name-defined]
        """이미 등록된 일정을 다른 캘린더로 이동한다."""
        dest = destination_calendar_id.strip()
        src = source_calendar_id.strip() or "primary"
        if not dest or dest == src:
            return "not_found"
        url = (
            f"{self._events_base(src)}/{urllib.parse.quote(event_id, safe='')}/move"
            f"?destination={urllib.parse.quote(dest, safe='')}"
        )
        status, data = self._api("POST", url)
        if status == 200:
            return "moved"
        if status in (404, 410):
            return "not_found"
        raise GoogleCalendarError(f"일정 이동 실패 (HTTP {status}): {data.get('error', {}).get('message', '')}")

    @staticmethod
    def build_event_body(
        *,
        event_id: str,
        summary: str,
        due_date_str: str,
        due_time_str: Optional[str],
        description: str,
        message_key: int,
    ) -> dict[str, Any]:
        """마감 시각이 있으면 1시간 일정, 없으면 종일 일정으로 Google Calendar 이벤트 본문 생성."""
        d = date.fromisoformat(due_date_str)
        if due_time_str:
            hh, mm = (int(x) for x in due_time_str.split(":"))
            end_dt = datetime(d.year, d.month, d.day, hh, mm)
            start_dt = end_dt - timedelta(hours=1)
            if start_dt.date() < d:
                start_dt = datetime(d.year, d.month, d.day, 0, 0)
            start_obj = {"dateTime": start_dt.strftime("%Y-%m-%dT%H:%M:00+09:00"), "timeZone": "Asia/Seoul"}
            end_obj = {"dateTime": end_dt.strftime("%Y-%m-%dT%H:%M:00+09:00"), "timeZone": "Asia/Seoul"}
        else:
            start_obj = {"date": d.isoformat()}
            end_obj = {"date": (d + timedelta(days=1)).isoformat()}

        return {
            "id": event_id,
            "summary": summary,
            "description": description,
            "start": start_obj,
            "end": end_obj,
            "extendedProperties": {"private": {"coolmsg_key": str(message_key), "source": "jjokjipsa"}},
        }

    def insert_event(self, event_body: dict[str, Any]) -> Literal["created", "exists"]:  # type: ignore[name-defined]
        """결정적 event_id로 일정 등록. 409(이미 존재/사용자 삭제)이면 중복 생성하지 않고 'exists' 반환."""
        status, data = self._api("POST", self._events_base(), event_body)
        if status in (200, 201):
            return "created"
        if status == 409:
            return "exists"
        raise GoogleCalendarError(f"일정 등록 실패 (HTTP {status}): {data.get('error', {}).get('message', '')}")

    def patch_event(self, event_id: str, patch_body: dict[str, Any]) -> bool:
        """기존 일정 수정(PATCH). 사용자가 이미 지운 일정(404/410)이면 False 반환."""
        url = f"{self._events_base()}/{urllib.parse.quote(event_id, safe='')}"
        status, data = self._api("PATCH", url, patch_body)
        if status == 200:
            return True
        if status in (404, 410):
            return False
        raise GoogleCalendarError(f"일정 수정 실패 (HTTP {status}): {data.get('error', {}).get('message', '')}")


def move_synced_todos(
    store: StateStore,
    client: GoogleCalendarClient,
    destination_calendar_id: str,
    *,
    source_calendar_id: str = "primary",
) -> tuple[int, int, int]:
    """이미 동기화된 일정들을 source_calendar_id에서 destination_calendar_id로 일괄 이동한다.

    Returns:
        (moved_count, skipped_count, failed_count)
    """
    dest = destination_calendar_id.strip()
    if not dest or dest == (source_calendar_id.strip() or "primary"):
        raise GoogleCalendarError("이동할 대상 캘린더 ID가 기본 캘린더와 같거나 비어 있습니다.")
    moved = skipped = failed = 0
    for event_id in store.list_synced_event_ids():
        try:
            outcome = client.move_event(event_id, dest, source_calendar_id=source_calendar_id)
            if outcome == "moved":
                moved += 1
            else:
                skipped += 1
        except GoogleAuthError:
            raise
        except GoogleCalendarError as exc:
            logger.warning("캘린더 일정 이동 실패 (%s): %s", event_id, exc)
            failed += 1
    return moved, skipped, failed


def sync_pending_todos(
    store: StateStore,
    client: GoogleCalendarClient,
    *,
    review_prefix: bool = False,
) -> tuple[int, int]:
    """미동기화 할 일(기한 있음)을 기본 캘린더에 등록/수정/취소표시.

    Returns:
        (synced_count, failed_count)
    """
    pending = store.list_pending_sync_todos()
    synced = 0
    failed = 0

    for item in pending:
        todo_id = item["todo_id"]
        update_kind = item.get("update_kind", "none")
        due_date_str = item.get("due_date")
        summary = item["display_title"]
        if review_prefix and not summary.startswith("[확인]"):
            summary = f"[확인] {summary}"

        try:
            # 1) [취소] 쪽지: 자동 삭제 금지 → 유일 매칭 1건 시 기존 일정 제목에 [취소확인] 패치
            if update_kind == "cancel":
                matches = store.find_matching_todos(
                    item["sender_dept"],
                    item["normalized_title"],
                    within_days=14,
                    exclude_message_key=item["message_key"],
                )
                synced_matches = [m for m in matches if m.get("sync_status") == "synced"]
                if len(synced_matches) == 1:
                    target = synced_matches[0]
                    new_title = target["display_title"]
                    if not new_title.startswith("[취소확인]"):
                        new_title = f"[취소확인] {new_title}"
                    client.patch_event(target["event_id"], {"summary": new_title})
                store.update_sync_status(todo_id, "synced")
                store.update_lifecycle_status(todo_id, "cancelled")
                synced += 1
                continue

            # 기한 없는 일반 할 일은 캘린더 등록 생략 (브리핑에서만 안내)
            if not due_date_str:
                continue

            # 2) [수정]/[기한연장]: 14일 내 동일 부서+정규화 제목 매칭 후보가 정확히 1건일 때만 PATCH
            if update_kind == "update":
                matches = store.find_matching_todos(
                    item["sender_dept"],
                    item["normalized_title"],
                    within_days=14,
                    exclude_message_key=item["message_key"],
                )
                synced_matches = [m for m in matches if m.get("sync_status") == "synced"]
                if len(synced_matches) == 1:
                    target = synced_matches[0]
                    old_due = target.get("due_date") or "미상"
                    patch_title = f"[변경] {summary}" if not summary.startswith("[변경]") else summary
                    ev = client.build_event_body(
                        event_id=target["event_id"],
                        summary=patch_title,
                        due_date_str=due_date_str,
                        due_time_str=item.get("due_time"),
                        description=f"기존 기한: {old_due}\n쪽지 번호: CM-{item['message_key']} (쪽집사 자동 변경)",
                        message_key=item["message_key"],
                    )
                    ev.pop("id", None)
                    client.patch_event(target["event_id"], ev)
                    store.update_sync_status(todo_id, "synced")
                    store.update_lifecycle_status(todo_id, "done")
                    synced += 1
                    continue

            # 3) 일반 신규 등록 (결정적 event_id로 409 중복/삭제 재생성 방지)
            ev_body = client.build_event_body(
                event_id=item["event_id"],
                summary=summary,
                due_date_str=due_date_str,
                due_time_str=item.get("due_time"),
                description=f"보낸 곳: {item['sender_dept']}\n쪽지 번호: CM-{item['message_key']} (쪽집사 자동 등록)",
                message_key=item["message_key"],
            )
            outcome = client.insert_event(ev_body)
            if outcome == "exists":
                store.update_sync_status(todo_id, "deleted_by_user")
            else:
                store.update_sync_status(todo_id, "synced")
            synced += 1
        except GoogleAuthError:
            raise
        except GoogleCalendarError as exc:
            logger.warning("캘린더 동기화 실패 (%s): %s", todo_id, exc)
            store.update_sync_status(todo_id, "failed", increment_retry=True)
            failed += 1

    return synced, failed

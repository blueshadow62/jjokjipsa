"""텔레그램 봇 알림 모듈 (Python 표준 라이브러리만 사용, 외부 의존성 0)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.privacy import format_telegram_realtime, split_telegram_chunks

_API_BASE = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    """Telegram Bot API 호출 실패."""


class TelegramNotifier:
    """본인 Chat ID 1명에게만 전송하는 경량 Telegram Bot 클라이언트."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        *,
        timeout: float = 10.0,
        http_post: Optional[Callable[[str, dict[str, Any], float], dict[str, Any]]] = None,
    ) -> None:
        self.bot_token = (bot_token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.timeout = timeout
        self._http_post = http_post or self._default_http_post

    @staticmethod
    def _default_http_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise TelegramError(f"HTTP {exc.code}: {body[:200]}") from exc
        except urllib.error.URLError as exc:
            raise TelegramError(f"네트워크 오류: {exc.reason}") from exc
        except (TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise TelegramError(f"통신/응답 오류: {type(exc).__name__}") from exc

    def _call(self, method: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        if not self.bot_token:
            raise TelegramError("텔레그램 봇 토큰이 비어 있습니다.")
        url = _API_BASE.format(token=self.bot_token, method=method)
        res = self._http_post(url, payload or {}, self.timeout)
        if not res.get("ok"):
            raise TelegramError(f"Telegram API 오류: {res.get('description', '알 수 없는 오류')}")
        return res

    def check_bot(self) -> str:
        """봇 토큰 유효성 확인 후 봇 이름(@username) 반환."""
        res = self._call("getMe")
        result = res.get("result") or {}
        username = result.get("username") or result.get("first_name") or "bot"
        return f"@{username}"

    def detect_latest_chat_id(self) -> Optional[str]:
        """사용자가 봇에게 /start 또는 아무 말을 보낸 뒤 최신 Chat ID를 자동 조회."""
        res = self._call("getUpdates", {"limit": 10})
        updates = res.get("result") or []
        for upd in reversed(updates):
            msg = upd.get("message") or upd.get("edited_message") or {}
            chat = msg.get("chat") or {}
            cid = chat.get("id")
            if cid is not None:
                return str(cid)
        return None

    def send_text(self, text: str) -> int:
        """긴 텍스트는 4,000자 단위로 자동 분할해 등록된 본인 Chat ID로만 전송."""
        if not self.chat_id:
            raise TelegramError("텔레그램 Chat ID가 비어 있습니다.")
        chunks = split_telegram_chunks(text, max_chars=4000)
        for chunk in chunks:
            self._call(
                "sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
            )
        return len(chunks)

    def send_test_message(self) -> int:
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        return self.send_text(
            f"✅ [쪽집사] 텔레그램 연동 테스트 성공!\n"
            f"시각: {now_str}\n"
            f"이제 쿨메신저 새 쪽지와 마감 브리핑을 이 채팅방으로 받아보실 수 있습니다."
        )

    def send_realtime_message(
        self,
        msg: RawMessage,
        todos: list[ExtractedTodo],
        privacy_cfg: PrivacyConfig,
    ) -> int:
        chunks = format_telegram_realtime(msg, todos, privacy_cfg)
        for chunk in chunks:
            self._call(
                "sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "disable_web_page_preview": True,
                },
            )
        return len(chunks)


def build_briefing_text(
    todos: list[dict],
    *,
    ref_date: Optional[date] = None,
    last_collect_ok_at: Optional[str] = None,
    title_prefix: str = "일일 브리핑",
) -> str:
    """누적형 할 일 브리핑 텍스트 생성 (0건 포함 생존 확인, 절대 날짜 병기)."""
    today = ref_date or date.today()
    tomorrow = today + timedelta(days=1)
    wd = "월화수목금토일"[today.weekday()]

    overdue: list[dict] = []
    urgent: list[dict] = []
    upcoming: list[dict] = []
    undated: list[dict] = []

    for t in todos:
        due_str = t.get("due_date")
        if not due_str:
            undated.append(t)
            continue
        try:
            d = date.fromisoformat(due_str)
        except ValueError:
            undated.append(t)
            continue
        if d < today:
            overdue.append(t)
        elif d <= tomorrow:
            urgent.append(t)
        else:
            upcoming.append(t)

    def _fmt(item: dict) -> str:
        d_str = item.get("due_date") or "기한미상"
        tm = f" {item['due_time']}" if item.get("due_time") else ""
        chk = " [확인필요]" if item.get("needs_check") else ""
        return f"• {d_str}{tm} | {item.get('display_title', '')}{chk}"

    lines = [
        f"📋 [쪽집사 {title_prefix}] {today.isoformat()}({wd})",
        f"임박 {len(urgent)}건 · 경과 {len(overdue)}건 · 예정 {len(upcoming)}건 · 확인필요 {len(undated)}건",
    ]

    if not (overdue or urgent or upcoming or undated):
        lines.append("\n✅ 현재 등록된 예정 할 일이 없습니다.")
    else:
        if overdue:
            lines.append("\n🔴 기한 경과 (미완료)")
            lines.extend(_fmt(x) for x in overdue[:15])
        if urgent:
            lines.append(f"\n🟠 긴급 마감 ({today.strftime('%m/%d')}~{tomorrow.strftime('%m/%d')})")
            lines.extend(_fmt(x) for x in urgent[:15])
        if upcoming:
            lines.append("\n🟡 향후 7일 마감")
            lines.extend(_fmt(x) for x in upcoming[:20])
        if undated:
            lines.append("\n⚪ 기한 미상 / 확인 필요")
            lines.extend(_fmt(x) for x in undated[:10])

    ok_str = last_collect_ok_at or "기록 없음"
    lines.append(f"\n— 시스템 정상 · 마지막 수집: {ok_str}")
    return "\n".join(lines)


def build_due_reminder_text(todos: list[dict], *, ref_date: Optional[date] = None) -> Optional[str]:
    """당일 마감 할 일이 있을 때만 리마인더 텍스트 생성 (없으면 None)."""
    today = ref_date or date.today()
    today_iso = today.isoformat()
    today_items = [t for t in todos if t.get("due_date") == today_iso]
    if not today_items:
        return None
    wd = "월화수목금토일"[today.weekday()]
    lines = [f"⏰ [쪽집사 오늘 마감 알림] {today_iso}({wd}) — {len(today_items)}건"]
    for item in today_items:
        tm = f" {item['due_time']}" if item.get("due_time") else ""
        lines.append(f"• 오늘{tm} | {item.get('display_title', '')}")
    return "\n".join(lines)

"""쪽집사 백그라운드 감시·수집·알림·브리핑 서비스 엔진."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

from app.ai_adapter import CloudAIAdapter
from app.collect import (
    DBLockedError,
    SchemaChangedError,
    compute_bootstrap_cursor,
    fetch_new_messages,
)
from app.config import AppConfig
from app.extract import AIAdapter, extract_todos
from app.notify_telegram import (
    TelegramError,
    TelegramNotifier,
    build_briefing_text,
    build_due_reminder_text,
)
from app.privacy import format_todo_title
from app.state import StateStore
from app.sync_google import (
    GoogleAuthError,
    GoogleCalendarClient,
    GoogleCalendarError,
    sync_pending_todos,
)

logger = logging.getLogger(__name__)


@dataclass
class TickResult:
    new_messages: int = 0
    new_todos: int = 0
    telegram_sent: int = 0
    calendar_synced: int = 0
    calendar_failed: int = 0
    briefing_sent: bool = False
    reminder_sent: bool = False
    auth_error: Optional[str] = None
    error: Optional[str] = None


def _parse_hhmm(hhmm: str) -> Optional[tuple[int, int]]:
    try:
        parts = hhmm.strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except (ValueError, IndexError):
        pass
    return None


class JjokjipsaService:
    """쿨메신저 .udb-wal 감시 + 1분 안전 폴링 + 텔레그램 실시간/브리핑/리마인더."""

    def __init__(
        self,
        config: AppConfig,
        *,
        store: Optional[StateStore] = None,
        notifier_factory: Optional[Callable[[AppConfig], Optional[TelegramNotifier]]] = None,
        calendar_factory: Optional[Callable[[AppConfig], Optional[GoogleCalendarClient]]] = None,
        ai_factory: Optional[Callable[[AppConfig], Optional[AIAdapter]]] = None,
        on_status_change: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.config = config
        self.store = store or StateStore()
        self._notifier_factory = notifier_factory or self._default_notifier
        self._calendar_factory = calendar_factory or self._default_calendar
        self._ai_factory = ai_factory or self._default_ai
        self._on_status_change = on_status_change
        self._stop_event = threading.Event()
        self._paused = False
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._last_wal_sig: Optional[tuple[float, int]] = None
        self._last_poll_ts: float = 0.0
        self.last_status: str = "대기 중"

    @staticmethod
    def _default_notifier(cfg: AppConfig) -> Optional[TelegramNotifier]:
        if cfg.telegram_bot_token and cfg.telegram_chat_id:
            return TelegramNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
        return None

    @staticmethod
    def _default_calendar(cfg: AppConfig) -> Optional[GoogleCalendarClient]:
        if not cfg.enable_google_calendar:
            return None
        sec = Path(cfg.google_client_secret_path) if cfg.google_client_secret_path else None
        return GoogleCalendarClient(client_secret_path=sec)

    @staticmethod
    def _default_ai(cfg: AppConfig) -> Optional[AIAdapter]:
        if cfg.enable_ai and cfg.ai_api_key:
            return CloudAIAdapter(
                cfg.ai_provider,
                cfg.ai_api_key,
                mode=cfg.ai_mode,
                privacy_config=cfg.to_privacy_config(for_calendar=False),
            )
        return None

    def update_config(self, config: AppConfig) -> None:
        with self._lock:
            self.config = config
            self._last_wal_sig = None

    def set_paused(self, paused: bool) -> None:
        self._paused = paused
        self._emit_status("일시정지됨" if paused else "실행 중")

    @property
    def is_paused(self) -> bool:
        return self._paused

    def _emit_status(self, text: str) -> None:
        self.last_status = text
        if self._on_status_change:
            try:
                self._on_status_change(text)
            except Exception:
                pass

    def _get_wal_signature(self, db_path: Path) -> Optional[tuple[float, int]]:
        wal_path = Path(f"{db_path}-wal")
        target = wal_path if wal_path.exists() else db_path
        try:
            st = target.stat()
            return (st.st_mtime, st.st_size)
        except OSError:
            return None

    def run_once(self, *, now: Optional[datetime] = None, force_briefing: bool = False) -> TickResult:
        """수집 → 추출 → 저장 → 실시간 알림 → 정기 브리핑/리마인더 1회 수행."""
        res = TickResult()
        current = now or datetime.now()

        with self._lock:
            cfg = self.config

        if not cfg.db_path:
            res.error = "쿨메신저 DB 경로가 설정되지 않았습니다."
            self._emit_status("DB 미설정")
            return res

        db_path = Path(cfg.db_path)
        if not db_path.is_file():
            res.error = f"DB 파일을 찾을 수 없습니다: {db_path}"
            self._emit_status("DB 파일 없음")
            return res

        notifier = self._notifier_factory(cfg)
        cal_client = self._calendar_factory(cfg)
        ai_adapter = self._ai_factory(cfg)
        tg_privacy = cfg.to_privacy_config(for_calendar=False)
        cal_privacy = cfg.to_privacy_config(for_calendar=True)

        # 1. 수집 + 추출 + 단일 트랜잭션 저장
        try:
            cursor = self.store.get_last_message_key()
            if cursor is None:
                cursor = compute_bootstrap_cursor(db_path, lookback_days=cfg.bootstrap_lookback_days)
                self.store.set_last_message_key(cursor)
                logger.info("초기 부트스트랩 커서 설정: %d", cursor)

            messages, new_cursor, rotated = fetch_new_messages(db_path, cursor)
            if rotated:
                logger.warning("쿨메신저 DB 회전 감지 — 커서를 %d로 재설정했습니다.", new_cursor)

            res.new_messages = len(messages)
            batch_items = []
            extracted_pairs = []
            for msg in messages:
                todos = extract_todos(msg, ai_adapter=ai_adapter)
                display_titles = [format_todo_title(msg, t, cal_privacy) for t in todos]
                batch_items.append((msg, todos, display_titles))
                extracted_pairs.append((msg, todos))

            if messages or new_cursor != cursor:
                res.new_todos = self.store.save_batch_and_advance_cursor(
                    batch_items, new_cursor, collected_at=current
                )
            else:
                self.store.set_meta("last_collect_ok_at", current.isoformat(timespec="seconds"))

            # 2. 텔레그램 실시간 알림 (체크된 경우)
            if cfg.enable_telegram_realtime and notifier and extracted_pairs:
                for msg, todos in extracted_pairs:
                    if cfg.telegram_realtime_filter == "todo_only" and not todos:
                        continue
                    try:
                        notifier.send_realtime_message(msg, todos, tg_privacy)
                        res.telegram_sent += 1
                    except TelegramError as exc:
                        logger.warning("텔레그램 실시간 전송 실패 (CM-%d): %s", msg.message_key, exc)

        except DBLockedError as exc:
            self._bump_failure()
            res.error = f"DB 잠금(다음 주기 재시도): {exc}"
            logger.info("쿨메신저 DB 잠금 — 다음 주기에 재시도합니다.")
        except SchemaChangedError as exc:
            self._bump_failure()
            res.error = f"DB 구조 변경 감지: {exc}"
            logger.error("DB 스키마 변경: %s", exc)
            self._emit_status("오류: DB 구조 변경")
            return res
        except Exception as exc:
            self._bump_failure()
            res.error = f"수집 오류: {exc}"
            logger.exception("수집 중 예기치 않은 오류")

        # 2.5. 구글 캘린더 동기화 (체크된 경우, 새 쪽지가 없어도 미동기화/실패분 재시도)
        if cfg.enable_google_calendar and cal_client is not None:
            try:
                synced, failed = sync_pending_todos(
                    self.store, cal_client, review_prefix=cfg.calendar_review_prefix
                )
                res.calendar_synced = synced
                res.calendar_failed = failed
            except GoogleAuthError as exc:
                res.auth_error = str(exc)
                res.error = f"구글 인증 필요: {exc}"
                logger.warning("구글 캘린더 인증 오류: %s", exc)
            except GoogleCalendarError as exc:
                logger.warning("구글 캘린더 동기화 오류: %s", exc)

        # 3. 텔레그램 정기 브리핑 (평일 지정 시각 이후 1일 1통, 0건 포함)
        if cfg.enable_telegram_briefing and notifier:
            today_iso = current.date().isoformat()
            last_brief = self.store.get_meta("last_briefing_date")
            should_brief = force_briefing
            if not should_brief and current.weekday() < 5 and last_brief != today_iso:
                hm = _parse_hhmm(cfg.briefing_time)
                if hm and (current.hour, current.minute) >= hm:
                    should_brief = True
            if should_brief:
                upcoming = self.store.list_upcoming_todos(ref_date=current.date(), days=7)
                if upcoming or cfg.briefing_send_when_empty or force_briefing:
                    text = build_briefing_text(
                        upcoming,
                        ref_date=current.date(),
                        last_collect_ok_at=self.store.get_meta("last_collect_ok_at"),
                    )
                    try:
                        notifier.send_text(text)
                        if not force_briefing:
                            self.store.set_meta("last_briefing_date", today_iso)
                        res.briefing_sent = True
                    except TelegramError as exc:
                        logger.warning("정기 브리핑 발송 실패: %s", exc)

            # 4. 당일 마감 리마인더 (1일 1회)
            if cfg.enable_due_reminder:
                last_rem = self.store.get_meta("last_reminder_date")
                hm_rem = _parse_hhmm(cfg.reminder_time)
                if last_rem != today_iso and hm_rem and (current.hour, current.minute) >= hm_rem:
                    upcoming = self.store.list_upcoming_todos(ref_date=current.date(), days=1)
                    rem_text = build_due_reminder_text(upcoming, ref_date=current.date())
                    if rem_text:
                        try:
                            notifier.send_text(rem_text)
                            self.store.set_meta("last_reminder_date", today_iso)
                            res.reminder_sent = True
                        except TelegramError as exc:
                            logger.warning("마감 리마인더 발송 실패: %s", exc)
                    else:
                        self.store.set_meta("last_reminder_date", today_iso)

        status_msg = f"정상 · 마지막 확인 {current.strftime('%H:%M')}"
        if res.error:
            status_msg = f"주의 · {res.error[:40]}"
        self._emit_status(status_msg)
        return res

    def _bump_failure(self) -> int:
        cnt = int(self.store.get_meta("consecutive_failures", "0") or "0") + 1
        self.store.set_meta("consecutive_failures", str(cnt))
        return cnt

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="jjokjipsa-worker", daemon=True)
        self._thread.start()
        self._emit_status("실행 중")

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._emit_status("종료됨")

    def _loop(self) -> None:
        # 시작 직후 1회 즉시 점검
        if not self._paused:
            self.run_once()
            self._last_poll_ts = time.monotonic()

        while not self._stop_event.wait(timeout=max(0.5, float(self.config.wal_check_sec))):
            if self._paused:
                continue
            now_mono = time.monotonic()
            db_path = Path(self.config.db_path) if self.config.db_path else None
            wal_changed = False
            if db_path and db_path.is_file():
                sig = self._get_wal_signature(db_path)
                if sig is not None and sig != self._last_wal_sig:
                    self._last_wal_sig = sig
                    wal_changed = True
                    # 쿨메신저 쓰기 완료 대기 0.5초
                    if self._stop_event.wait(timeout=0.5):
                        break

            poll_due = (now_mono - self._last_poll_ts) >= max(10, int(self.config.poll_interval_sec))
            if wal_changed or poll_due:
                self.run_once()
                self._last_poll_ts = time.monotonic()

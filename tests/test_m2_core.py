"""M2 모듈(config, notify_telegram, service) 단위 테스트 (네트워크·실제 DB 무접촉)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import AppConfig, load_config, save_config
from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.notify_telegram import (
    TelegramError,
    TelegramNotifier,
    build_briefing_text,
    build_due_reminder_text,
)
from app.service import JjokjipsaService
from app.state import StateStore


def _make_fake_db(path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE tbl_recv (
            MessageKey INTEGER PRIMARY KEY AUTOINCREMENT,
            MessageBody TEXT,
            Sender TEXT,
            MessageType INTEGER,
            ReceiveDate DATE,
            FilePath TEXT,
            MessageText TEXT,
            Title TEXT,
            DeletedDate DATE
        )
        """
    )
    conn.executemany(
        """
        INSERT INTO tbl_recv
            (MessageKey, MessageBody, Sender, MessageType, ReceiveDate, FilePath, MessageText, Title, DeletedDate)
        VALUES (?, '', ?, ?, ?, '', ?, ?, NULL)
        """,
        rows,
    )
    conn.commit()
    conn.close()


class TestConfig(unittest.TestCase):
    def test_save_and_load_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "config.json"
            cfg = AppConfig(
                db_path=r"C:\fake\user.udb",
                enable_telegram_realtime=True,
                enable_telegram_briefing=True,
                enable_google_calendar=False,
                telegram_bot_token="123:ABC",
                telegram_chat_id="99999",
                privacy_mode="raw_full",
                mask_sender_name=False,
                setup_completed=True,
                security_policy_acked=True,
            )
            save_config(cfg, p)
            loaded = load_config(p)
            self.assertEqual(loaded.db_path, cfg.db_path)
            self.assertEqual(loaded.telegram_chat_id, "99999")
            self.assertEqual(loaded.privacy_mode, "raw_full")
            self.assertFalse(loaded.mask_sender_name)
            self.assertTrue(loaded.setup_completed)


class TestTelegramNotifier(unittest.TestCase):
    def test_bot_check_detect_chat_and_send(self) -> None:
        calls: list[tuple[str, dict[str, Any]]] = []

        def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
            calls.append((url, payload))
            if url.endswith("/getMe"):
                return {"ok": True, "result": {"username": "jjokjipsa_test_bot"}}
            if url.endswith("/getUpdates"):
                return {"ok": True, "result": [{"message": {"chat": {"id": 54321}}}]}
            if url.endswith("/sendMessage"):
                return {"ok": True, "result": {"message_id": 1}}
            return {"ok": False, "description": "unknown"}

        bot = TelegramNotifier("tok", "54321", http_post=fake_post)
        self.assertEqual(bot.check_bot(), "@jjokjipsa_test_bot")
        self.assertEqual(bot.detect_latest_chat_id(), "54321")
        self.assertEqual(bot.send_test_message(), 1)

        # 긴 메시지는 자동 분할 전송
        sent_chunks = bot.send_text("가나다라마\n" * 1200)
        self.assertGreaterEqual(sent_chunks, 2)

    def test_error_handling(self) -> None:
        bot = TelegramNotifier("", "123")
        with self.assertRaises(TelegramError):
            bot.send_text("hi")

    def test_briefing_and_reminder_text(self) -> None:
        today = date(2026, 12, 22)
        todos = [
            {"due_date": "2026-12-21", "due_time": None, "display_title": "지난 업무", "needs_check": 0},
            {"due_date": "2026-12-22", "due_time": "16:00", "display_title": "오늘 제출", "needs_check": 0},
            {"due_date": "2026-12-25", "due_time": None, "display_title": "주말 예정", "needs_check": 1},
            {"due_date": None, "due_time": None, "display_title": "기한 미상 건", "needs_check": 1},
        ]
        brief = build_briefing_text(todos, ref_date=today, last_collect_ok_at="2026-12-22T17:20:00")
        self.assertIn("임박 1건", brief)
        self.assertIn("경과 1건", brief)
        self.assertIn("시스템 정상", brief)

        empty_brief = build_briefing_text([], ref_date=today, last_collect_ok_at="2026-12-22T17:20:00")
        self.assertIn("예정 할 일이 없습니다", empty_brief)

        rem = build_due_reminder_text(todos, ref_date=today)
        self.assertIsNotNone(rem)
        self.assertIn("오늘 16:00 | 오늘 제출", rem or "")
        self.assertIsNone(build_due_reminder_text([], ref_date=today))


class TestServiceEngine(unittest.TestCase):
    def test_end_to_end_tick_realtime_briefing_reminder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "cool.udb"
            _make_fake_db(
                db_path,
                [
                    (100, "김교사(행정실)", 5, "2026/12/22 09:00:00 (화)", "오늘 16:00까지 명단 제출 바랍니다.", "명단 제출"),
                    (101, "이교사(교무기획부)", 5, "2026/12/22 09:10:00 (화)", "즐거운 하루 되세요.", "인사"),
                ],
            )
            store = StateStore(tmp_dir / "state.db")
            store.set_last_message_key(99)

            sent_messages: list[str] = []

            def fake_post(url: str, payload: dict[str, Any], timeout: float) -> dict[str, Any]:
                if url.endswith("/sendMessage"):
                    sent_messages.append(payload["text"])
                    return {"ok": True, "result": {"message_id": len(sent_messages)}}
                return {"ok": True, "result": {}}

            cfg = AppConfig(
                db_path=str(db_path),
                enable_telegram_realtime=True,
                enable_telegram_briefing=True,
                enable_due_reminder=True,
                telegram_bot_token="tok",
                telegram_chat_id="12345",
                telegram_realtime_filter="all",
                privacy_mode="raw_full",
                mask_sender_name=False,
                briefing_time="17:20",
                reminder_time="08:30",
            )
            svc = JjokjipsaService(
                cfg,
                store=store,
                notifier_factory=lambda c: TelegramNotifier(c.telegram_bot_token, c.telegram_chat_id, http_post=fake_post),
            )

            # 17:25 평일 실행 → 새 쪽지 2건 실시간 전송 + 리마인더 1건 + 일일 브리핑 1건
            r1 = svc.run_once(now=datetime(2026, 12, 22, 17, 25))
            self.assertEqual(r1.new_messages, 2)
            self.assertEqual(r1.new_todos, 1)
            self.assertEqual(r1.telegram_sent, 2)
            self.assertTrue(r1.briefing_sent)
            self.assertTrue(r1.reminder_sent)
            self.assertEqual(len(sent_messages), 4)

            # 같은 날 재실행 → 중복 전송 0건!
            r2 = svc.run_once(now=datetime(2026, 12, 22, 17, 30))
            self.assertEqual(r2.new_messages, 0)
            self.assertEqual(r2.telegram_sent, 0)
            self.assertFalse(r2.briefing_sent)
            self.assertFalse(r2.reminder_sent)
            self.assertEqual(len(sent_messages), 4)


if __name__ == "__main__":
    unittest.main()

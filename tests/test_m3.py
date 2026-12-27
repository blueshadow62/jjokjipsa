"""M3 모듈(Google Calendar 동기화 · 선택 AI 어댑터 · 서비스 통합) 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any, Optional

from app.ai_adapter import CloudAIAdapter
from app.config import AppConfig
from app.models import ExtractedTodo, RawMessage
from app.service import JjokjipsaService
from app.state import StateStore
from app.sync_google import GoogleAuthError, GoogleCalendarClient, sync_pending_todos


def _write_token(path: Path, *, expired: bool = False) -> None:
    tok = {
        "access_token": "old_tok" if expired else "valid_tok",
        "refresh_token": "ref_tok",
        "expires_at": int(time.time()) + (-100 if expired else 3600),
        "client_id": "cid",
        "client_secret": "csec",
    }
    path.write_text(json.dumps(tok), encoding="utf-8")


class TestGoogleCalendarSync(unittest.TestCase):
    def test_insert_409_update_and_cancel_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tok_path = tmp_dir / "google_token.json"
            _write_token(tok_path)
            store = StateStore(tmp_dir / "state.db")

            calls: list[tuple[str, str, Optional[dict]]] = []

            def fake_http(method: str, url: str, *, headers=None, body=None, timeout=12.0):
                payload = json.loads(body.decode("utf-8")) if body else None
                calls.append((method, url, payload))
                if method == "POST" and payload and payload.get("id", "").startswith("jj"):
                    # 첫 등록은 200, 두 번째 동일 ID(409 시뮬레이션)는 테스트에서 별도 처리
                    return 200, {"id": payload["id"]}
                if method == "PATCH":
                    return 200, {"id": "patched"}
                return 200, {"summary": "기본 캘린더"}

            client = GoogleCalendarClient(token_path=tok_path, http_request=fake_http)
            self.assertEqual(client.test_connection(), "기본 캘린더")

            # 1) 최초 할 일 저장 & 동기화
            m1 = RawMessage(1, "", datetime(2026, 12, 21, 9, 0), "홍(교무부)", "교무부", "평가계획 제출", "12/23까지", 5)
            t1 = ExtractedTodo(1, date(2026, 12, 23), "16:00", "12/23 16:00 제출", "제출", "제출", "평가계획 제출", 0.95)
            store.save_batch_and_advance_cursor([(m1, [t1], ["[제출] 교무부 업무 · 12/23 16:00 마감 (CM-1)"])], 1)

            synced, failed = sync_pending_todos(store, client, review_prefix=True)
            self.assertEqual((synced, failed), (1, 0))
            self.assertTrue(calls[-1][2]["summary"].startswith("[확인]"))

            # 2) [수정] 쪽지 (동일 부서 + 정규화 제목 1건 매칭 → events.patch)
            m2 = RawMessage(2, "", datetime(2026, 12, 22, 9, 0), "홍(교무부)", "교무부", "[기한연장] 평가계획 제출", "12/26까지", 5)
            t2 = ExtractedTodo(2, date(2026, 12, 26), None, "12/26 제출", "제출", "연장", "평가계획 제출", 0.95, update_kind="update")
            store.save_batch_and_advance_cursor([(m2, [t2], ["[제출] 교무부 업무 · 12/26 마감 (CM-2)"])], 2)

            synced, failed = sync_pending_todos(store, client, review_prefix=False)
            self.assertEqual((synced, failed), (1, 0))
            self.assertEqual(calls[-1][0], "PATCH")
            self.assertIn("[변경]", calls[-1][2]["summary"])

            # 3) [취소] 쪽지 (자동 삭제 금지 → [취소확인] PATCH)
            m3 = RawMessage(3, "", datetime(2026, 12, 23, 9, 0), "홍(교무부)", "교무부", "[취소] 평가계획 제출", "취소됨", 5)
            t3 = ExtractedTodo(3, None, None, "기한미상 제출", "제출", "취소", "평가계획 제출", 0.45, update_kind="cancel")
            store.save_batch_and_advance_cursor([(m3, [t3], ["[제출] 교무부 업무 (CM-3)"])], 3)

            synced, failed = sync_pending_todos(store, client)
            self.assertEqual((synced, failed), (1, 0))
            self.assertEqual(calls[-1][0], "PATCH")
            self.assertIn("[취소확인]", calls[-1][2]["summary"])

    def test_token_refresh_and_invalid_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / "google_token.json"
            _write_token(tok_path, expired=True)

            def fake_fail(method, url, *, headers=None, body=None, timeout=12.0):
                return 400, {"error": "invalid_grant"}

            client = GoogleCalendarClient(token_path=tok_path, http_request=fake_fail)
            with self.assertRaises(GoogleAuthError):
                client.test_connection()

    def test_409_marks_deleted_by_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            tok_path = tmp_dir / "google_token.json"
            _write_token(tok_path)
            store = StateStore(tmp_dir / "state.db")

            m1 = RawMessage(10, "", datetime(2026, 12, 21, 9, 0), "홍(교무부)", "교무부", "안내", "12/24까지 제출", 5)
            t1 = ExtractedTodo(10, date(2026, 12, 24), None, "12/24 제출", "제출", "제출", "안내", 0.9)
            store.save_batch_and_advance_cursor([(m1, [t1], ["[제출] 교무부 업무"])], 10)

            client = GoogleCalendarClient(
                token_path=tok_path,
                http_request=lambda m, u, **k: (409, {"error": {"message": "already exists"}}),
            )
            synced, failed = sync_pending_todos(store, client)
            self.assertEqual((synced, failed), (1, 0))
            # 다시 조회해도 pending 목록에 남지 않음(재생성 방지)
            self.assertEqual(store.list_pending_sync_todos(), [])


class TestCloudAIAdapter(unittest.TestCase):
    def test_ambiguous_only_skips_clear_rule_and_refines_ambiguous(self) -> None:
        invoked = []

        def fake_post(url: str, headers: dict, payload: dict, timeout: float) -> dict[str, Any]:
            invoked.append(url)
            content = json.dumps(
                [{"due_date": "2026-12-26", "due_time": "15:00", "task_type": "제출", "summary": "방학계획 제출", "needs_check": False}]
            )
            if "openai.com" in url:
                return {"choices": [{"message": {"content": content}}]}
            if "googleapis.com" in url:
                return {"candidates": [{"content": {"parts": [{"text": content}]}}]}
            return {"content": [{"text": content}]}

        msg = RawMessage(1, "", datetime(2026, 12, 21, 9, 0), "김(연구부)", "연구부", "방학계획", "조속히 제출", 5)
        clear_todo = ExtractedTodo(1, date(2026, 12, 24), "16:00", "12/24 16:00 제출", "제출", "제출", "방학계획", 0.95, needs_check=False)
        ambig_todo = ExtractedTodo(1, None, None, "기한미상 제출", "제출", "제출", "방학계획", 0.45, needs_check=True)

        for provider in ("openai", "gemini", "claude"):
            invoked.clear()
            adapter = CloudAIAdapter(provider, "fake-key", mode="ambiguous_only", http_post=fake_post)
            # 명확한 규칙 결과는 AI 호출 안 함
            self.assertEqual(adapter.refine(msg, [clear_todo]), [clear_todo])
            self.assertEqual(len(invoked), 0)
            # 모호한 규칙 결과는 AI가 보정
            refined = adapter.refine(msg, [ambig_todo])
            self.assertEqual(len(invoked), 1)
            self.assertEqual(refined[0].due_date, date(2026, 12, 26))
            self.assertEqual(refined[0].due_time, "15:00")
            self.assertIn("연결 정상", adapter.test_connection())

    def test_sensitive_message_never_sent_to_ai(self) -> None:
        called = []

        def fake_post(url, headers, payload, timeout):
            called.append(url)
            return {"choices": [{"message": {"content": "[]"}}]}

        msg = RawMessage(2, "", datetime(2026, 12, 21, 9, 0), "이(생활부)", "생활부", "학교폭력 사안 보고", "조속히 제출", 5)
        todo = ExtractedTodo(2, None, None, "기한미상 보고", "보고", "보고", "학교폭력 사안 보고", 0.45, needs_check=True)
        adapter = CloudAIAdapter("openai", "fake-key", mode="all", http_post=fake_post)
        res = adapter.refine(msg, [todo])
        self.assertEqual(res, [todo])
        self.assertEqual(called, [])


class TestM3ServiceIntegration(unittest.TestCase):
    def test_service_syncs_calendar_and_uses_ai(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            db_path = tmp_dir / "cool.udb"
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE tbl_recv (MessageKey INTEGER PRIMARY KEY, MessageBody TEXT, Sender TEXT, "
                "MessageType INTEGER, ReceiveDate DATE, FilePath TEXT, MessageText TEXT, Title TEXT, DeletedDate DATE)"
            )
            conn.execute(
                "INSERT INTO tbl_recv VALUES (10, '', '김(연구부)', 5, '2026/12/21 09:00:00 (월)', '', '12/24까지 제출 바랍니다.', '계획 제출', NULL)"
            )
            conn.commit()
            conn.close()

            tok_path = tmp_dir / "google_token.json"
            _write_token(tok_path)
            store = StateStore(tmp_dir / "state.db")
            store.set_last_message_key(9)

            posted = []

            def fake_cal_http(method, url, *, headers=None, body=None, timeout=12.0):
                posted.append((method, url))
                return 200, {"id": "ok"}

            cfg = AppConfig(
                db_path=str(db_path),
                enable_telegram_realtime=False,
                enable_telegram_briefing=False,
                enable_google_calendar=True,
                calendar_review_prefix=True,
            )
            svc = JjokjipsaService(
                cfg,
                store=store,
                calendar_factory=lambda c: GoogleCalendarClient(token_path=tok_path, http_request=fake_cal_http),
            )
            r = svc.run_once(now=datetime(2026, 12, 21, 10, 0))
            self.assertEqual(r.new_todos, 1)
            self.assertEqual(r.calendar_synced, 1)
            self.assertEqual(len(posted), 1)

    def test_custom_calendar_id_list_and_move(self) -> None:
        from app.sync_google import GoogleCalendarError, move_synced_todos

        with tempfile.TemporaryDirectory() as td:
            tmp_dir = Path(td)
            tok_path = tmp_dir / "google_token.json"
            _write_token(tok_path)
            store = StateStore(tmp_dir / "state.db")

            # Seed one synced todo
            msg = RawMessage(50, "", datetime(2026, 12, 21, 9, 0), "김(연구부)", "연구부", "업무계획", "12/24까지 제출", 5)
            todo = ExtractedTodo(50, date(2026, 12, 24), None, "12/24", "제출", "제출", "업무계획", 0.9)
            store.save_batch_and_advance_cursor([(msg, [todo], ["[연구부] 업무계획"])], 50)
            ev_id = store.list_pending_sync_todos()[0]["event_id"]
            store.update_sync_status(ev_id, "synced")

            calls = []
            dest_id = "school123@group.calendar.google.com"

            def fake_http(method, url, *, headers=None, body=None, timeout=12.0):
                calls.append((method, url))
                if "calendarList" in url:
                    return 200, {
                        "items": [
                            {"id": dest_id, "summary": "학교 업무계획", "primary": False},
                            {"id": "user@gmail.com", "summary": "내 캘린더", "primary": True},
                        ]
                    }
                if "/move?" in url:
                    return 200, {"id": ev_id}
                return 200, {"summary": "학교 업무계획"}

            client = GoogleCalendarClient(token_path=tok_path, calendar_id=dest_id, http_request=fake_http)
            self.assertEqual(client.test_connection(), "학교 업무계획")
            self.assertIn("school123%40group.calendar.google.com/events", calls[-1][1])

            cals = client.list_calendars()
            self.assertEqual([c["summary"] for c in cals], ["내 캘린더", "학교 업무계획"])

            moved, skipped, failed = move_synced_todos(store, client, dest_id)
            self.assertEqual((moved, skipped, failed), (1, 0, 0))
            self.assertIn(f"/calendars/primary/events/{ev_id}/move?destination=school123%40group.calendar.google.com", calls[-1][1])

            # 403 on calendarList gives clear Korean guidance
            client403 = GoogleCalendarClient(
                token_path=tok_path, http_request=lambda m, u, **k: (403, {"error": {"message": "forbidden"}})
            )
            with self.assertRaisesRegex(GoogleCalendarError, "목록 읽기 권한"):
                client403.list_calendars()


if __name__ == "__main__":
    unittest.main()

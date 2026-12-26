"""discovery, collect, state, privacy 단위 테스트 (100% 합성 데이터)."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from app.collect import (
    SchemaChangedError,
    compute_bootstrap_cursor,
    extract_sender_dept,
    fetch_messages_by_date_range,
    fetch_new_messages,
    parse_receive_date,
)
from app.discovery import check_db_compatibility, find_coolmsg_dbs
from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.privacy import (
    contains_sensitive_keyword,
    format_telegram_realtime,
    format_todo_title,
    sanitize_text,
    split_telegram_chunks,
)
from app.state import StateStore, make_deterministic_event_id


def _create_fake_coolmsg_db(path: Path, rows: list[tuple]) -> None:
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
        VALUES (?, '', ?, ?, ?, '', ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()


class TestDiscoveryAndCollect(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "tester.udb"
        _create_fake_coolmsg_db(
            self.db_path,
            [
                (10, "홍교사(교무기획부)", 5, "2026/12/20 09:00:00 (일)", "내일까지 제출", "평가계획 제출", None),
                (11, "김교사(연구부)", 0, "2026/12/21 10:30:15 (Mon)", "삭제된 쪽지", "삭제됨", "2026/12/21 11:00:00"),
                (12, "박교사(행정실)", 5, "2026/12/22 14:00:00 (화)", "12/24까지 회신", "예산안 회신", ""),
            ],
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_compatibility_and_discovery(self) -> None:
        info = check_db_compatibility(self.db_path)
        self.assertTrue(info.compatible)
        self.assertEqual(info.row_count, 3)

        found = find_coolmsg_dbs(extra_dirs=[Path(self.tmpdir.name)])
        self.assertTrue(any(f.path == self.db_path.resolve() and f.compatible for f in found))

    def test_parse_receive_date_and_dept(self) -> None:
        self.assertEqual(parse_receive_date("2026/12/17 16:22:34 (목)"), datetime(2026, 12, 17, 16, 22, 34))
        self.assertEqual(parse_receive_date("2026/12/21 10:30:15 (Mon)"), datetime(2026, 12, 21, 10, 30, 15))
        self.assertEqual(extract_sender_dept("홍길동(교무기획부)"), "교무기획부")
        self.assertEqual(extract_sender_dept("홍길동(홍길동)", title="[교육연구부] 안내"), "교육연구부")
        self.assertEqual(extract_sender_dept("홍길동(홍길동)", title="행정실에서 알려드립니다"), "행정실")
        self.assertEqual(extract_sender_dept("홍길동(홍길동)", title="일반 인사"), "미지정")
        self.assertEqual(extract_sender_dept("홍길동"), "미지정")

    def test_fetch_new_skips_deleted_and_detects_rotation(self) -> None:
        msgs, cursor, rotated = fetch_new_messages(self.db_path, last_message_key=9)
        self.assertFalse(rotated)
        self.assertEqual(cursor, 12)
        self.assertEqual([m.message_key for m in msgs], [10, 12])  # key 11은 DeletedDate 있어 제외

        # DB 회전 시뮬레이션: 기존 커서가 현재 MAX(12)보다 큰 경우
        msgs2, cursor2, rotated2 = fetch_new_messages(self.db_path, last_message_key=9999)
        self.assertTrue(rotated2)
        self.assertEqual(cursor2, 12)

    def test_fetch_by_date_range(self) -> None:
        msgs = fetch_messages_by_date_range(self.db_path, date(2026, 12, 20), date(2026, 12, 22))
        self.assertEqual([m.message_key for m in msgs], [10, 12])

    def test_schema_guard(self) -> None:
        bad_db = Path(self.tmpdir.name) / "bad.udb"
        conn = sqlite3.connect(bad_db)
        conn.execute("CREATE TABLE tbl_recv (MessageKey INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        with self.assertRaises(SchemaChangedError):
            compute_bootstrap_cursor(bad_db)


class TestStateStore(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.store = StateStore(Path(self.tmpdir.name) / "state.db")

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_deterministic_event_id_format(self) -> None:
        eid1 = make_deterministic_event_id(100, date(2026, 12, 24), "12월 24일 16:00까지")
        eid2 = make_deterministic_event_id(100, date(2026, 12, 24), "  12월 24일   16:00까지 ")
        self.assertEqual(eid1, eid2)
        self.assertTrue(5 <= len(eid1) <= 1024)
        self.assertRegex(eid1, r"^[0-9a-v]+$")

    def test_transactional_save_1_to_n_and_idempotency(self) -> None:
        msg = RawMessage(
            message_key=50,
            receive_date_raw="2026/12/21 09:00:00 (월)",
            receive_dt=datetime(2026, 12, 21, 9, 0, 0),
            sender="김교사(연구부)",
            sender_dept="연구부",
            title="연수 신청 및 결과 보고",
            message_text="12/23까지 신청, 12/28까지 결과 보고",
            message_type=5,
        )
        t1 = ExtractedTodo(50, date(2026, 12, 23), "16:00", "12/23 16:00", "신청", "신청", "연수 신청 및 결과 보고", 0.9)
        t2 = ExtractedTodo(50, date(2026, 12, 28), None, "12/28", "보고", "보고", "연수 신청 및 결과 보고", 0.9)

        added = self.store.save_batch_and_advance_cursor([(msg, [t1, t2], ["일정1", "일정2"])], new_cursor=50)
        self.assertEqual(added, 2)
        self.assertEqual(self.store.get_last_message_key(), 50)

        # 동일 배치 재저장 시 중복 0건 (멱등성)
        added_again = self.store.save_batch_and_advance_cursor([(msg, [t1, t2], ["일정1", "일정2"])], new_cursor=50)
        self.assertEqual(added_again, 0)
        self.assertEqual(len(self.store.list_pending_sync_todos()), 2)

        # 14일 내 수정/취소 매칭 조회
        matches = self.store.find_matching_todos(
            "연구부", "연수 신청 및 결과 보고", reference_dt=datetime(2026, 12, 25, 10, 0)
        )
        self.assertEqual(len(matches), 2)


class TestPrivacy(unittest.TestCase):
    def test_sanitize_masks_pii(self) -> None:
        cfg = PrivacyConfig(mode="masked")
        raw = "3-2 홍길동 학생 연락처 010-1234-5678 / test@school.kr / 990101-1234567"
        masked = sanitize_text(raw, cfg, max_len=200)
        self.assertNotIn("홍길동", masked)
        self.assertNotIn("010-1234-5678", masked)
        self.assertNotIn("test@school.kr", masked)
        self.assertNotIn("990101-1234567", masked)
        self.assertIn("○○○", masked)

    def test_iso_date_not_masked_as_class_name(self) -> None:
        cfg = PrivacyConfig(mode="masked")
        self.assertEqual(sanitize_text("2026-12-18까지 제출", cfg, max_len=200), "2026-12-18까지 제출")
        self.assertEqual(sanitize_text("김철수 학생의 출결 안내", cfg, max_len=200), "○○○ 학생의 출결 안내")

    def test_sensitive_keyword_downgrades_even_in_raw_full(self) -> None:
        cfg = PrivacyConfig(mode="raw_full", auto_downgrade_sensitive=True)
        msg = RawMessage(
            message_key=77,
            receive_date_raw="2026/12/21 10:00:00 (월)",
            receive_dt=datetime(2026, 12, 21, 10, 0),
            sender="이교사(생활지도부)",
            sender_dept="생활지도부",
            title="학교폭력 사안 조사 협조",
            message_text="상세 내용...",
            message_type=5,
        )
        self.assertIsNotNone(contains_sensitive_keyword(msg.title, cfg))
        chunks = format_telegram_realtime(msg, [], cfg)
        self.assertEqual(len(chunks), 1)
        self.assertIn("민감 쪽지 도착", chunks[0])
        self.assertNotIn("상세 내용", chunks[0])

    def test_structured_only_vs_raw_full(self) -> None:
        msg = RawMessage(
            message_key=88,
            receive_date_raw="2026/12/21 10:00:00 (월)",
            receive_dt=datetime(2026, 12, 21, 10, 0),
            sender="박교사(교무기획부)",
            sender_dept="교무기획부",
            title="겨울방학 계획서 제출 안내",
            message_text="12/24 16:00까지 제출 바랍니다.",
            message_type=5,
        )
        todo = ExtractedTodo(88, date(2026, 12, 24), "16:00", "12/24 16:00", "제출", "제출", "겨울방학 계획서 제출 안내", 0.95)

        title_struct = format_todo_title(msg, todo, PrivacyConfig(mode="structured_only"))
        self.assertIn("교무기획부 업무", title_struct)
        self.assertNotIn("박교사", title_struct)
        self.assertNotIn("겨울방학", title_struct)

        title_with_name = format_todo_title(msg, todo, PrivacyConfig(mode="structured_only", mask_sender_name=False))
        self.assertIn("박교사(교무기획부)", title_with_name)

        chunks_raw = format_telegram_realtime(msg, [todo], PrivacyConfig(mode="raw_full", mask_sender_name=False))
        self.assertIn("12/24 16:00까지 제출 바랍니다.", chunks_raw[0])
        self.assertIn("박교사(교무기획부)", chunks_raw[0])

    def test_telegram_chunk_split(self) -> None:
        long_text = ("가나다라마바사아자차\n" * 500)
        chunks = split_telegram_chunks(long_text, max_chars=1000)
        self.assertGreater(len(chunks), 4)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))


if __name__ == "__main__":
    unittest.main()

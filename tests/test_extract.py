"""기한 추출 엔진 단위 테스트 (100% 합성 문장)."""

from __future__ import annotations

import sys
import time
import unittest
from datetime import date, datetime
from pathlib import Path

# 어느 폴더에서 실행해도 app 패키지를 찾게 한다.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.dry_run import mask_snippet, render_report, resolve_range  # noqa: E402
from app.extract import detect_update_kind, extract_todos, normalize_title  # noqa: E402
from app.models import RawMessage  # noqa: E402

WED = datetime(2026, 12, 16, 9, 0)  # 수요일


def make(text: str, title: str = "업무 안내", dt: datetime | None = WED, key: int = 1) -> RawMessage:
    return RawMessage(key, "", dt, "가상교사(가상부)", "가상부", title, text, 5)


def dues(text: str, **kw) -> list[tuple]:
    return [(t.due_date, t.due_time, t.task_type) for t in extract_todos(make(text, **kw))]


class TestTitle(unittest.TestCase):
    def test_normalize(self) -> None:
        cases = {
            "[수정] 평가계획   제출": "평가계획 제출",
            "[긴급][재안내] RE: FW: 평가계획 제출": "평가계획 제출",
            "[기한연장] 평가계획 제출": "평가계획 제출",
            "[기한 연장 안내] 평가계획 제출": "평가계획 제출",
            "(취소) 평가계획 제출": "평가계획 제출",
            "【필독】 평가계획 제출 (수정)": "평가계획 제출",
            "[연구부] 평가계획 제출": "[연구부] 평가계획 제출",
            "[긴급]": "[긴급]",
            "": "",
        }
        for src, want in cases.items():
            with self.subTest(src):
                self.assertEqual(normalize_title(src), want)

    def test_update_kind(self) -> None:
        cases = [
            ("[수정] 평가계획 제출", "", "update"),
            ("[기한연장] 평가계획 제출", "", "update"),
            ("평가계획 제출 기한 변경", "", "update"),
            ("[취소] 물품 조사", "", "cancel"),
            ("물품 조사", "어제 요청드린 제출 건은 취소되었습니다.", "cancel"),
            ("물품 조사", "제출 기한이 12/18까지로 연장되었습니다.", "update"),
            ("시간표 변경 안내", "", "none"),
            ("학생부 수정 방법", "", "none"),
            ("연수 취소 신청 안내", "", "none"),
            ("평가계획 제출", "12/18까지 제출 바랍니다.", "none"),
        ]
        for title, text, want in cases:
            with self.subTest(title=title, text=text):
                self.assertEqual(detect_update_kind(title, text), want)

    def test_kind_reaches_todo(self) -> None:
        for title, want in (("[기한연장] 명단 제출", "update"), ("[취소] 명단 제출", "cancel")):
            todo = extract_todos(make("12/18(금)까지 제출", title=title))[0]
            self.assertEqual((todo.update_kind, todo.normalized_title), (want, "명단 제출"))

    def test_cancel_without_date_keeps_candidate(self) -> None:
        todos = extract_todos(make("해당 업무는 진행하지 않습니다.", title="[취소] 명단 제출"))
        self.assertEqual([(t.due_date, t.update_kind) for t in todos], [(None, "cancel")])


class TestDates(unittest.TestCase):
    def assertDue(self, text: str, want: date, **kw) -> None:
        with self.subTest(text):
            self.assertEqual([d[0] for d in dues(text, **kw)], [want])

    def test_relative(self) -> None:
        self.assertDue("오늘까지 제출 바랍니다.", date(2026, 12, 16))
        self.assertDue("내일까지 제출 바랍니다.", date(2026, 12, 17))
        self.assertDue("모레까지 제출 바랍니다.", date(2026, 12, 18))
        self.assertDue("내일 모레까지 제출 바랍니다.", date(2026, 12, 18))
        self.assertDue("금주 금요일까지 회신 바랍니다.", date(2026, 12, 18))
        self.assertDue("이번 주 목요일까지 회신 바랍니다.", date(2026, 12, 17))
        self.assertDue("다음 주 화요일까지 회신 바랍니다.", date(2026, 12, 22))
        self.assertDue("차주 월요일까지 회신 바랍니다.", date(2026, 12, 21))
        self.assertDue("금요일까지 회신 바랍니다.", date(2026, 12, 18))

    def test_relative_from_sunday(self) -> None:
        sunday = datetime(2026, 12, 20, 9, 0)
        self.assertDue("다음 주 월요일까지 제출", date(2026, 12, 21), dt=sunday)

    def test_notation(self) -> None:
        for s in ("2026-12-24", "2026.12.24.", "2026. 12. 24.(목)", "2026/12/24", "2026년 12월 24일(목)",
                  "'26.12.24.", "12/24", "12/24(목)", "12.24.(목)", "12. 24.", "12.24", "12월 24일 목요일",
                  "24일(목)", "12-24(목)", "１２／２４", "1. 12. 24.(목)"):
            self.assertDue(f"{s}까지 제출 바랍니다.", date(2026, 12, 24))

    def test_year_rollover(self) -> None:
        self.assertDue("1/8까지 제출 바랍니다.", date(2027, 1, 8))
        self.assertDue("1월 8일(금)까지 제출 바랍니다.", date(2027, 1, 8))

    def test_recent_past_and_older_past(self) -> None:
        past = extract_todos(make("12/10까지 제출 바랍니다."))[0]
        self.assertEqual((past.due_date, past.needs_check), (date(2026, 12, 10), True))
        older = extract_todos(make("12/8까지 제출 바랍니다."))[0]
        self.assertEqual((older.due_date, older.needs_check), (date(2027, 12, 8), True))
        january = extract_todos(make("12/30까지 제출 바랍니다.", dt=datetime(2027, 1, 2, 9)))[0]
        self.assertEqual(january.due_date, date(2026, 12, 30))

    def test_weekday_mismatch(self) -> None:
        self.assertFalse(extract_todos(make("12/24(목)까지 제출"))[0].needs_check)
        self.assertTrue(extract_todos(make("12/24(금)까지 제출"))[0].needs_check)
        self.assertTrue(extract_todos(make("12월 24일 금요일까지 제출"))[0].needs_check)

    def test_relative_with_explicit(self) -> None:
        ok = extract_todos(make("내일(12/17)까지 제출"))
        self.assertEqual([(t.due_date, t.needs_check) for t in ok], [(date(2026, 12, 17), False)])
        bad = extract_todos(make("내일(12/18)까지 제출"))
        self.assertEqual([(t.due_date, t.needs_check) for t in bad], [(date(2026, 12, 18), True)])

    def test_week_without_weekday_needs_check(self) -> None:
        todo = extract_todos(make("이번 주까지 제출 바랍니다."))[0]
        self.assertEqual((todo.due_date, todo.needs_check), (date(2026, 12, 18), True))

    def test_range_uses_end(self) -> None:
        self.assertDue("신청 기간: 12/17(목)~12/22(화)", date(2026, 12, 22))
        self.assertDue("신청 기간: 12/17~22", date(2026, 12, 22))
        self.assertDue("12/17부터 12/22까지 신청 바랍니다.", date(2026, 12, 22))

    def test_not_a_date(self) -> None:
        for s in ("안내일정을 확인하고 제출 바랍니다.", "평균 3.5점 이상 제출", "1/2 이상 제출",
                  "https://example.com/2026/12/24 에서 제출", "계획서_12.24.hwp 제출", "13/45까지 제출 완료"):
            with self.subTest(s):
                self.assertFalse([t for t in extract_todos(make(s)) if t.due_date])

    def test_missing_receive_dt_uses_today(self) -> None:
        self.assertEqual(dues("오늘까지 제출", dt=None)[0][0], date.today())


class TestTime(unittest.TestCase):
    def test_time(self) -> None:
        cases = {
            "16:00까지": "16:00", "오후 4시까지": "16:00", "15시 30분까지": "15:30", "정오까지": "12:00",
            "오전 10시까지": "10:00", "4시까지": "16:00", "4시 반까지": "16:30", "오후 12시까지": "12:00",
            "09:00까지": "09:00", "24:00까지": "23:59", "까지(16:00)": "16:00", "까지": None,
        }
        for src, want in cases.items():
            with self.subTest(src):
                self.assertEqual(dues(f"12/24(목) {src} 제출 바랍니다.")[0][1], want)

    def test_unrelated_time_ignored(self) -> None:
        self.assertEqual(dues("12/24까지 제출하시고 문의는 14시 이후 부탁드립니다.")[0][1], None)
        self.assertEqual(dues("12/24까지 2시간 분량 자료 제출")[0][1], None)


class TestMultiple(unittest.TestCase):
    def test_separate_sentences(self) -> None:
        self.assertEqual(
            dues("12/18(금)까지 연수를 신청해 주세요.\n12/28(월) 16:00까지 결과를 제출해 주세요."),
            [(date(2026, 12, 18), None, "신청"), (date(2026, 12, 28), "16:00", "제출")],
        )

    def test_one_sentence(self) -> None:
        want = [(date(2026, 12, 18), None, "신청"), (date(2026, 12, 28), None, "보고")]
        for s in ("12/18까지 신청, 12/28까지 결과 보고", "12/18까지 신청, 결과 보고는 12/28까지", "신청 12/18, 보고 12/28"):
            with self.subTest(s):
                self.assertEqual(dues(s), want)

    def test_shared_action(self) -> None:
        want = [(date(2026, 12, 18), None, "제출"), (date(2026, 12, 21), None, "제출")]
        for s in ("제출: 1학년 12/18, 2학년 12/21", "1학년은 12/18까지, 2학년은 12/21까지 제출 바랍니다."):
            with self.subTest(s):
                self.assertEqual(dues(s), want)

    def test_duplicates_merge(self) -> None:
        got = dues("12/18(금) 16:00까지 제출 바랍니다.\n다시 안내: 12월 18일까지 제출", title="명단 제출(~12/18)")
        self.assertEqual(got, [(date(2026, 12, 18), "16:00", "제출")])

    def test_same_day_different_tasks_have_distinct_phrases(self) -> None:
        todos = extract_todos(make("12/18까지 연수 신청 바랍니다.\n12/18까지 나이스 입력 바랍니다."))
        self.assertEqual(len({t.due_phrase for t in todos}), 2)


class TestContext(unittest.TestCase):
    def test_event_vs_deadline(self) -> None:
        self.assertEqual(
            dues("12/22(화) 14시 협의회가 있습니다. 참석 여부를 12/18(금)까지 회신 바랍니다."),
            [(date(2026, 12, 18), None, "회신")],
        )
        self.assertEqual(
            dues("12/22(화) 협의회 자료를 12/18(금)까지 제출 바랍니다."),
            [(date(2026, 12, 18), None, "제출")],
        )

    def test_event_only(self) -> None:
        for s in ("12/22(화) 14:00 시청각실에서 연수를 실시합니다.", "기말고사: 12/21~12/23", "전시회는 12/23까지 운영합니다."):
            with self.subTest(s):
                self.assertEqual(dues(s), [])

    def test_attendance_request(self) -> None:
        self.assertEqual(
            dues("12/22(화) 14:00 협의회에 참석해 주시기 바랍니다."), [(date(2026, 12, 22), "14:00", "참석")]
        )

    def test_negation(self) -> None:
        for s in ("12/18까지 제출하지 않으셔도 됩니다.", "12/18까지 회신 불필요", "12/18까지 제출: 해당 없음",
                  "12/18까지 신청하실 필요가 없습니다.", "12/18 제출 건 안내 완료"):
            with self.subTest(s):
                self.assertEqual(dues(s), [])

    def test_negation_exception_keeps_todo(self) -> None:
        for s in ("12/18까지 제출 바라며, 해당 없는 반은 제출하지 않으셔도 됩니다.",
                  "해당 사항이 없어도 '해당 없음'으로 12/18까지 회신 바랍니다."):
            with self.subTest(s):
                self.assertEqual([d[0] for d in dues(s)], [date(2026, 12, 18)])

    def test_reference_only_lowers_confidence(self) -> None:
        plain = extract_todos(make("12/18까지 제출 바랍니다."))[0]
        ref = extract_todos(make("12/18까지 제출 바랍니다.\n타 부서는 참고만 하세요."))[0]
        self.assertLess(ref.confidence, plain.confidence - 0.2)

    def test_completed_action(self) -> None:
        self.assertEqual(dues("12/15에 제출한 자료를 공유합니다."), [])

    def test_quoted_reply_ignored(self) -> None:
        reply = "네 알겠습니다!\n홍길동님이 보낸글 >>2026/12/16 09:00:00 (수)\n12/18까지 명단 제출 바랍니다."
        self.assertEqual(dues(reply, title="네 알겠습니다! 홍길동님이 보낸글 >>2026/12/16"), [])

    def test_dot_date_with_il_suffix(self) -> None:
        self.assertEqual(dues("안건명 제출(마감): 12.18일 11시"), [(date(2026, 12, 18), "11:00", "제출")])

    def test_non_todo_narrative_and_period_filtered(self) -> None:
        for s in (
            "12월 7일부터 12월 31일까지 시간표가 변동되었습니다.",
            "평가 기간 차단: 12. 20.(일) ~ 12. 22.(화) 13:00까지",
            "저희는 운영비 오늘 결재 다 되어서 주문 들어갔습니다.",
            "가집계 공유는 오늘로 마감하겠습니다.",
            "제출내용: 11월 1일~12월 20일까지 출결 통계표 제출",
        ):
            with self.subTest(s):
                self.assertEqual(dues(s), [])

    def test_changed_deadline_uses_new_date(self) -> None:
        for s in ("제출 기한: 12/17 → 12/21", "제출 기한이 12/17에서 12/21로 연장되었습니다.",
                  "당초 12/17까지였던 제출 기한을 12/21까지로 연장합니다."):
            with self.subTest(s):
                self.assertEqual([d[0] for d in dues(s)], [date(2026, 12, 21)])

    def test_label_on_previous_line(self) -> None:
        self.assertEqual(dues("제출 기한\n2026.12.18.(금) 16:00"), [(date(2026, 12, 18), "16:00", "제출")])

    def test_task_types(self) -> None:
        for s, want in (("작성하여 제출", "제출"), ("나이스 입력", "입력"), ("설문 응답", "회신"), ("결재 상신", "결재")):
            with self.subTest(s):
                self.assertEqual(dues(f"12/18까지 {s} 바랍니다.")[0][2], want)

    def test_undated(self) -> None:
        todos = extract_todos(make("조속히 제출 바랍니다."))
        self.assertEqual([(t.due_date, t.needs_check, t.task_type) for t in todos], [(None, True, "제출")])
        self.assertLess(todos[0].confidence, 0.5)
        self.assertEqual(dues("오늘도 수고 많으셨습니다."), [])
        self.assertEqual(dues("지금까지 협조해 주셔서 감사합니다."), [])


class TestLongInput(unittest.TestCase):
    def test_long_text_without_spaces_is_fast(self) -> None:
        for s in ("가" * 30000, "12:" * 10000, "(시분" * 8000, "[수정" * 3000):
            with self.subTest(s[:5]):
                started = time.perf_counter()
                extract_todos(make(s, title=s[:3000]))
                self.assertLess(time.perf_counter() - started, 3.0)


class TestAdapter(unittest.TestCase):
    def test_adapter_and_fallback(self) -> None:
        class Empty:
            def refine(self, msg, rule_todos):
                return []

        class Broken:
            def refine(self, msg, rule_todos):
                rule_todos.clear()
                raise RuntimeError("합성 오류")

        msg = make("12/18까지 제출")
        self.assertEqual(extract_todos(msg, Empty()), [])
        with self.assertLogs("app.extract", "WARNING"):
            self.assertEqual(len(extract_todos(msg, Broken())), 1)


class TestDryRun(unittest.TestCase):
    def test_range(self) -> None:
        today = date(2026, 12, 25)
        self.assertEqual(resolve_range(30, None, None, today), (date(2026, 11, 26), today))
        self.assertEqual(
            resolve_range(30, date(2026, 11, 1), None, today), (date(2026, 11, 1), date(2026, 11, 30))
        )
        with self.assertRaises(ValueError):
            resolve_range(30, date(2026, 12, 2), date(2026, 12, 1), today)

    def test_report_is_masked_escaped_and_offline(self) -> None:
        secret = "본문끝표식"
        msgs = [
            make("12/18까지 제출 바랍니다. 문의 010-0000-1234\n" + "가나다 " * 80 + secret,
                 title="<script>x</script> 명단 제출", key=1),
            make("즐거운 하루 되세요. " + "라마바 " * 80 + secret, title="인사", key=2),
        ]
        html = render_report(msgs, date(2026, 12, 1), date(2026, 12, 30), seed=1)
        for leaked in (secret, "010-0000-1234", "<script>x", "가상교사", "http://", "https://"):
            self.assertNotIn(leaked, html)
        self.assertIn('name="t0"', html)
        self.assertIn('name="m0"', html)

    def test_iso_date_survives_masking(self) -> None:
        self.assertEqual(mask_snippet("2026-12-18까지 제출", 80), "2026.12.18까지 제출")

    def test_sample_is_limited_to_30(self) -> None:
        msgs = [make("인사드립니다.", key=i) for i in range(50)]
        html = render_report(msgs, date(2026, 12, 1), date(2026, 12, 30), seed=1)
        self.assertEqual(html.count('data-kind="miss"'), 30)


if __name__ == "__main__":
    unittest.main()

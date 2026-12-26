"""규칙 기반 한국어 기한 추출 엔진 (표준 라이브러리만 사용, 외부 전송 없음).

처리 순서: 문장 나누기 → 날짜 찾기 → 날짜별 점수 계산 → 같은 업무 병합 → (선택) AI 보정
"""

from __future__ import annotations

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Optional, Protocol

from app.models import ExtractedTodo, RawMessage, UpdateKind

logger = logging.getLogger(__name__)

ACCEPT_THRESHOLD = 0.5
PAST_GRACE_DAYS = 7
FAR_FUTURE_DAYS = 180

_WEEKDAYS = "월화수목금토일"


class AIAdapter(Protocol):
    """선택 AI 보정기. 규칙 결과를 받아 고친 목록을 돌려준다."""

    def refine(self, msg: RawMessage, rule_todos: list[ExtractedTodo]) -> list[ExtractedTodo]: ...


# ---------------------------------------------------------------------------
# 제목 정규화 · 수정/취소 감지
# ---------------------------------------------------------------------------

_TAG = (
    r"(?:(?:제출\s*)?(?:기한|마감|일정|기간|날짜|일시)?\s*"
    r"(?:재\s*수정|수정|정정|변경|연장|연기|취소|재\s*안내|재\s*공지|재\s*알림|재\s*전송|재\s*발송|재\s*송부"
    r"|긴급|필독|중요|안내|공지|알림|협조|독촉|최종|마감\s*임박|\d차)"
    r"\s*(?:안내|공지|알림|요청|본)?)"
)
_TAGS = rf"{_TAG}(?:[\s/·,&+]*{_TAG})*"
_LEADING_TAG_RE = re.compile(
    rf"^\s*(?:[\[(【<〈《「]\s*{_TAGS}\s*[!★]*\s*[\])】>〉》」]"
    r"|(?:RE|FWD?|답장|전달)\s*(?:\[\d+\])?\s*[:：]"
    r"|(?:재\s*수정|수정|정정|취소|긴급|필독|중요|재\s*안내|기한\s*연장)\s*[!:：)\]]+"
    r"|[★☆!※■□▶●◆◇]+)\s*",
    re.IGNORECASE,
)
_TRAILING_TAG_RE = re.compile(rf"\s*[\[(【]\s*{_TAGS}\s*[\])】]\s*$")


def normalize_title(title: str) -> str:
    """[수정]·[재안내]·RE: 같은 머리말을 걷어 내 같은 업무의 제목을 맞춘다."""
    original = re.sub(r"\s+", " ", title or "").strip()
    s = original
    while True:
        stripped = _TRAILING_TAG_RE.sub("", _LEADING_TAG_RE.sub("", s)).strip()
        if stripped == s:
            break
        s = stripped
    # 머리말뿐인 제목은 빈 문자열끼리 같은 업무로 묶이지 않도록 원래 값을 쓴다.
    return s or original


_TITLE_CANCEL_RE = re.compile(r"취소(?!\s*(?:신청|표|자|수수료|방법|기간|요청|원|기한))")
_TITLE_UPDATE_TAG_RE = re.compile(r"[\[(【<〈《「][^\])】>〉》」]{0,20}(?:수정|정정|변경|연장|연기)[^\])】>〉》」]{0,20}[\])】>〉》」]")
_TITLE_UPDATE_RE = re.compile(
    r"^\s*(?:재\s*수정|수정|정정)\s*[:：)!]"
    r"|(?:기한|마감일?|일정|기간|날짜|일시|제출일)\S{0,2}\s*(?:연장|변경|연기|수정|정정)"
)
_BODY_CANCEL_RE = re.compile(
    r"(?:제출|신청|회신|조사|요청|건|쪽지|안내|업무|설문|보고|작성|취합)[^.\n]{0,8}취소\s*"
    r"(?:되|됐|됨|합니다|하였|했|하오니|드립|하겠)"
)
_BODY_UPDATE_RE = re.compile(
    r"(?:기한|마감|제출|일정|기간|신청|회신)[^.\n]{0,25}(?:연장|변경|연기)\s*(?:되|됐|됨|합니다|하였|했|하오니|드립|하겠|안내)"
    r"|(?:수정|정정)\s*(?:하여|해서|본을?)\s*(?:다시|재)\s*(?:보내|보냅|송부|발송|안내|전송)"
)


def detect_update_kind(title: str, text: str) -> UpdateKind:
    """쪽지가 앞선 안내의 수정·취소인지 판별한다.

    '시간표 변경 안내', '학생부 수정 방법'처럼 업무 내용이 변경·수정인 제목은
    앞선 쪽지의 수정이 아니므로 말머리나 '기한/일정 + 변경' 꼴일 때만 인정한다.
    """
    t = title or ""
    if _TITLE_CANCEL_RE.search(t):
        return "cancel"
    if _TITLE_UPDATE_TAG_RE.search(t) or _TITLE_UPDATE_RE.search(t):
        return "update"
    body = text or ""
    if _BODY_CANCEL_RE.search(body):
        return "cancel"
    if _BODY_UPDATE_RE.search(body):
        return "update"
    return "none"


# ---------------------------------------------------------------------------
# 전처리 · 문장 나누기
# ---------------------------------------------------------------------------

# NFKC는 ①을 1로 바꿔 '①12/24'를 '112/24'로 만들기 때문에 필요한 글자만 바꾼다.
_CHAR_MAP = str.maketrans(
    {
        "（": "(", "）": ")", "［": "[", "］": "]", "：": ":", "，": ",", "．": ".", "／": "/",
        "～": "~", "∼": "~", "〜": "~", "˜": "~", "–": "-", "—": "-", "－": "-", "⇒": "→", "➔": "→", "➡": "→",
        "\u00a0": " ", "\u3000": " ", "\u200b": None, "\ufeff": None,
        **{chr(0xFF10 + i): str(i) for i in range(10)},
    }
)
_URL_RE = re.compile(r"(?:https?://|www\.)[^\s가-힣]+", re.IGNORECASE)
# 길이를 제한하지 않으면 띄어쓰기 없는 긴 본문에서 처리 시간이 제곱으로 늘어난다.
_FILENAME_RE = re.compile(r"\S{1,80}\.(?:hwpx?|pdf|xlsx?|docx?|pptx?|zip|jpe?g|png|show|cell)(?![A-Za-z])", re.IGNORECASE)
_QUOTED_REPLY_RE = re.compile(
    r"(?:^|[\s\n])[^\s\n]{1,20}님이\s*보낸\s*글\s*>{1,2}.*",
    re.DOTALL,
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[가-힣)\]])[.!?]+(?:\s+|$)|[!?;]+\s*|\s*※\s*")


def strip_quoted_reply(text: str) -> str:
    """쿨메신저 답장에 자동으로 붙는 'OOO님이 보낸글 >>...' 이전 원문을 제거한다."""
    if not text:
        return ""
    return _QUOTED_REPLY_RE.sub("", text).strip()


def _split_sentences(text: str) -> list[str]:
    s = strip_quoted_reply(text or "").translate(_CHAR_MAP)
    s = _FILENAME_RE.sub(" ", _URL_RE.sub(" ", s))
    s = s.replace("->", "→").replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    s = re.sub(r"\n\s*(?=까지)", "", s)
    out: list[str] = []
    for line in s.split("\n"):
        for part in _SENTENCE_SPLIT_RE.split(line):
            part = re.sub(r"\s+", " ", part).strip()
            if part:
                out.append(part)
    return out


# ---------------------------------------------------------------------------
# 날짜 찾기
# ---------------------------------------------------------------------------


@dataclass
class _Mention:
    start: int
    end: int
    due: date
    relative: bool = False
    needs_check: bool = False
    range_start: bool = False
    range_end: bool = False


_FULL_RE = re.compile(
    r"(?<![\d.\-/])(?:(20\d{2})|'?(\d{2}))\s*(?:년|[-./])\s*(\d{1,2})\s*(?:월|[-./])\s*(\d{1,2})(?!\d)\s*(?:일(?!요일)|\.)?"
)
_MD_KO_RE = re.compile(r"(?<!\d)(\d{1,2})\s*월\s*(\d{1,2})\s*일(?!간)")
_MD_SLASH_RE = re.compile(
    r"(?<![\d/.])(\d{1,2})/(\d{1,2})(?![\d/])(?!\s*(?:이상|이하|학기|정도|수준|명|선))(?:일(?!요일))?"
)
# '3.5점' 같은 소수와 구별하려고 끝점·요일·까지·물결·시각 가운데 하나를 요구한다.
# 뒤에 '숫자.'이 이어지면 앞 숫자는 '1. 12. 24.'의 항목 번호이다.
_MD_DOT_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\s*\.\s*(\d{1,2})(?!\d)(?!\s*\.\s*\d{1,2}\s*\.)"
    r"(?:\s*(?:\.|일(?!요일))|(?=\s*\([월화수목금토일])|(?=\s*까지)|(?=\s*~)|(?=\s+\d{1,2}(?::\d{2}|시)))"
)
# '3-2'는 학급 표기와 겹치므로 요일과 '까지'가 모두 있을 때 날짜로 본다.
_MD_DASH_RE = re.compile(r"(?<![\d\-])(\d{1,2})-(\d{1,2})(?=\s*\([월화수목금토일]\)[\s\d:시분오전후]*까지)")
_MONTH_END_RE = re.compile(r"(?:(?<!\d)(\d{1,2})월|(?<![가-힣])(?:이번\s*달|이달|금월|월))\s*말(?!씀|일)")
_DAY_ONLY_RE = re.compile(r"(?<![\d월/.:\-])(?<!월\s)(\d{1,2})일(?=\s*\([월화수목금토일]|\s*[월화수목금토일]요일|\s*까지|\s*\d{1,2}(?::\d{2}|시)|\s*오[전후])")
_RANGE_DAY_RE = re.compile(r"~\s*(\d{1,2})(?![\d:/월시.\-])\s*일?")
_REL_DAY_RE = re.compile(r"(?<![가-힣])(내일\s*모레|모레|내일|명일|오늘|금일)")
_REL_WEEK_RE = re.compile(
    r"(?<![가-힣])(다다음\s*주|다음\s*주|차주|내주|이번\s*주|금주)"
    r"(?:\s*\(?\s*([월화수목금토일])(?:요일|(?=\)|까지|\s*\())\s*\)?|(?=\s*(?:까지|중|내|안)))"
)
_BARE_WEEKDAY_RE = re.compile(r"(?<![가-힣])(?<!매주 )([월화수목금토일])요일")
_WEEKDAY_SUFFIX_RE = re.compile(
    r"\s*[(\[]\s*([월화수목금토일])(?:요일)?(?:\s*[)\]]|(?=[\s,/]))|\s*([월화수목금토일])요일"
)

_REL_DAYS = {"오늘": 0, "금일": 0, "내일": 1, "명일": 1, "모레": 2, "내일모레": 2}
_REL_WEEKS = {"이번주": 0, "금주": 0, "다음주": 1, "차주": 1, "내주": 1, "다다음주": 2}


def _safe_date(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _infer_year(month: int, day: int, base: date) -> Optional[date]:
    """과거 7일까지는 지난 날짜로 보고, 그보다 이전이면 다음 해로 본다.

    전년도까지 살피는 까닭: 1월 2일에 받은 쪽지의 '12/30'은 사흘 전이다.
    """
    floor = base - timedelta(days=PAST_GRACE_DAYS)
    for year in (base.year - 1, base.year, base.year + 1):
        d = _safe_date(year, month, day)
        if d and d >= floor:
            return d
    return None


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _find_mentions(s: str, base: date) -> list[_Mention]:
    found: list[_Mention] = []

    def add(m: re.Match[str], due: Optional[date], *, relative: bool = False, check: bool = False) -> None:
        if due is None or any(m.start() < f.end and f.start < m.end() for f in found):
            return
        found.append(_Mention(m.start(), m.end(), due, relative, check))

    for m in _FULL_RE.finditer(s):
        year = int(m[1]) if m[1] else 2000 + int(m[2])
        if m[1] or abs(year - base.year) <= 1:
            add(m, _safe_date(year, int(m[3]), int(m[4])))
    for pattern in (_MD_KO_RE, _MD_SLASH_RE, _MD_DOT_RE, _MD_DASH_RE):
        for m in pattern.finditer(s):
            add(m, _infer_year(int(m[1]), int(m[2]), base))
    for m in _MONTH_END_RE.finditer(s):
        if m[1] is None:
            add(m, _month_end(base.year, base.month), relative=True, check=True)
        elif 1 <= int(m[1]) <= 12:
            year = base.year + (int(m[1]) < base.month)
            add(m, _month_end(year, int(m[1])), check=True)
    for m in _REL_DAY_RE.finditer(s):
        add(m, base + timedelta(days=_REL_DAYS[re.sub(r"\s", "", m[1])]), relative=True)
    monday = base - timedelta(days=base.weekday())
    for m in _REL_WEEK_RE.finditer(s):
        weeks = _REL_WEEKS[re.sub(r"\s", "", m[1])]
        # 요일 없는 '이번 주까지'는 금요일로 가정하고 확인을 요청한다.
        offset = _WEEKDAYS.index(m[2]) if m[2] else 4
        add(m, monday + timedelta(days=7 * weeks + offset), relative=True, check=m[2] is None)
    for m in _RANGE_DAY_RE.finditer(s):
        prev = next((f for f in found if re.fullmatch(r"\s*(?:\([월화수목금토일]\))?\s*", s[f.end : m.start()])
                     and f.end <= m.start()), None)
        if prev:
            day = int(m[1])
            year, month = prev.due.year, prev.due.month
            if day < prev.due.day:
                year, month = (year + 1, 1) if month == 12 else (year, month + 1)
            due = _safe_date(year, month, day)
            if due:
                found.append(_Mention(m.start(1), m.end(), due))
    for m in _DAY_ONLY_RE.finditer(s):
        day = int(m[1])
        due = _safe_date(base.year, base.month, day)
        if due is None or due < base - timedelta(days=PAST_GRACE_DAYS):
            nxt = _month_end(base.year, base.month) + timedelta(days=1)
            due = _safe_date(nxt.year, nxt.month, day)
        add(m, due)

    # 요일은 앞 날짜에 딸린 표기이므로 단독 요일을 찾기 전에 붙인다.
    for f in found:
        m = _WEEKDAY_SUFFIX_RE.match(s, f.end)
        if m:
            f.end = m.end()
            if _WEEKDAYS.index(m[1] or m[2]) != f.due.weekday():
                f.needs_check = True
    for m in _BARE_WEEKDAY_RE.finditer(s):
        delta = (_WEEKDAYS.index(m[1]) - base.weekday()) % 7
        add(m, base + timedelta(days=delta), relative=True)

    found.sort(key=lambda f: f.start)
    return _link_mentions(s, found)


def _link_mentions(s: str, found: list[_Mention]) -> list[_Mention]:
    """'내일(12/24)'은 한 날짜로 합치고 'A~B'는 시작·끝으로 표시한다."""
    out: list[_Mention] = []
    for cur in found:
        prev = out[-1] if out else None
        if prev:
            gap = s[prev.end : cur.start]
            if prev.relative != cur.relative and re.fullmatch(r"\s*[(\[,]?\s*(?:인\s*)?", gap):
                explicit = cur if prev.relative else prev
                prev.needs_check = explicit.needs_check or prev.due != cur.due
                prev.due, prev.relative = explicit.due, False
                close = re.match(r"\s*[)\]]", s[cur.end :])
                prev.end = cur.end + (close.end() if close and "(" in gap + "[" else 0)
                continue
            if re.fullmatch(r"[\s\d:시분오전후.]*(?:~|-|부터)[\s,]*", gap):
                prev.range_start, cur.range_end = True, True
        out.append(cur)
    return out


# ---------------------------------------------------------------------------
# 시각
# ---------------------------------------------------------------------------

_TIME = (
    r"(?:(?P<ap>오전|오후|아침|낮|저녁|밤)\s*)?(?<!\d)"
    r"(?:(?P<h1>\d{1,2}):(?P<m1>\d{2})(?!\d)"
    r"|(?P<h2>\d{1,2})\s*시(?!간|도|기|험|작|행|청)(?:\s*(?P<m2>\d{1,2})\s*분|\s*(?P<half>반)(?!장|별))?)"
    r"|(?P<noon>정오)|(?P<mid>자정)"
)
_TIME_RE = re.compile(_TIME)


def _to_hhmm(m: re.Match[str]) -> Optional[str]:
    if m["noon"]:
        return "12:00"
    if m["mid"]:
        return "23:59"
    raw_hour = m["h1"] or m["h2"]
    hour = int(raw_hour)
    minute = 30 if m["half"] else int(m["m1"] or m["m2"] or 0)
    if hour == 24 and minute == 0:
        return "23:59"
    if hour > 23 or minute > 59:
        return None
    ap = m["ap"]
    if ap in ("오후", "저녁", "밤", "낮"):
        if hour < 12 and not (ap == "낮" and hour >= 10):
            hour += 12
    elif ap in ("오전", "아침"):
        hour = 0 if hour == 12 else hour
    elif 1 <= hour <= 6 and not raw_hour.startswith("0"):
        # 학교 업무에서 오전·오후 없는 '4시까지'는 오후를 뜻한다.
        hour += 12
    return f"{hour:02d}:{minute:02d}"


# 날짜와 '까지' 사이에 올 수 있는 말. 다른 명사가 끼면 그 날짜의 마감으로 보지 않는다.
_UNTIL_RE = re.compile(
    r"^[\s\d:(),~.\-]*(?:(?:오전|오후|아침|낮|저녁|밤|정오|자정|시|분|반|일과|업무|퇴근|근무|종료|시간|점심"
    r"|종례|조회|하교|방과\s*후|교시|이전|전|중|내|안)[\s\d:(),~.\-]*)*까지"
)


def _pick_time(after: str, until_end: int) -> Optional[str]:
    if until_end:
        zone = after[:until_end]
        tail = re.match(r"\s*\(\s*(?:" + _TIME + r")\s*\)", after[until_end:])
        times = list(_TIME_RE.finditer(zone))
        if times:
            return _to_hhmm(times[-1])
        return _to_hhmm(tail) if tail else None
    times = [m for m in _TIME_RE.finditer(after) if m.start() <= 12]
    if not times:
        return None
    first = times[0]
    end = re.match(r"\s*(?:~|-|부터)\s*", after[first.end() :])
    if end:
        second = _TIME_RE.match(after, first.end() + end.end())
        if second:
            return _to_hhmm(second)
    return _to_hhmm(first)


# ---------------------------------------------------------------------------
# 행동어 · 문맥
# ---------------------------------------------------------------------------

_ACTIONS: tuple[tuple[str, str], ...] = (
    ("제출", r"제출(?!\s*(?:처|자|방법|서류|양식))"),
    ("회신", r"회신|답신|답장|응답(?!자|률)|설문(?!지|\s*결과)"),
    ("신청", r"신청(?!\s*(?:서|자|인|현황|결과|내역|양식|방법))|접수(?!\s*(?:처|방법))"),
    ("입력", r"입력(?!\s*(?:방법|요령|자))|(?<![가-힣])등록(?!\s*(?:금|방법|증))"),
    ("작성", r"작성(?!\s*(?:자|법|방법|요령|예시|일))"),
    ("취합", r"취합"),
    ("결재", r"결재(?!\s*(?:선|경로))|상신|기안(?!문)"),
    ("보고", r"(?<![해아어]\s)(?:(?<![가-힣])|(?<=결과)|(?<=실적)|(?<=현황)|(?<=상황))보고(?!\s*(?:서|싶|회))"),
    ("협조", r"협조(?!\s*(?:전|공문))"),
)
_ACTION_RE = re.compile("|".join(f"(?P<a{i}>{p})" for i, (_, p) in enumerate(_ACTIONS)))
_ACTION_WORDS = r"(?:제출|회신|답신|응답|설문|신청|접수|입력|등록|작성|취합|결재|기안|보고|참석)"
# '제출한 자료', '제출 완료'처럼 이미 끝난 일
_DONE_TAIL_RE = re.compile(
    r"\s*(?:한(?!\s*(?:후|뒤|다))|하신(?!\s*(?:후|뒤))|했|하였|된|되었|됐|완료(?!\s*(?:바랍|부탁|요망|하여|해|하시|될)))"
)
_CONNECT_TAIL_RE = re.compile(r"\s*(?:하여|해서|해|한\s*후|한\s*뒤|하신\s*후|후|및|[·,/])\s*")

_NEG_RE = re.compile(
    _ACTION_WORDS + r"\s*(?:은|는|이|을|를|도)?\s*(?:"
    r"하지\s*(?:않(?:으셔도|아도|습니다|음)|마세요|마시|말아|말고)|하지\s*아니하셔도"
    r"|안\s*하셔도|안\s*해도|(?:하실|할)?\s*필요\s*(?:가|는)?\s*없|불필요|불요|생략)"
    # '해당 없음으로 회신'은 해야 할 일이므로 부정으로 보지 않는다.
    r"|해당\s*(?:사항\s*)?없(?:음(?![\"'’”]?\s*(?:으로|이라|도|을|표시|기재|회신|제출|체크))|습니다)"
    r"|안내\s*완료|참고만|참고용|(?:처리|조치)\s*불필요"
)
_CLAUSE_BREAK_RE = re.compile(r"[,(]|(?:며|고|나|만|되|면)\s|\s단\s|해당|경우")
_MSG_REFERENCE_ONLY_RE = re.compile(r"참고만|참고용|안내\s*완료")

_DEADLINE_WORD_RE = re.compile(r"마감(?!\s*(?:되었|됐|했|된))|기한|기일|시한")
_ACTION_LABEL_RE = re.compile(r"(?:제출|신청|회신|입력|응답|접수)\s*(?:기한|마감|기간|일시|일자|일|시기|시한)")
_PRE_ADJ_RE = re.compile(r"(?:은|는|을|를)?\s*(?:기한|마감일?|기간|일시|일자|일|시기|시한)?\s*(?:은|는)?\s*[:(\[\-=]?\s*~?\s*$")
_REQUEST_RE = re.compile(r"바랍|바람|부탁|주세요|주십시오|주시기|주시면|하시기|하십시오|하세요|해야|요망|필수|요청")
_EVENT_RE = re.compile(
    r"회의|협의회|연수|행사|개최|실시|캠프|고사|시험|수업|방학|개학|졸업식|입학식|축제|공연|전시|운영|진행"
    r"|대회|설명회|공개|체험|강연|특강|출장|휴업|일시|장소|예정"
)
_ATTEND_RE = re.compile(
    r"참석(?!\s*(?:여부|자|명단|인원|신청|확인))\s*(?:하여|해|하시|부탁|바랍|바람|요망|필수|을\s*(?:부탁|바랍)|주)"
)
_OLD_BEFORE_RE = re.compile(r"(?:당초|기존|원래|변경\s*전|이전\s*기한)[^,]{0,15}$")
_OLD_AFTER_RE = re.compile(r"^\s*(?:까지)?\s*(?:→|에서(?!\s*(?:실시|진행|개최))|이?였던|이?었던|이?던)")
_CHANGED_TO_RE = re.compile(r"^[\s\d:시분오전후]*(?:까지)?\s*(?:으로|로)\s*(?:기한\s*)?(?:재\s*)?(?:연장|변경|연기|수정|정정|조정)")

_VAGUE_DEADLINE_RE = re.compile(
    r"(?<!지금)(?<!현재)(?<!이제)(?<!여태)(?<!어디)(?<!층)까지|기한|마감|조속|신속|즉시|빠른\s*시일|빠른\s*시간|빨리|가급적\s*빠"
)
# 과거 사실 서술·완료 보고·단순 감사·비마감 안내 문맥 (실전 모의고사 오탐 패턴)
_NON_TODO_SENTENCE_RE = re.compile(
    r"과정에서|않으시다가|주시겠다고\s*하셨|다\s*되어서|주문\s*들어갔|완료하였|완료했"
    r"|마감하겠습니다|마감되었습니다|변동되었|협조\s*감사|감사드립니다\s*$"
    r"|기간\s*차단|제출\s*내용\s*[:：]|원서\s*접수(?:일|가\s*있)"
)


@dataclass
class _Action:
    task: str
    start: int
    end: int
    connects: bool


def _active_actions(s: str) -> list[_Action]:
    """부정되었거나 이미 끝난 것을 뺀, 해야 할 행동어."""
    negs = [m.span() for m in _NEG_RE.finditer(s)]
    out = []
    for m in _ACTION_RE.finditer(s):
        if any(a <= m.start() < b for a, b in negs) or _DONE_TAIL_RE.match(s, m.end()):
            continue
        task = _ACTIONS[int(m.lastgroup[1:])][0]
        out.append(_Action(task, m.start(), m.end(), bool(_CONNECT_TAIL_RE.match(s, m.end()))))
    return out


def _is_negated(s: str) -> bool:
    """문장(절) 전체가 '안 해도 됨'인지 본다.

    '제출 바라며, 해당 없는 반은 제출하지 않으셔도 됩니다'처럼
    할 일 뒤에 예외가 붙은 문장은 할 일로 살린다.
    """
    neg = _NEG_RE.search(s)
    if not neg:
        return False
    for a in _active_actions(s):
        if a.start > neg.end() or _CLAUSE_BREAK_RE.search(s[a.end : neg.start()]):
            return False
    return True


def _choose_task(actions: list[_Action]) -> Optional[str]:
    """'작성하여 제출'은 마지막 행동인 '제출'을 고른다."""
    if not actions:
        return None
    return next((a.task for a in actions if not a.connects), actions[-1].task)


# ---------------------------------------------------------------------------
# 후보 만들기
# ---------------------------------------------------------------------------


@dataclass
class _Candidate:
    due: Optional[date]
    time: Optional[str]
    task: Optional[str]
    score: float
    needs_check: bool
    sentence: str
    evidence: str
    from_title: bool = False


def _clip(s: str, start: int = 0, limit: int = 120) -> str:
    """찾은 날짜가 보이도록 낱말 경계에서 자른다."""
    if len(s) <= limit:
        return s
    left = max(0, min(start - limit // 3, len(s) - limit))
    if left:
        space = s.find(" ", left)
        left = space + 1 if 0 <= space < start else left
    right = min(len(s), left + limit)
    if right < len(s):
        space = s.rfind(" ", left, right)
        right = space if space > start else right
    return ("…" if left else "") + s[left:right].strip() + ("…" if right < len(s) else "")


def _analyze_sentence(s: str, base: date, prev_line: str, next_line: str) -> list[_Candidate]:
    if _NON_TODO_SENTENCE_RE.search(s) and not _REQUEST_RE.search(s):
        return []
    mentions = _find_mentions(s, base)
    out: list[_Candidate] = []
    head = s.split(":", 1)[0] if re.match(r"[^:]{0,25}:(?!\d)", s) else ""
    # 표처럼 '제출 기한' 다음 줄에 날짜만 있는 꼴
    label_above = (
        prev_line
        if len(prev_line) <= 20 and not _NEG_RE.search(prev_line)
        and (_DEADLINE_WORD_RE.search(prev_line) or _ACTION_LABEL_RE.search(prev_line))
        else ""
    )
    range_pre = ""

    for i, men in enumerate(mentions):
        pre = s[mentions[i - 1].end if i else 0 : men.start]
        after = s[men.end : mentions[i + 1].start if i + 1 < len(mentions) else len(s)]
        if men.range_start:
            range_pre = pre
            continue
        if men.range_end:
            pre = range_pre
        if men.due < base - timedelta(days=PAST_GRACE_DAYS):
            continue
        has_later = i + 1 < len(mentions)
        if has_later and (_OLD_BEFORE_RE.search(pre) or _OLD_AFTER_RE.match(after)):
            continue

        until_m = _UNTIL_RE.match(after)
        if until_m and "부터" in until_m[0]:
            until_m = None
        until_end = until_m.end() if until_m else 0
        until = bool(until_m) or (not men.range_end and re.search(r"~\s*$", pre) is not None)

        body = after[until_end:]
        lead = re.split(r"[,/]", body, maxsplit=1)[0]
        lead_actions = _active_actions(lead)
        pre_actions = _active_actions(pre)
        pre_adj = [a for a in pre_actions if _PRE_ADJ_RE.fullmatch(pre[a.end :])]
        rest_actions = _active_actions(body)
        actions = lead_actions or pre_adj or rest_actions
        if not actions and head:
            actions = _active_actions(head)

        if _is_negated(body) or (_is_negated(pre) and not actions):
            continue

        label = bool(
            _DEADLINE_WORD_RE.search(pre[-15:])
            or _ACTION_LABEL_RE.search(pre[-15:])
            or _DEADLINE_WORD_RE.search(lead[:15])
            or label_above
        )
        changed = bool(_CHANGED_TO_RE.match(after)) and bool(_active_actions(s) or _DEADLINE_WORD_RE.search(s))

        score = 0.2
        if until or label or changed:
            score += 0.45
        elif men.range_end and actions:
            score += 0.15
        if actions:
            score += 0.3
        if _REQUEST_RE.search(body):
            score += 0.1
        strong = (until or label or changed) and (actions or label or changed)
        event = _EVENT_RE.search(after) or (not actions and _EVENT_RE.search(pre))
        if event and not strong and not (until and pre_actions):
            score -= 0.25

        task = _choose_task(actions) or _choose_task(pre_actions[-1:])
        if task is None and until:
            # '1학년은 12/18까지, 2학년은 12/21까지 제출'은 끝의 행동어를 함께 쓴다.
            task = _choose_task(_active_actions(s[men.end :]))
        if score < ACCEPT_THRESHOLD and _ATTEND_RE.search(body):
            score, task = 0.55, "참석"
        if score < ACCEPT_THRESHOLD:
            continue

        check = men.needs_check
        if check:
            score -= 0.1
        if men.due < base:
            score, check = score - 0.2, True
        elif (men.due - base).days > FAR_FUTURE_DAYS:
            score, check = score - 0.15, True

        if task is None:
            task = _choose_task(_active_actions(label_above)) or (
                _choose_task(_active_actions(next_line)) if not _find_mentions(next_line, base) else None
            )
        out.append(
            _Candidate(men.due, _pick_time(after, until_end), task, score, check, s, _clip(s, men.start))
        )
    return out


def _undated_candidate(sentences: list[str], base: date) -> Optional[_Candidate]:
    for s in sentences:
        if _NON_TODO_SENTENCE_RE.search(s) and not _REQUEST_RE.search(s):
            continue
        actions = _active_actions(s)
        if (
            actions
            and _VAGUE_DEADLINE_RE.search(s)
            and not _is_negated(s)
            and not _find_mentions(s, base)
        ):
            until = re.search(r"까지", s)
            times = list(_TIME_RE.finditer(s[: until.start()])) if until else []
            return _Candidate(
                None, _to_hhmm(times[-1]) if times else None, _choose_task(actions), 0.45, True, s, _clip(s)
            )
    return None


def _merge(cands: list[_Candidate]) -> list[_Candidate]:
    """같은 날짜·같은 업무를 합친다. 시각이 서로 다르면 별개 기한으로 둔다."""
    merged: list[_Candidate] = []
    # 본문이 제목보다 자세하므로 본문을 먼저 놓고 제목을 거기에 합친다.
    for c in sorted(cands, key=lambda c: c.from_title):
        for kept in merged:
            same_task = c.from_title or None in (kept.task, c.task) or kept.task == c.task
            if kept.due == c.due and same_task and (None in (kept.time, c.time) or kept.time == c.time):
                kept.time = kept.time or c.time
                kept.task = kept.task or c.task
                kept.score = max(kept.score, c.score)
                kept.needs_check = kept.needs_check or c.needs_check
                break
        else:
            merged.append(c)
    return merged


def extract_todos(msg: RawMessage, ai_adapter: Optional[AIAdapter] = None) -> list[ExtractedTodo]:
    """쪽지 1건에서 할 일을 0건 이상 추출한다."""
    base = msg.receive_dt.date() if msg.receive_dt else date.today()
    clean_title = strip_quoted_reply(msg.title)
    clean_body = strip_quoted_reply(msg.message_text)
    kind = detect_update_kind(clean_title, clean_body)
    title_sents = _split_sentences(clean_title)
    body_sents = _split_sentences(clean_body)

    cands: list[_Candidate] = []
    for sents, from_title in ((title_sents, True), (body_sents, False)):
        for i, s in enumerate(sents):
            prev_line = sents[i - 1] if i else ""
            next_line = sents[i + 1] if i + 1 < len(sents) else ""
            for c in _analyze_sentence(s, base, prev_line, next_line):
                c.from_title = from_title
                cands.append(c)
    cands = _merge(cands)

    if not cands:
        undated = _undated_candidate(body_sents + title_sents, base)
        if undated is None and kind == "cancel":
            # 취소 쪽지는 날짜가 없어도 앞선 일정과 짝지을 후보가 필요하다. (감사 인사 제외)
            for s in title_sents + body_sents:
                if _NON_TODO_SENTENCE_RE.search(s):
                    continue
                if _ACTION_RE.search(s) or _DEADLINE_WORD_RE.search(s):
                    m = _ACTION_RE.search(s)
                    task = _ACTIONS[int(m.lastgroup[1:])][0] if m else None
                    undated = _Candidate(None, None, task, 0.45, True, s, _clip(s))
                    break
        if undated:
            cands = [undated]

    reference_only = bool(_MSG_REFERENCE_ONLY_RE.search(clean_body))
    title_task = _choose_task([a for s in title_sents for a in _active_actions(s)])
    norm_title = normalize_title(clean_title)

    todos: dict[tuple[Optional[date], str], ExtractedTodo] = {}
    for c in sorted(cands, key=lambda c: (c.due or date.max, c.time or "99")):
        task = c.task or title_task or "확인"
        # event_id가 (쪽지번호, 날짜, due_phrase)로 정해지므로 시각과 업무까지 넣어야
        # 같은 날의 서로 다른 할 일이 하나로 합쳐지지 않는다.
        phrase = " ".join(p for p in (c.due.strftime("%m/%d") if c.due else "기한미상", c.time, task) if p)
        score = c.score - (0.35 if reference_only else 0.0)
        todos.setdefault(
            (c.due, phrase),
            ExtractedTodo(
                message_key=msg.message_key,
                due_date=c.due,
                due_time=c.time,
                due_phrase=phrase,
                task_type=task,
                summary_line=_clip(c.sentence),
                normalized_title=norm_title,
                confidence=round(min(0.98, max(0.05, score)), 2),
                needs_check=c.needs_check or reference_only,
                update_kind=kind,
                evidence_snippet=c.evidence,
            ),
        )
    result = list(todos.values())

    if ai_adapter is None:
        return result
    try:
        return ai_adapter.refine(msg, list(result))
    except Exception as exc:  # AI 장애로 규칙 결과까지 잃지 않게 한다.
        logger.warning("AI 보정 실패, 규칙 결과 사용: %s", type(exc).__name__)
        return result

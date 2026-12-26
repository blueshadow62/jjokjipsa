"""3단계 전송 보안 필터 (원본 전체 / 민감정보 마스킹 / 부서·기한만 구조화)."""

from __future__ import annotations

import re
from typing import Optional

from app.collect import extract_sender_name
from app.models import ExtractedTodo, PrivacyConfig, RawMessage

# 전화번호, 주민번호, 이메일, 학번(5자리 숫자)
_RRN_RE = re.compile(r"\b\d{6}\s*[-–]\s*[1-8]\d{6}\b")
_PHONE_RE = re.compile(r"\b01[016789][-.\s]?\d{3,4}[-.\s]?\d{4}\b")
_LANDLINE_RE = re.compile(r"\b0(?:2|[3-6]\d)[-.\s]?\d{3,4}[-.\s]?\d{4}\b")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

# 학년-반-번호 패턴 뒤 이름 (예: 3-2 홍길동, 3학년 2반 김철수, 20315 이영희)
# 주의: 2026-12-18까지 같은 ISO 날짜와 구분하기 위해 앞 숫자 경계 및 학년(1~6) 제한
_CLASS_NAME_RE = re.compile(
    r"((?<![\d-])(?:[1-6]\s*학년\s*\d{1,2}\s*반|[1-6]\s*-\s*\d{1,2}(?:\s*-\s*\d{1,2})?|\b[1-6]0?[1-9]\d{2}\b)\s*)([가-힣]{2,4})"
)
# '학생', '군', '양', '학부모' 앞의 2~4음절 한글 이름 (예: 홍길동 학생, 홍길동 학생의, 김철수 군)
_NAME_BEFORE_ROLE_RE = re.compile(
    r"(?<![가-힣])([가-힣]{2,4})(\s*(?:학생|군|양|학부모)(?:(?:의|이|가|은|는|을|를|도|과|와|에게|께|들)?(?![가-힣])))"
)
# '학생:' / '성명:' / '이름:' 뒤의 2~4음절 한글 이름
_NAME_AFTER_LABEL_RE = re.compile(
    r"((?:학생명?|성명|이름|대상자)\s*[:：]\s*)([가-힣]{2,4})"
)

# 일반 업무 명사 (이름으로 오인하지 않도록 보호)
_NON_NAME_WORDS = frozenset(
    {
        "전체", "해당", "대상", "담당", "신청", "제출", "참여", "희망",
        "재학", "신입", "졸업", "전입", "전출", "복학", "휴학", "학년",
        "담임", "교사", "선생", "본교", "우리", "모든", "관련", "안내",
        "까지", "부터", "이상", "이하", "사이", "이전", "이후",
    }
)


def contains_sensitive_keyword(text: str, config: Optional[PrivacyConfig] = None) -> Optional[str]:
    """설정에 지정된 민감어가 포함되어 있으면 첫 매칭 키워드를 반환."""
    cfg = config or PrivacyConfig()
    lowered = (text or "").lower()
    for kw in cfg.sensitive_keywords:
        if kw and kw.lower() in lowered:
            return kw
    return None


def _mask_name_match(prefix: str, name: str, suffix: str = "") -> str:
    if name in _NON_NAME_WORDS:
        return f"{prefix}{name}{suffix}"
    return f"{prefix}{'○' * len(name)}{suffix}"


def sanitize_text(
    text: str,
    config: Optional[PrivacyConfig] = None,
    *,
    max_len: Optional[int] = None,
    single_line: bool = True,
) -> str:
    """문자열에서 연락처·주민번호·이메일·학생 이름 패턴을 마스킹."""
    cfg = config or PrivacyConfig()
    s = text or ""

    s = _RRN_RE.sub("[주민번호 가림]", s)
    s = _PHONE_RE.sub("[연락처 가림]", s)
    s = _LANDLINE_RE.sub("[전화번호 가림]", s)
    s = _EMAIL_RE.sub("[이메일 가림]", s)

    s = _CLASS_NAME_RE.sub(lambda m: _mask_name_match(m.group(1), m.group(2)), s)
    s = _NAME_BEFORE_ROLE_RE.sub(lambda m: _mask_name_match("", m.group(1), m.group(2)), s)
    s = _NAME_AFTER_LABEL_RE.sub(lambda m: _mask_name_match(m.group(1), m.group(2)), s)

    if single_line:
        s = re.sub(r"[\r\n\t]+", " ", s)
        s = re.sub(r"\s{2,}", " ", s).strip()

    limit = max_len if max_len is not None else cfg.max_title_len
    if limit > 0 and len(s) > limit:
        s = s[: max(1, limit - 1)].rstrip() + "…"
    return s


def format_sender_label(msg: RawMessage, config: Optional[PrivacyConfig] = None) -> str:
    """설정의 mask_sender_name 여부에 따라 '부서명' 또는 '이름 (부서명)' 반환."""
    cfg = config or PrivacyConfig()
    dept = msg.sender_dept or "미지정"
    if cfg.mask_sender_name:
        return dept
    name = extract_sender_name(msg.sender)
    if not name:
        return dept
    if dept and dept != "미지정" and dept != name:
        return f"{name}({dept})"
    return name


def format_todo_title(
    msg: RawMessage,
    todo: ExtractedTodo,
    config: Optional[PrivacyConfig] = None,
) -> str:
    """캘린더·브리핑용 할 일 제목을 보안 모드에 맞게 생성."""
    cfg = config or PrivacyConfig()
    sender_label = format_sender_label(msg, cfg)
    ref_code = f"CM-{msg.message_key}"

    due_label = ""
    if todo.due_date:
        due_label = todo.due_date.strftime("%m/%d")
        if todo.due_time:
            due_label += f" {todo.due_time}"

    sensitive_hit = contains_sensitive_keyword(f"{msg.title}\n{msg.message_text}", cfg)
    effective_mode = cfg.mode
    if sensitive_hit and cfg.auto_downgrade_sensitive:
        effective_mode = "structured_only"

    if effective_mode == "structured_only":
        parts = [f"[{todo.task_type}]", f"{sender_label} 업무"]
        if due_label:
            parts.append(f"· {due_label} 마감")
        parts.append(f"({ref_code})")
        return " ".join(parts)

    # masked 또는 raw_full에서도 캘린더 제목은 60자 이내 + 마스킹 적용
    clean_title = sanitize_text(todo.normalized_title or msg.title, cfg, max_len=cfg.max_title_len)
    if not clean_title:
        clean_title = f"{sender_label} 업무"
    return f"[{todo.task_type}] {clean_title} ({sender_label})"


def format_telegram_realtime(
    msg: RawMessage,
    todos: list[ExtractedTodo],
    config: Optional[PrivacyConfig] = None,
) -> list[str]:
    """텔레그램 실시간 알림 메시지 생성 (4,096자 초과 시 자동 분할)."""
    cfg = config or PrivacyConfig()
    sender_display = format_sender_label(msg, cfg)
    ref_code = f"CM-{msg.message_key}"

    sensitive_hit = contains_sensitive_keyword(f"{msg.title}\n{msg.message_text}", cfg)
    if sensitive_hit and cfg.auto_downgrade_sensitive:
        header = f"🔒 [민감 쪽지 도착] {sender_display} · PC 쿨메신저에서 확인 ({ref_code})"
        footer = _format_todo_footer(todos)
        return [f"{header}\n{footer}".strip()]

    if cfg.mode == "structured_only":
        header = f"📩 [{sender_display}] 새 쪽지 도착 ({ref_code})"
        footer = _format_todo_footer(todos)
        return [f"{header}\n{footer}".strip()]

    if cfg.mode == "masked":
        masked_title = sanitize_text(msg.title, cfg, max_len=cfg.max_title_len)
        header = f"📩 [{sender_display}] {masked_title} ({ref_code})"
        footer = _format_todo_footer(todos)
        return [f"{header}\n{footer}".strip()]

    # raw_full: 발신자 + 제목 + 본문 전체
    recv_str = msg.receive_dt.strftime("%m/%d %H:%M") if msg.receive_dt else msg.receive_date_raw
    header = f"📩 {msg.title or '(제목 없음)'}\n보낸 사람: {sender_display} | {recv_str} ({ref_code})"
    body = (msg.message_text or "").strip()
    footer = _format_todo_footer(todos)

    full_text = header
    if body:
        full_text += f"\n\n{body}"
    if footer:
        full_text += f"\n\n{footer}"

    return split_telegram_chunks(full_text)


def _format_todo_footer(todos: list[ExtractedTodo]) -> str:
    if not todos:
        return ""
    lines = []
    for t in todos:
        if t.due_date:
            d = t.due_date.strftime("%Y-%m-%d")
            tm = f" {t.due_time}" if t.due_time else ""
            chk = " (확인필요)" if t.needs_check else ""
            lines.append(f"📌 [{t.task_type}] 마감: {d}{tm}{chk}")
        else:
            lines.append(f"📌 [{t.task_type}] 기한 미상 (확인필요)")
    return "\n".join(lines)


def split_telegram_chunks(text: str, max_chars: int = 4000) -> list[str]:
    """텔레그램 4,096자 제한에 맞춰 안전하게 분할."""
    if len(text) <= max_chars:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_chars:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n", 0, max_chars)
        if cut < max_chars // 2:
            cut = max_chars
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip("\n")
    return chunks

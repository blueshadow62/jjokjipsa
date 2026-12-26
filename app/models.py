"""공통 데이터 모델 및 인터페이스 정의 (Gemini · Claude 공용 계약)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Literal, Optional

PrivacyMode = Literal["raw_full", "masked", "structured_only"]
LifecycleStatus = Literal["candidate", "confirmed", "done", "cancelled", "ignored"]
SyncStatus = Literal["pending", "synced", "failed", "deleted_by_user"]
UpdateKind = Literal["none", "update", "cancel"]


@dataclass(frozen=True)
class DBInfo:
    """탐색된 쿨메신저 DB 정보."""

    path: Path
    size_bytes: int
    mtime: float
    compatible: bool
    row_count: int = 0
    error: Optional[str] = None


@dataclass(frozen=True)
class RawMessage:
    """쿨메신저 tbl_recv에서 읽어 온 원본 쪽지 1건 (메모리 전용, 외부 미전송)."""

    message_key: int
    receive_date_raw: str
    receive_dt: Optional[datetime]
    sender: str
    sender_dept: str
    title: str
    message_text: str
    message_type: int
    has_attachment: bool = False


@dataclass
class ExtractedTodo:
    """쪽지 1건에서 추출된 개별 할 일 (쪽지:할 일 = 1:N)."""

    message_key: int
    due_date: Optional[date]          # 마감일 (없으면 None — 기한 미상 할 일)
    due_time: Optional[str]           # "HH:MM" 24시간 형식 또는 None
    due_phrase: str                   # 정규화된 기한 표현 (결정적 event_id 생성에 사용)
    task_type: str                    # 제출 / 회신 / 신청 / 입력 / 작성 / 취합 / 보고 / 참석 / 결재 / 협조 / 확인
    summary_line: str                 # 추출된 핵심 1문장 (로컬 전용, 외부 전송 전 privacy 필터 필수)
    normalized_title: str             # [수정]/[재안내]/RE: 등 제거된 정규화 제목
    confidence: float                 # 0.0 ~ 1.0
    needs_check: bool = False         # 요일 불일치·모호한 날짜 등 확인 필요 여부
    update_kind: UpdateKind = "none"  # "none" | "update" | "cancel"
    evidence_snippet: str = ""        # 로컬 드라이런 표시용 근거 문구


@dataclass
class PrivacyConfig:
    """전송 보안 필터 설정."""

    mode: PrivacyMode = "structured_only"
    sensitive_keywords: list[str] = field(
        default_factory=lambda: [
            "학폭", "학교폭력", "징계", "선도", "상담", "자해", "자살",
            "주민등록", "주민번호", "계좌번호", "비밀번호", "보건", "진단서",
            "기초생활", "차상위", "한부모", "수급자", "특수교육", "결석계",
        ]
    )
    max_title_len: int = 60
    mask_sender_name: bool = True
    auto_downgrade_sensitive: bool = True

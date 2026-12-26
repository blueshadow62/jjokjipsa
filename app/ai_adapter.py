"""선택 AI 정밀 추출·요약 어댑터 (OpenAI · Google Gemini · Anthropic Claude, 표준 라이브러리 전용)."""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.request
from datetime import date
from typing import Any, Callable, Optional

from app.extract import normalize_title, strip_quoted_reply
from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.privacy import contains_sensitive_keyword

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "당신은 한국 학교 쿨메신저 쪽지에서 교사가 처리해야 할 마감·할 일을 추출하는 도우미입니다. "
    "반드시 JSON 배열만 출력하세요. 할 일이 없으면 []를 출력하세요. "
    '각 항목 형식: {"due_date": "YYYY-MM-DD 또는 null", "due_time": "HH:MM 또는 null", '
    '"task_type": "제출|회신|신청|입력|작성|취합|결재|보고|참석|협조|확인", '
    '"summary": "핵심 할 일 1줄 요약(40자 이내, 학생 실명 제외)", "needs_check": false}. '
    "단순 행사 안내나 이미 완료된 일은 제외하세요."
)


class AIAdapterError(RuntimeError):
    """AI API 호출 또는 응답 파싱 오류."""


def _default_http_post(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float = 20.0,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise AIAdapterError(f"HTTP {exc.code}: {body[:200]}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise AIAdapterError(f"통신/응답 오류: {type(exc).__name__}") from exc


def _extract_json_array(raw_text: str) -> list[dict[str, Any]]:
    text = (raw_text or "").strip()
    # 코드 블록 제거
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        text = m.group(1).strip()
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        raise AIAdapterError("AI 응답에서 JSON 배열을 찾지 못했습니다.")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, list):
        raise AIAdapterError("AI 응답이 리스트가 아닙니다.")
    return [x for x in parsed if isinstance(x, dict)]


class CloudAIAdapter:
    """extract.AIAdapter 프로토콜 구현체 (OpenAI / Gemini / Claude 선택 지원)."""

    def __init__(
        self,
        provider: str,
        api_key: str,
        *,
        mode: str = "ambiguous_only",  # "ambiguous_only" | "all"
        privacy_config: Optional[PrivacyConfig] = None,
        timeout: float = 20.0,
        http_post: Callable[[str, dict[str, str], dict[str, Any], float], dict[str, Any]] = _default_http_post,
    ) -> None:
        self.provider = (provider or "openai").strip().lower()
        self.api_key = (api_key or "").strip()
        self.mode = mode
        self.privacy_config = privacy_config or PrivacyConfig()
        self.timeout = timeout
        self._http_post = http_post

    def _call_model(self, user_prompt: str) -> str:
        if not self.api_key:
            raise AIAdapterError("AI API 키가 비어 있습니다.")

        if self.provider == "openai":
            res = self._http_post(
                "https://api.openai.com/v1/chat/completions",
                {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                {
                    "model": "gpt-4o-mini",
                    "temperature": 0,
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                },
                self.timeout,
            )
            return str(res["choices"][0]["message"]["content"])

        if self.provider == "gemini":
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"gemini-2.5-flash:generateContent?key={self.api_key}"
            )
            res = self._http_post(
                url,
                {"Content-Type": "application/json"},
                {
                    "systemInstruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
                    "contents": [{"parts": [{"text": user_prompt}]}],
                    "generationConfig": {"temperature": 0},
                },
                self.timeout,
            )
            return str(res["candidates"][0]["content"]["parts"][0]["text"])

        if self.provider == "claude":
            res = self._http_post(
                "https://api.anthropic.com/v1/messages",
                {
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "Content-Type": "application/json",
                },
                {
                    "model": "claude-haiku-4-5-20251001",
                    "max_tokens": 512,
                    "system": _SYSTEM_PROMPT,
                    "messages": [{"role": "user", "content": user_prompt}],
                },
                self.timeout,
            )
            return str(res["content"][0]["text"])

        raise AIAdapterError(f"지원하지 않는 AI 제공사입니다: {self.provider}")

    def test_connection(self) -> str:
        """간단한 JSON 배열 응답을 요청해 API 키 유효성 검증."""
        raw = self._call_model("기준일: 2026-12-25\n제목: 테스트\n본문: 오늘도 좋은 하루 되세요.")
        _extract_json_array(raw)
        return f"{self.provider} 연결 정상"

    def _should_invoke(self, rule_todos: list[ExtractedTodo]) -> bool:
        if self.mode == "all":
            return True
        # ambiguous_only: 규칙이 '확인 필요' 또는 기한 미상으로 잡은 경우에만 호출(비용 최소)
        return any(t.needs_check or t.due_date is None for t in rule_todos)

    def refine(self, msg: RawMessage, rule_todos: list[ExtractedTodo]) -> list[ExtractedTodo]:
        if not self._should_invoke(rule_todos):
            return rule_todos

        # 민감어 포함 쪽지는 외부 AI 서버로 절대 전송하지 않고 로컬 규칙 결과를 유지
        if self.privacy_config.auto_downgrade_sensitive and contains_sensitive_keyword(
            f"{msg.title}\n{msg.message_text}", self.privacy_config
        ):
            logger.info("민감어 포함 쪽지(CM-%d) — AI 외부 전송을 건너뜁니다.", msg.message_key)
            return rule_todos

        base_date = msg.receive_dt.date() if msg.receive_dt else date.today()
        clean_title = strip_quoted_reply(msg.title)
        clean_body = strip_quoted_reply(msg.message_text)[:1500]
        prompt = f"기준일: {base_date.isoformat()}\n제목: {clean_title}\n본문:\n{clean_body}"

        raw = self._call_model(prompt)
        items = _extract_json_array(raw)
        norm_title = normalize_title(clean_title)
        update_kind = rule_todos[0].update_kind if rule_todos else "none"

        out: list[ExtractedTodo] = []
        for it in items:
            due_str = it.get("due_date")
            due_dt: Optional[date] = None
            if isinstance(due_str, str) and due_str.strip():
                try:
                    due_dt = date.fromisoformat(due_str.strip())
                except ValueError:
                    due_dt = None
            due_time = it.get("due_time")
            if not (isinstance(due_time, str) and re.fullmatch(r"\d{2}:\d{2}", due_time.strip())):
                due_time = None
            task = str(it.get("task_type") or "확인").strip()
            summary = str(it.get("summary") or norm_title).strip()[:60]
            phrase = " ".join(p for p in (due_dt.strftime("%m/%d") if due_dt else "기한미상", due_time, task) if p)
            out.append(
                ExtractedTodo(
                    message_key=msg.message_key,
                    due_date=due_dt,
                    due_time=due_time,
                    due_phrase=phrase,
                    task_type=task,
                    summary_line=summary,
                    normalized_title=norm_title,
                    confidence=0.9,
                    needs_check=bool(it.get("needs_check", False)),
                    update_kind=update_kind,
                    evidence_snippet=summary,
                )
            )
        return out

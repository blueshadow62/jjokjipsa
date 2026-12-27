"""쪽집사 설정 관리 (%LOCALAPPDATA%\\Jjokjipsa\\config.json) 및 시작 프로그램 등록."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, Optional

from app.models import PrivacyConfig, PrivacyMode
from app.state import get_default_data_dir

RealtimeFilter = Literal["all", "todo_only"]
AiMode = Literal["api", "cli"]
AiScope = Literal["ambiguous_only", "all"]


def get_default_config_path() -> Path:
    return get_default_data_dir() / "config.json"


@dataclass
class AppConfig:
    """사용자 설정 전체."""

    # 1. 쿨메신저 DB & 초기 부트스트랩
    db_path: str = ""
    bootstrap_lookback_days: int = 3
    poll_interval_sec: int = 60
    wal_check_sec: float = 2.0
    setup_completed: bool = False
    security_policy_acked: bool = False

    # 2. 채널 복수 선택
    enable_telegram_realtime: bool = True
    enable_telegram_briefing: bool = True
    enable_google_calendar: bool = False
    google_client_secret_path: str = ""
    google_calendar_id: str = "primary"               # "primary" 또는 특정 캘린더 ID (...group.calendar.google.com)
    calendar_review_prefix: bool = True               # 초기 1주 실전 검증용 [확인] 접두사

    # 3. 텔레그램 설정
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    telegram_realtime_filter: RealtimeFilter = "all"  # "all" | "todo_only"
    briefing_time: str = "17:20"                      # HH:MM (평일)
    briefing_send_when_empty: bool = True             # 0건이어도 생존 확인 발송
    enable_due_reminder: bool = True
    reminder_time: str = "08:30"                      # 당일 마감 리마인더 시각

    # 4. 전송 보안 수준 (텔레그램 / 캘린더)
    privacy_mode: PrivacyMode = "masked"              # "raw_full" | "masked" | "structured_only"
    calendar_privacy_mode: PrivacyMode = "structured_only"
    mask_sender_name: bool = False                    # False: 이름 포함, True: 부서명만
    auto_downgrade_sensitive: bool = True
    sensitive_keywords: list[str] = field(
        default_factory=lambda: list(PrivacyConfig().sensitive_keywords)
    )

    # 5. 선택 AI 요약 (기본 꺼짐)
    enable_ai: bool = False
    ai_provider: str = "openai"                       # openai | gemini | claude
    ai_api_key: str = ""
    ai_scope: AiScope = "ambiguous_only"              # "ambiguous_only" | "all"
    ai_mode: AiMode = "api"                           # "api" | "cli"(PC에 로그인된 로컬 CLI)
    ai_cli_provider: str = "claude_code"              # claude_code | codex | antigravity
    ai_cli_path: str = ""                             # 비어 있으면 자동 탐색
    ai_cli_model: str = ""                            # 비어 있으면 CLI 기본 모델

    # 6. Windows 실행 옵션
    start_with_windows: bool = False

    def to_privacy_config(self, for_calendar: bool = False) -> PrivacyConfig:
        return PrivacyConfig(
            mode=self.calendar_privacy_mode if for_calendar else self.privacy_mode,
            sensitive_keywords=list(self.sensitive_keywords),
            mask_sender_name=self.mask_sender_name,
            auto_downgrade_sensitive=self.auto_downgrade_sensitive,
        )


def load_config(path: Optional[Path] = None) -> AppConfig:
    cfg_path = Path(path) if path else get_default_config_path()
    if not cfg_path.is_file():
        return AppConfig()
    try:
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppConfig()
    except (OSError, json.JSONDecodeError):
        return AppConfig()

    # v1.0.0에서는 ai_mode가 호출 범위였다. 옛 값을 ai_scope로 옮긴다.
    if raw.get("ai_mode") in ("ambiguous_only", "all"):
        raw.setdefault("ai_scope", raw["ai_mode"])
        raw["ai_mode"] = "api"

    valid_keys = set(AppConfig.__dataclass_fields__.keys())
    filtered = {k: v for k, v in raw.items() if k in valid_keys}
    return AppConfig(**filtered)


def save_config(cfg: AppConfig, path: Optional[Path] = None) -> Path:
    cfg_path = Path(path) if path else get_default_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_suffix(".json.tmp")
    tmp_path.write_text(
        json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp_path, cfg_path)
    return cfg_path


# ---- Windows 시작 프로그램 등록 (HKCU\Software\Microsoft\Windows\CurrentVersion\Run) ----

_RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
_RUN_VALUE_NAME = "Jjokjipsa"


def get_autostart_command() -> str:
    """현재 실행 환경(PyInstaller .exe 또는 pythonw)에 맞는 시작 명령어 반환."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    python_exe = Path(sys.executable)
    pythonw = python_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else python_exe
    project_root = Path(__file__).resolve().parents[1]
    main_script = project_root / "app" / "main.py"
    return f'"{exe}" "{main_script}" --cwd "{project_root}"'


def set_windows_autostart(enabled: bool) -> tuple[bool, str]:
    """Windows 로그인 시 자동 실행 등록/해제."""
    try:
        import winreg  # type: ignore

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, _RUN_VALUE_NAME, 0, winreg.REG_SZ, get_autostart_command())
                return True, "Windows 시작 프로그램에 등록했습니다."
            try:
                winreg.DeleteValue(key, _RUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            return True, "Windows 시작 프로그램에서 해제했습니다."
    except Exception as exc:
        return False, f"시작 프로그램 설정 실패: {exc}"

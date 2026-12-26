"""쪽집사 진입점: 단일 실행 확인 → 첫 실행 마법사 → 감시 서비스 → 트레이(또는 미니 상태 창).

사용: python -m app.main [--setup] [--reauth] [--cwd 폴더] [--check-import]
"""

from __future__ import annotations

import argparse
import ctypes
import io
import logging
import os
import queue
import sys
import threading
import traceback
import webbrowser
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

if not __package__ and not getattr(sys, "frozen", False):
    # 'python app/main.py'로 직접 실행하면 프로젝트 폴더가 검색 경로에 없다.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tkinter as tk
from tkinter import messagebox, ttk

from PIL import ImageTk

from app import APP_DISPLAY_NAME, __version__, dry_run, theme, ui
from app.collect import DBLockedError, compute_bootstrap_cursor
from app.config import AppConfig, load_config, set_windows_autostart
from app.notify_telegram import TelegramError, TelegramNotifier
from app.service import JjokjipsaService, TickResult
from app.state import get_default_data_dir
from app.sync_google import get_default_token_path, run_oauth_loopback_flow
from app.ui import create_tray_image
from app.updater import (
    ReleaseInfo,
    UpdateError,
    check_for_update,
    download_and_verify,
    launch_self_replace,
)

try:
    import pystray
except Exception:  # 미설치(ImportError)뿐 아니라 트레이를 쓸 수 없는 환경에서도 미니 창으로 동작한다.
    pystray = None  # type: ignore[assignment]

logger = logging.getLogger("app.main")

MUTEX_NAME = "Local\\JjokjipsaSingleInstance"
ERROR_ALREADY_EXISTS = 183
DRY_RUN_DAYS = 30
_COMMAND_POLL_MS = 150
_HEALTH_CHECK_MS = 30_000


# ---- 아이콘 ----


def save_app_icon(path: str | Path) -> Path:
    """배포 빌드(build_exe.ps1)가 쓰는 여러 크기의 .ico 파일을 저장한다."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    create_tray_image(256).save(target, format="ICO", sizes=[(s, s) for s in (16, 24, 32, 48, 64, 128, 256)])
    return target


# ---- 로그 ----


class _SafeFormatter(logging.Formatter):
    """예외 메시지를 빼고 종류와 위치를 적는다. 예외 메시지에는 쪽지 원문이나 봇 토큰이 섞일 수 있다."""

    def formatException(self, ei: Any) -> str:
        frames = "".join(traceback.format_tb(ei[2]))
        return f"{frames}{ei[0].__name__ if ei[0] else '알 수 없는 오류'} (메시지 생략)"


def setup_logging() -> Optional[Path]:
    log_path = get_default_data_dir() / "logs" / "app.log"
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    except OSError:
        return None  # 로그를 못 써도 알림 기능은 동작해야 한다.
    handler.setFormatter(_SafeFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root_logger = logging.getLogger()
    root_logger.addHandler(handler)
    root_logger.setLevel(logging.WARNING)
    logging.getLogger("app").setLevel(logging.INFO)

    sys.excepthook = lambda *ei: logger.critical("처리하지 못한 오류", exc_info=ei)
    threading.excepthook = lambda a: logger.error(
        "스레드 오류: %s",
        a.thread.name if a.thread else "?",
        exc_info=(a.exc_type, a.exc_value or a.exc_type(), a.exc_traceback),
    )
    return log_path


# ---- 단일 실행 ----


class SingleInstance:
    """이름 있는 뮤텍스(Windows가 관리하는 '사용 중' 표지)로 중복 실행을 막는다."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        # windll.GetLastError()는 ctypes 내부 호출에 값이 덮일 수 있어 use_last_error를 쓴다.
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        self._kernel32.CreateMutexW.restype = ctypes.c_void_p
        self._kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self._handle = self._kernel32.CreateMutexW(None, False, name)
        self.already_running = ctypes.get_last_error() == ERROR_ALREADY_EXISTS

    def release(self) -> None:
        if self._handle:
            self._kernel32.CloseHandle(self._handle)
            self._handle = None


# ---- 서비스 연결 ----


class _SafeNotifier(TelegramNotifier):
    """응답 시간 초과 같은 오류도 TelegramError로 바꾼다.

    서비스는 TelegramError를 처리한다. 다른 오류가 브리핑 단계에서 나면 감시 스레드가 끝난다.
    """

    def _call(self, method: str, payload: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        try:
            return super()._call(method, payload)
        except TelegramError:
            raise
        except Exception as exc:
            raise TelegramError(f"네트워크 오류: {type(exc).__name__}") from None


def _make_notifier(cfg: AppConfig) -> Optional[TelegramNotifier]:
    if cfg.telegram_bot_token and cfg.telegram_chat_id:
        return _SafeNotifier(cfg.telegram_bot_token, cfg.telegram_chat_id)
    return None


class AppService(JjokjipsaService):
    """메뉴의 '지금 확인'과 감시 스레드가 겹쳐 같은 쪽지를 두 번 보내지 않게 한다."""

    def __init__(self, config: AppConfig, **kwargs: Any) -> None:
        super().__init__(config, notifier_factory=_make_notifier, **kwargs)
        self._run_lock = threading.Lock()
        self._db_changed = False
        # 마지막 구글 인증 오류와 그때의 토큰 파일 시각. 감시 스레드가 쓰고 메인 스레드가 읽는다.
        self.auth_problem: Optional[tuple[str, float]] = None

    def update_config(self, config: AppConfig) -> None:
        # 쪽지 번호는 DB마다 따로 매긴다. 옛 번호를 그대로 쓰면 새 DB의 옛 쪽지가 한꺼번에
        # 발송되거나 새 쪽지가 빠질 수 있다.
        if os.path.normcase(config.db_path) != os.path.normcase(self.config.db_path):
            self._db_changed = True
        super().update_config(config)

    def run_once(self, **kwargs: Any) -> TickResult:
        with self._run_lock:
            if self._db_changed and Path(self.config.db_path).is_file():
                try:
                    cursor = compute_bootstrap_cursor(
                        Path(self.config.db_path), lookback_days=self.config.bootstrap_lookback_days
                    )
                except DBLockedError:
                    return TickResult(error="DB 잠금(다음 주기 재시도)")
                self.store.set_last_message_key(cursor)
                self._db_changed = False
                logger.info("DB 변경 — 시작 위치를 다시 정했습니다.")
            res = super().run_once(**kwargs)
            if res.auth_error:
                self.auth_problem = (res.auth_error, _google_token_mtime())
            return res


def _google_token_mtime() -> float:
    try:
        return get_default_token_path().stat().st_mtime
    except OSError:
        return 0.0


def describe_tick(res: TickResult) -> str:
    """'지금 확인' 결과를 알림 문구로 바꾼다."""
    text = f"새 쪽지 {res.new_messages}건, 할 일 {res.new_todos}건"
    if res.calendar_synced:
        text += f", 캘린더 {res.calendar_synced}건"
    if res.calendar_failed:
        text += f" (캘린더 등록 실패 {res.calendar_failed}건, 다음 확인 때 재시도)"
    if res.auth_error:
        text += "\n구글 캘린더는 다시 로그인해야 등록됩니다."
    return text


def create_dry_run_report(db_path: str) -> Path:
    """최근 30일 모의고사 HTML을 만들고 경로를 돌려준다."""
    start, end = dry_run.resolve_range(DRY_RUN_DAYS, None, None)
    out = get_default_data_dir() / "reports" / f"dry_run_{start}_{end}.html"
    code = dry_run.main(
        ["--start", start.isoformat(), "--end", end.isoformat(), "--db", db_path, "--out", str(out)]
    )
    if code != 0:
        raise FileNotFoundError("쿨메신저 DB 파일을 찾을 수 없습니다.")
    return out


# ---- 앱 ----


class JjokjipsaApp:
    """화면은 모두 메인 스레드에서 다룬다. 트레이 스레드는 명령을 큐에 넣는다."""

    def __init__(self, root: tk.Tk, cfg: AppConfig) -> None:
        self.root = root
        self.cfg = cfg
        self.service = AppService(cfg)
        self._commands: queue.Queue[Callable[[], None]] = queue.Queue()
        self._busy: set[str] = set()
        self._settings: Optional[ui.SettingsDialog] = None
        self._icon: Any = None
        self._shown_status = ""
        self._status_var: Optional[tk.StringVar] = None
        self._badge: Optional[ttk.Label] = None
        self._pause_btn: Optional[ttk.Button] = None
        self._quitting = False
        self._warned_auth: Optional[tuple[str, float]] = None

    def run(self) -> None:
        self.service.start()
        if not self._start_tray():
            self._build_mini_window()
        self.root.after(_COMMAND_POLL_MS, self._tick)
        self.root.after(_HEALTH_CHECK_MS, self._check_health)
        self.root.after(15_000, self.check_updates_silent)
        self.root.mainloop()

    # 상태

    def status_text(self) -> str:
        return "일시정지됨" if self.service.is_paused else self.service.last_status

    def _badge_look(self) -> tuple[str, str]:
        """상태 배지의 문구와 스타일. 정상으로 확인된 상태가 아니면 '주의'로 보인다."""
        if self.service.is_paused:
            return "● 일시정지", "BadgeNeutral.TLabel"
        if self.service.last_status.startswith(("실행 중", "정상", "대기 중")):
            return "● 실행 중", "BadgeOk.TLabel"
        return "● 주의", "BadgeWarn.TLabel"

    def _pause_label(self) -> str:
        return "재개" if self.service.is_paused else "일시정지"

    def _tick(self) -> None:
        while not self._quitting:
            try:
                command = self._commands.get_nowait()
            except queue.Empty:
                break
            try:
                command()
            except Exception:
                logger.exception("메뉴 명령 실행 오류")
        if self._quitting:
            return
        status = self.status_text()
        if status != self._shown_status:
            self._shown_status = status
            self._refresh_status(status)
        self._warn_auth_once()
        self.root.after(_COMMAND_POLL_MS, self._tick)

    def _warn_auth_once(self) -> None:
        """구글 재인증 안내를 한 번 띄운다.

        감시 스레드는 매분 같은 오류를 낸다. 오류 문구와 토큰 파일이 그대로면 다시 알리지 않고,
        다시 로그인한 뒤(토큰 파일이 바뀐 뒤) 생긴 오류는 새로 알린다.
        """
        problem = self.service.auth_problem
        if problem is None or problem == self._warned_auth:
            return
        self._warned_auth = problem
        text = (
            f"구글 캘린더에 다시 로그인해야 합니다.\n{problem[0]}\n\n"
            "'설정 열기' → '알림 / 채널'에서 '구글 계정 로그인'을 누르십시오.\n"
            "로그인할 때까지 캘린더 등록이 멈춥니다."
        )
        # 대화 상자가 떠 있는 동안에도 트레이 메뉴가 동작하도록 _tick 밖에서 띄운다.
        self.root.after(0, lambda: self._notify(text, error=True))

    def _refresh_status(self, status: str) -> None:
        if self._icon is not None:
            try:
                self._icon.title = f"{APP_DISPLAY_NAME} · {status}"[:120]  # Windows 툴팁 한도 127자
                self._icon.update_menu()
            except Exception:
                logger.warning("트레이 상태 갱신 실패")
        if self._status_var is not None:
            self._status_var.set(f"상태: {status}")
        if self._badge is not None:
            text, style = self._badge_look()
            self._badge.configure(text=text, style=style)
        if self._pause_btn is not None:
            self._pause_btn.configure(text=self._pause_label())

    def _check_health(self) -> None:
        if self._quitting:
            return
        # 감시 스레드가 살아 있으면 start()는 아무 일도 하지 않는다. 예외로 끝났으면 다시 시작한다.
        self.service.start()
        self.root.after(_HEALTH_CHECK_MS, self._check_health)

    # 트레이 / 미니 창

    def _start_tray(self) -> bool:
        if pystray is None:
            return False

        def post(command: Callable[[], None]) -> Callable[[Any, Any], None]:
            return lambda icon, item: self._commands.put(command)

        item = pystray.MenuItem
        try:
            self._icon = pystray.Icon(
                "Jjokjipsa",
                create_tray_image(),
                APP_DISPLAY_NAME,
                pystray.Menu(
                    item(lambda _i: f"상태: {self.status_text()}", None, enabled=False),
                    pystray.Menu.SEPARATOR,
                    item("지금 확인", post(self.check_now)),
                    item("브리핑 지금 보내기", post(self.send_briefing)),
                    item("30일 모의고사 열기", post(self.open_dry_run)),
                    item("업데이트 확인", post(self.check_updates_manual)),
                    pystray.Menu.SEPARATOR,
                    item("설정 열기", post(self.open_settings), default=True),
                    item(lambda _i: self._pause_label(), post(self.toggle_pause)),
                    item("종료", post(self.quit)),
                ),
            )
            self._icon.run_detached()
            self.root.after(
                800,
                lambda: self._notify(
                    "작업 표시줄 숨겨진 아이콘(트레이)에서 실행 중입니다. 우클릭 또는 더블클릭으로 설정을 열 수 있습니다."
                ),
            )
            return True
        except Exception:
            logger.exception("트레이 아이콘 시작 실패 — 미니 상태 창을 사용합니다.")
            self._icon = None
            return False

    def _build_mini_window(self) -> None:
        self.root.title(APP_DISPLAY_NAME)
        self.root.resizable(False, False)
        self.root.configure(background=theme.COLOR["bg_canvas"])
        gap, edge = ui._px(self.root, 8), ui._px(self.root, theme.SPACE["250"])
        card = theme.make_card(self.root)
        card.pack(padx=edge, pady=edge)
        body: ttk.Frame = card.body  # type: ignore[attr-defined]
        for column in (0, 1):
            body.columnconfigure(column, weight=1, uniform="half", minsize=ui._px(self.root, 160))

        head = ttk.Frame(body, style="Card.TFrame")
        head.grid(row=0, column=0, columnspan=2, sticky="ew")
        ui.brand_header(head, APP_DISPLAY_NAME, icon_size=40).pack(side="left")
        text, style = self._badge_look()
        self._badge = ttk.Label(head, text=text, style=style)
        self._badge.pack(side="right")
        self._status_var = tk.StringVar(self.root, f"상태: {self.status_text()}")
        ttk.Label(
            body, textvariable=self._status_var, style="Note.TLabel", wraplength=ui._px(self.root, 320), justify="left"
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(gap, gap * 2))

        def add(text: str, command: Callable[[], None], row: int, column: int, span: int = 1, kind: str = "Secondary") -> ttk.Button:
            button = ttk.Button(body, text=text, command=command, style=f"{kind}.TButton")
            left = gap // 2 if column else 0
            right = 0 if column or span == 2 else gap // 2
            button.grid(row=row, column=column, columnspan=span, sticky="ew", padx=(left, right), pady=(0, gap))
            return button

        add("지금 확인", self.check_now, 2, 0, span=2, kind="Primary")
        add("브리핑 보내기", self.send_briefing, 3, 0)
        add("30일 모의고사", self.open_dry_run, 3, 1)
        add("설정 열기", self.open_settings, 4, 0)
        self._pause_btn = add(self._pause_label(), self.toggle_pause, 4, 1)
        ui.divider(body).grid(row=5, column=0, columnspan=2, sticky="ew", pady=(gap, gap * 2))
        add("창 최소화", self.root.iconify, 6, 0).grid_configure(pady=0)
        add("종료", self.quit, 6, 1).grid_configure(pady=0)
        self.root.protocol("WM_DELETE_WINDOW", self._confirm_close)
        self.root.deiconify()

    def _confirm_close(self) -> None:
        if messagebox.askokcancel(
            APP_DISPLAY_NAME, "창을 닫으면 알림이 멈춥니다. 종료합니까?\n계속 쓰려면 창을 최소화하십시오.", parent=self.root
        ):
            self.quit()

    def _notify(self, text: str, *, error: bool = False) -> None:
        """성공은 트레이 알림으로, 오류는 놓치지 않도록 대화 상자로 알린다."""
        if self._icon is not None and not error:
            try:
                self._icon.notify(text, APP_DISPLAY_NAME)
                return
            except Exception:
                logger.warning("트레이 알림 실패")
        (messagebox.showwarning if error else messagebox.showinfo)(APP_DISPLAY_NAME, text)

    # 명령

    def _run_task(self, name: str, work: Callable[[], Any], on_ok: Callable[[Any], None]) -> None:
        if name in self._busy:
            return
        self._busy.add(name)

        def done(value: Any, error: Optional[BaseException]) -> None:
            self._busy.discard(name)
            if self._quitting:
                return
            if error is not None:
                logger.error("%s 실패", name, exc_info=(type(error), error, error.__traceback__))
                self._notify(f"'{name}'을(를) 마치지 못했습니다 ({type(error).__name__}).", error=True)
            else:
                on_ok(value)

        ui.run_in_background(self.root, work, done)

    def check_now(self) -> None:
        def on_ok(res: TickResult) -> None:
            # 인증 오류는 _warn_auth_once가 대화 상자로 알리므로 여기서는 수집 결과를 보여 준다.
            if res.error and not res.auth_error:
                self._notify(res.error, error=True)
            else:
                self._notify(describe_tick(res))

        self._run_task("지금 확인", self.service.run_once, on_ok)

    def send_briefing(self) -> None:
        cfg = self.cfg
        if not (cfg.enable_telegram_briefing and cfg.telegram_bot_token and cfg.telegram_chat_id):
            self._notify("설정에서 '텔레그램 일일 브리핑'을 켜고 텔레그램을 연결하십시오.", error=True)
            return

        def on_ok(res: TickResult) -> None:
            if res.briefing_sent:
                self._notify("브리핑을 보냈습니다.")
            else:
                self._notify(res.error or "브리핑을 보내지 못했습니다. 인터넷과 텔레그램 설정을 확인하십시오.", error=True)

        self._run_task("브리핑 지금 보내기", lambda: self.service.run_once(force_briefing=True), on_ok)

    def open_dry_run(self) -> None:
        db_path = self.cfg.db_path

        def on_ok(path: Path) -> None:
            if not webbrowser.open(path.as_uri()):
                self._notify(f"리포트를 만들었습니다. 직접 여십시오.\n{path}", error=True)

        self._run_task("30일 모의고사", lambda: create_dry_run_report(db_path), on_ok)

    def open_settings(self) -> None:
        if self._settings is not None and self._settings.winfo_exists():
            self._settings.deiconify()
            self._settings.lift()
            self._settings.focus_force()
            return
        self._settings = ui.SettingsDialog(
            self.root, self.cfg, self._apply_config, on_update_found=self._prompt_update
        )

    def _apply_config(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.service.update_config(cfg)
        logger.info("설정을 저장하고 적용했습니다.")

    def toggle_pause(self) -> None:
        self.service.set_paused(not self.service.is_paused)

    def check_updates_silent(self) -> None:
        """시작 직후 1회 조용히 최신 릴리스를 확인하고, 새 버전이 있을 때만 안내한다."""
        if self._quitting or "업데이트 확인" in self._busy:
            return
        self._busy.add("업데이트 확인")

        def done(result: Any, error: Optional[BaseException]) -> None:
            self._busy.discard("업데이트 확인")
            if self._quitting or error is not None or result is None:
                return
            self._prompt_update(result)

        ui.run_in_background(self.root, check_for_update, done)

    def check_updates_manual(self) -> None:
        """사용자가 트레이 메뉴에서 직접 업데이트를 확인할 때 실행한다."""
        def on_ok(release: Optional[ReleaseInfo]) -> None:
            if release is None:
                self._notify(f"현재 최신 버전(v{__version__})을 사용 중입니다.")
                return
            self._prompt_update(release)

        self._run_task("업데이트 확인", check_for_update, on_ok)

    def _prompt_update(self, release: ReleaseInfo) -> None:
        notes = release.body.strip()
        if len(notes) > 280:
            notes = notes[:280].rstrip() + "…"
        summary = f"\n\n[변경 사항]\n{notes}" if notes else ""
        if getattr(sys, "frozen", False):
            tail = "\n\n지금 바로 내려받아 업데이트할까요?\n(SHA-256 검증 후 자동으로 재실행됩니다.)"
        else:
            tail = "\n\nGitHub 릴리스 페이지를 브라우저로 열까요?"
        parent = self._settings if (self._settings is not None and self._settings.winfo_exists()) else None
        if not messagebox.askyesno(
            f"{APP_DISPLAY_NAME} 업데이트",
            f"새 버전 v{release.version}이 출시되었습니다. (현재 v{__version__}){summary}{tail}",
            parent=parent,
        ):
            return
        if not getattr(sys, "frozen", False):
            webbrowser.open(release.html_url)
            return
        self._apply_update(release)

    def _apply_update(self, release: ReleaseInfo) -> None:
        self._notify(f"v{release.version} 업데이트 파일을 내려받고 무결성을 검증하는 중입니다…")

        def work() -> Path:
            return download_and_verify(release)

        def on_ok(new_exe: Path) -> None:
            try:
                launch_self_replace(new_exe)
            except Exception as exc:
                logger.warning("자동 교체 실행 실패: %s", type(exc).__name__)
                self._notify(
                    f"자동 교체를 시작하지 못했습니다. 릴리스 페이지에서 직접 내려받으십시오.\n{release.html_url}",
                    error=True,
                )
                return
            self.quit()

        self._run_task("업데이트 적용", work, on_ok)

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        if self._icon is not None:
            try:
                self._icon.stop()
            except Exception:
                logger.warning("트레이 아이콘 종료 실패")
        self.service.stop()
        logger.info("종료")
        self.root.destroy()


# ---- 실행 ----


def _self_check() -> int:
    """창·로그·설정 파일을 만들지 않고 import와 아이콘 생성을 점검한다."""
    image = create_tray_image()
    if image.size != (64, 64) or image.getbbox() is None:
        print("아이콘 생성 실패")
        return 1
    for fmt in ("PNG", "ICO"):
        image.save(io.BytesIO(), format=fmt)
    tray = "pystray 트레이" if pystray is not None else "미니 상태 창 (pystray 없음)"
    print(f"{APP_DISPLAY_NAME} {__version__} 자가 점검 정상 · 화면 방식: {tray}")
    return 0


def _reauth() -> int:
    """저장된 OAuth 파일로 구글 로그인만 다시 하고 끝낸다."""

    def report(text: str, *, error: bool = False) -> None:
        if sys.stdout is not None:
            print(text)
            return
        # 배포용 exe와 pythonw에는 콘솔이 없어 print가 보이지 않는다.
        root = ui.create_root()
        (messagebox.showwarning if error else messagebox.showinfo)(APP_DISPLAY_NAME, text, parent=root)
        root.destroy()

    secret = load_config().google_client_secret_path.strip()
    if not secret:
        report("OAuth 파일이 설정되지 않았습니다. 설정의 '알림 / 채널'에서 client_secret.json을 지정하십시오.", error=True)
        return 1
    if sys.stdout is not None:
        print("브라우저에서 구글 계정으로 로그인하십시오. 3분 안에 마쳐야 합니다.", flush=True)
    try:
        run_oauth_loopback_flow(Path(secret))  # 반환값에는 토큰이 있으므로 출력하지 않는다.
    except Exception as exc:
        report(ui.describe_google_error(exc), error=True)
        return 1
    report("구글 인증을 갱신했습니다.")
    return 0


def _parse_args(argv: Optional[Sequence[str]]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m app.main", description="쪽집사")
    parser.add_argument("--cwd", type=Path, help="작업 폴더 (자동 실행 등록에서 사용)")
    parser.add_argument("--setup", action="store_true", help="첫 실행 마법사를 다시 실행")
    parser.add_argument("--reauth", action="store_true", help="구글 캘린더 인증만 갱신하고 종료")
    parser.add_argument("--check-import", action="store_true", help="화면 없이 자가 점검하고 종료")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    if args.cwd and args.cwd.is_dir():
        os.chdir(args.cwd)
    if args.check_import:
        return _self_check()
    if args.reauth:
        # 단일 실행 확인보다 먼저 처리한다. 실행 중인 쪽집사는 다음 확인 때 새 토큰을 읽는다.
        return _reauth()

    instance = SingleInstance()
    try:
        try:
            # 작업 표시줄에서 python.exe 대신 쪽집사 아이콘으로 묶이게 한다.
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Jjokjipsa.App")
        except (AttributeError, OSError):
            pass
        root = ui.create_root()
        window_icon = ImageTk.PhotoImage(create_tray_image(), master=root)
        root.iconphoto(True, window_icon)

        if instance.already_running:
            messagebox.showinfo(APP_DISPLAY_NAME, "쪽집사가 이미 실행 중입니다.\n작업 표시줄이나 트레이 아이콘을 확인하십시오.")
            root.destroy()
            return 0

        setup_logging()
        root.report_callback_exception = lambda *ei: logger.error("화면 오류", exc_info=ei)
        logger.info("시작 (버전 %s)", __version__)

        cfg = load_config()
        if args.setup or not cfg.setup_completed:
            result = ui.run_setup_wizard(root, cfg)
            if result is None:
                logger.info("첫 실행 설정 취소")
                root.destroy()
                return 0
            cfg = result

        if cfg.start_with_windows and getattr(sys, "frozen", False):
            # .exe를 다른 폴더로 옮겨 실행한 경우에도 시작 프로그램 경로를 최신 위치로 맞춘다.
            set_windows_autostart(True)

        try:
            app = JjokjipsaApp(root, cfg)
        except Exception:
            logger.exception("서비스 준비 실패")
            messagebox.showerror(APP_DISPLAY_NAME, "상태 저장소를 열지 못해 시작할 수 없습니다.\n로그 파일을 확인하십시오.")
            root.destroy()
            return 1
        app.run()
        return 0
    finally:
        instance.release()


if __name__ == "__main__":
    raise SystemExit(main())

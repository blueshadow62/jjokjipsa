"""쪽집사 첫 실행 마법사와 설정 창 (tkinter + ttk)."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import queue
import re
import threading
import tkinter as tk
import webbrowser
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, font as tkfont, messagebox, ttk
from typing import Any, Callable, Optional

from PIL import Image, ImageDraw, ImageTk

from app import APP_COPYRIGHT, APP_DISCLAIMER, APP_DISPLAY_NAME, GITHUB_REPO, __version__, theme
from app.updater import check_for_update
from app.ai_adapter import (
    AIAdapterError,
    CloudAIAdapter,
    LocalCLIAdapter,
    detect_cli_executable,
    is_valid_cli_model,
)
from app.config import AppConfig, save_config, set_windows_autostart
from app.discovery import check_db_compatibility, find_coolmsg_dbs
from app.models import DBInfo, PrivacyConfig
from app.notify_telegram import TelegramError, TelegramNotifier
from app.state import StateStore, get_default_data_dir
from app.sync_google import (
    GoogleAuthError,
    GoogleCalendarClient,
    GoogleCalendarError,
    get_default_token_path,
    move_synced_todos,
    run_oauth_loopback_flow,
)
from app.usage_notice import write_usage_notice

logger = logging.getLogger(__name__)

_PAD = theme.SPACE["300"]  # 카드 바깥 간격. 카드 안쪽 여백(20)보다 작으면 안 된다.
_POLL_MS = 80
_TOKEN_RE = re.compile(r"\d{5,}:[A-Za-z0-9_-]{20,}")
_CHAT_ID_RE = re.compile(r"-?\d+")
_GOOGLE_SECRET_RE = re.compile(r"ya29\.[\w.-]+|1//[\w-]+|GOCSPX-[\w-]+")
_HHMM_RE = re.compile(r"(\d{1,2}):(\d{2})")

_AI_PROVIDERS = {"openai": "OpenAI", "gemini": "Google Gemini", "claude": "Anthropic Claude"}
_AI_CLIS = {
    "claude_code": "Claude Code (claude)", "codex": "Codex CLI (codex)", "antigravity": "Antigravity (agy)"
}
_AI_NOTES = {
    "api": "AI를 적용하는 쪽지의 제목과 본문은 위의 보안 수준과 관계없이 가리지 않은 원문으로 "
    "선택한 제공사에 전송됩니다. 학교 지침을 확인한 뒤 사용하십시오.",
    "cli": "이 PC에 설치하고 로그인한 AI 프로그램을 사용합니다. AI를 적용하는 쪽지는 이름·연락처 등 "
    "알려진 형식의 개인정보를 가린 뒤 그 프로그램의 회사 서버로 전송됩니다. 학교 지침을 확인한 뒤 사용하십시오.",
}

_GOOGLE_CREDENTIALS_URL = "https://console.cloud.google.com/apis/credentials"
_GOOGLE_CALENDAR_API_URL = "https://console.cloud.google.com/apis/library/calendar-json.googleapis.com"
_GOOGLE_OAUTH_GUIDE_URL = "https://developers.google.com/workspace/guides/create-credentials?hl=ko#desktop-app"

_WM_DROPFILES = 0x0233
_WM_NCDESTROY = 0x0082
_DND_SUBCLASS_ID = 0x4A4A
_LRESULT = ctypes.c_ssize_t
_UINT_PTR = ctypes.c_size_t
_DWORD_PTR = ctypes.c_size_t
_SUBCLASSPROC = ctypes.WINFUNCTYPE(
    _LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM, _UINT_PTR, _DWORD_PTR
)
_DND_REFS: dict[int, Any] = {}
_DND_DLLS: Optional[tuple[Any, Any]] = None


def _get_dnd_dlls() -> Optional[tuple[Any, Any]]:
    global _DND_DLLS
    if _DND_DLLS is not None:
        return _DND_DLLS
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        comctl32 = ctypes.WinDLL("comctl32", use_last_error=True)
        shell32.DragAcceptFiles.argtypes = [wintypes.HWND, wintypes.BOOL]
        shell32.DragQueryFileW.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
        shell32.DragQueryFileW.restype = wintypes.UINT
        shell32.DragFinish.argtypes = [wintypes.HANDLE]
        comctl32.SetWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, _UINT_PTR, _DWORD_PTR]
        comctl32.SetWindowSubclass.restype = wintypes.BOOL
        comctl32.RemoveWindowSubclass.argtypes = [wintypes.HWND, _SUBCLASSPROC, _UINT_PTR]
        comctl32.RemoveWindowSubclass.restype = wintypes.BOOL
        comctl32.DefSubclassProc.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        comctl32.DefSubclassProc.restype = _LRESULT
        _DND_DLLS = (shell32, comctl32)
        return _DND_DLLS
    except Exception:
        logger.warning("드래그앤드랍 Win32 초기화 실패")
        return None


def _enable_file_drop(widget: tk.Misc, on_drop: Callable[[list[str]], None]) -> None:
    """Windows 탐색기 파일 드래그앤드랍(WM_DROPFILES)을 위젯에 연결한다."""
    dlls = _get_dnd_dlls()
    if dlls is None:
        return
    shell32, comctl32 = dlls
    installed_hwnd: list[int] = []

    def attach(_event: Any = None) -> None:
        if installed_hwnd:
            return
        try:
            hwnd = int(widget.winfo_id())
        except tk.TclError:
            return
        if not hwnd or hwnd in _DND_REFS:
            return

        def proc(h: int, msg: int, wp: int, lp: int, sid: int, ref: int) -> int:
            if msg == _WM_DROPFILES:
                hdrop = wintypes.HANDLE(wp)
                paths: list[str] = []
                try:
                    count = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    for i in range(count):
                        length = shell32.DragQueryFileW(hdrop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(length + 1)
                        shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                        if buf.value:
                            paths.append(buf.value)
                finally:
                    shell32.DragFinish(hdrop)
                if paths:
                    try:
                        widget.after(0, lambda ps=paths: on_drop(ps))
                    except tk.TclError:
                        pass
                return 0
            if msg == _WM_NCDESTROY:
                cb = _DND_REFS.pop(h, None)
                if cb is not None:
                    comctl32.RemoveWindowSubclass(h, cb, sid)
            return int(comctl32.DefSubclassProc(h, msg, wp, lp))

        cproc = _SUBCLASSPROC(proc)
        shell32.DragAcceptFiles(hwnd, True)
        if comctl32.SetWindowSubclass(hwnd, cproc, _DND_SUBCLASS_ID, 0):
            _DND_REFS[hwnd] = cproc
            installed_hwnd.append(hwnd)

    def detach(_event: Any = None) -> None:
        if not installed_hwnd:
            return
        hwnd = installed_hwnd.pop()
        cb = _DND_REFS.pop(hwnd, None)
        if cb is not None:
            try:
                comctl32.RemoveWindowSubclass(hwnd, cb, _DND_SUBCLASS_ID)
            except Exception:
                pass

    widget.bind("<Map>", attach, add="+")
    widget.bind("<Destroy>", detach, add="+")
    if widget.winfo_ismapped():
        attach()


# ---- 공통 도우미 ----


def enable_high_dpi() -> None:
    """고해상도 화면에서 글자가 흐려지지 않게 한다. Tk 창을 만들기 전에 불러야 한다."""
    # 시스템 단위(1)를 쓴다. Tk는 모니터를 옮길 때 배율을 다시 계산하지 않으므로
    # 모니터 단위(2)로 두면 배율이 다른 보조 모니터에서 창 크기가 어긋난다.
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except (AttributeError, OSError):
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass


def create_root() -> tk.Tk:
    """숨은 루트 창을 만들고 Profile C 테마를 적용한다."""
    enable_high_dpi()
    root = tk.Tk()
    root.withdraw()
    root.title(APP_DISPLAY_NAME)
    _fit_theme(root, theme.apply_theme(root))
    return root


def _px(widget: tk.Misc, value: int) -> int:
    """96dpi 기준 픽셀을 현재 화면 배율로 바꾼다."""
    return theme.px(widget, value)


# ---- 그림 (ttk는 둥근 모서리를 그리지 못하므로 테마 색으로 그림을 만들어 쓴다) ----

_SCALE = 4  # 크게 그린 뒤 줄여서 가장자리를 매끄럽게 한다.


def _rounded_image(
    root: tk.Misc, size: int, radius: int, fill: str, border: str, *, line: int = 1, gap: int = 0, mark: str = ""
) -> ImageTk.PhotoImage:
    """둥근 사각형 그림. gap은 오른쪽 투명 여백, mark는 안쪽 표시('check' 또는 'dot')이다."""
    k = _SCALE
    img = Image.new("RGBA", ((size + gap) * k, size * k), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle(
        (0, 0, size * k - 1, size * k - 1), radius=radius * k, fill=fill, outline=border, width=line * k
    )
    unit = size * k / 16
    if mark == "check":
        points = [(3.8 * unit, 8.4 * unit), (6.8 * unit, 11.2 * unit), (12.2 * unit, 5.2 * unit)]
        draw.line(points, fill=theme.COLOR["text_inverse"], width=round(1.8 * unit), joint="curve")
    elif mark == "dot":
        draw.ellipse((5 * unit, 5 * unit, 11 * unit, 11 * unit), fill=theme.COLOR["text_inverse"])
    photo = ImageTk.PhotoImage(img.resize((size + gap, size), Image.Resampling.LANCZOS), master=root)
    _keep_image(root, photo)
    return photo


def _keep_image(widget: tk.Misc, photo: ImageTk.PhotoImage) -> None:
    """Tk는 그림을 붙잡아 두지 않는다. 참조가 없으면 그림이 화면에서 사라진다."""
    widget.__dict__.setdefault("_jj_images", []).append(photo)


def create_tray_image(size: int = 64) -> Image.Image:
    """나비넥타이를 맨 쪽지 아이콘을 그린다."""
    scale = _SCALE
    img = Image.new("RGBA", (64 * scale, 64 * scale), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    def pts(*points: tuple[float, float]) -> list[tuple[float, float]]:
        return [(x * scale, y * scale) for x, y in points]

    ink, paper, fold, red, dark_red = "#334155", "#fff7d6", "#f2d98b", "#d92d20", "#912018"
    # 쪽지 (오른쪽 위 모서리가 접힌 종이)
    sheet = pts((9, 4), (43, 4), (55, 16), (55, 60), (9, 60))
    draw.polygon(sheet, fill=paper)
    draw.line(sheet + sheet[:1], fill=ink, width=3 * scale, joint="curve")
    corner = pts((43, 4), (43, 16), (55, 16))
    draw.polygon(corner, fill=fold)
    draw.line(corner, fill=ink, width=2 * scale, joint="curve")
    # 글줄
    draw.line(pts((17, 15), (35, 15)), fill="#94a3b8", width=3 * scale)
    draw.line(pts((17, 24), (47, 24)), fill="#94a3b8", width=3 * scale)
    # 나비넥타이
    for wing in (pts((32, 42), (13, 32), (13, 52)), pts((32, 42), (51, 32), (51, 52))):
        draw.polygon(wing, fill=red)
        draw.line(wing + wing[:1], fill=dark_red, width=2 * scale, joint="curve")
    draw.rounded_rectangle(pts((27, 36), (37, 48)), radius=3 * scale, fill=dark_red)
    return img.resize((size, size), Image.Resampling.LANCZOS)


def brand_header(parent: tk.Misc, text: str, *, icon_size: int = 28) -> ttk.Frame:
    """쪽지 아이콘과 제목을 나란히 둔 흰색 머리글."""
    frame = ttk.Frame(parent, style="Header.TFrame")
    photo = ImageTk.PhotoImage(create_tray_image(_px(parent, icon_size)), master=parent)
    _keep_image(frame, photo)
    ttk.Label(frame, image=photo, style="Card.TLabel").pack(side="left")
    ttk.Label(frame, text=text, style="Title.TLabel").pack(side="left", padx=(_px(parent, 12), 0))
    return frame


def divider(parent: tk.Misc) -> tk.Frame:
    return tk.Frame(parent, height=1, background=theme.COLOR["border_subtle"], borderwidth=0)


def _open_url(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        logger.warning("외부 링크 열기 실패")


def _link(parent: tk.Misc, text: str, target: str | Callable[[], None]) -> tk.Label:
    """URL을 열거나 콜백을 실행하는 키보드 접근 가능한 링크."""
    def activate(_event: tk.Event) -> None:
        if callable(target):
            target()
        else:
            _open_url(target)

    base_font = tkfont.nametofont("TkDefaultFont")
    normal_font = tkfont.Font(root=parent, font=base_font)
    hover_font = tkfont.Font(root=parent, font=base_font)
    hover_font.configure(underline=True)
    label = tk.Label(
        parent,
        text=text,
        fg=theme.COLOR["brand_primary"],
        bg=theme.COLOR["bg_surface"],
        font=normal_font,
        cursor="hand2",
        takefocus=1,
    )
    label.__dict__["_jj_fonts"] = (normal_font, hover_font)
    label.bind("<Enter>", lambda _e: label.configure(fg=theme.COLOR["brand_hover"], font=hover_font))
    label.bind("<Leave>", lambda _e: label.configure(fg=theme.COLOR["brand_primary"], font=normal_font))
    label.bind("<FocusIn>", lambda _e: label.configure(fg=theme.COLOR["brand_hover"], font=hover_font))
    label.bind("<FocusOut>", lambda _e: label.configure(fg=theme.COLOR["brand_primary"], font=normal_font))
    label.bind("<Button-1>", activate)
    label.bind("<Return>", activate)
    label.bind("<space>", activate)
    return label


def _fit_theme(root: tk.Tk, style: ttk.Style) -> None:
    """공통 테마를 현재 화면 배율에 맞추고 둥근 버튼·배지·선택 표시를 입힌다."""
    c = theme.COLOR
    surface = c["bg_surface"]

    # 테마의 여백은 96dpi 픽셀이라 고해상도 화면에서는 글자에 비해 좁아진다.
    badges = {
        "BadgeOk.TLabel": "success", "BadgeWarn.TLabel": "warning", "BadgeError.TLabel": "danger",
        "BadgeNeutral.TLabel": "", "BadgeBrand.TLabel": "brand",
    }
    buttons = ("TButton", "Secondary.TButton", "Primary.TButton", "Danger.TButton")
    for name in (
        *buttons, *badges, "TCheckbutton", "TRadiobutton", "TEntry", "TCombobox", "TNotebook.Tab", "Treeview.Heading"
    ):
        padding = root.tk.splitlist(style.configure(name, "padding"))
        style.configure(name, padding=[_px(root, int(str(v))) for v in padding])
    line_height = tkfont.nametofont("TkDefaultFont", root=root).metrics("linespace")
    for name in buttons:  # DESIGN.md의 데스크톱 컨트롤 높이 36px
        side = root.tk.splitlist(style.configure(name, "padding"))[0]
        style.configure(name, padding=(side, max(0, (_px(root, 36) - line_height) // 2)))

    # clam 기본값(베이지색 테두리)이 비치는 곳을 토큰 색으로 맞춘다.
    for name in ("TNotebook", "TNotebook.Tab", "Treeview", "Treeview.Heading", "Vertical.TScrollbar", "TCombobox"):
        style.configure(name, lightcolor=c["border_subtle"], darkcolor=c["border_subtle"])
    style.configure("TNotebook", bordercolor=c["border_subtle"])
    style.configure("TNotebook.Tab", bordercolor=c["border_subtle"])
    style.map("TNotebook.Tab", lightcolor=[("selected", surface)], padding=[], expand=[])
    style.configure("Vertical.TScrollbar", arrowsize=_px(root, 12), gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", c["border_strong"])])
    style.configure("TCombobox", arrowsize=_px(root, 14), arrowcolor=c["text_secondary"])
    style.map(
        "TCombobox",
        foreground=[("disabled", c["text_muted"])],
        bordercolor=[("focus", c["brand_primary"])],
        selectbackground=[("readonly", surface)],
        selectforeground=[("disabled", c["text_muted"]), ("readonly", c["text_primary"])],
    )
    style.map("TEntry", foreground=[("disabled", c["text_muted"])], lightcolor=[("focus", c["brand_border"])])

    # 버튼: 모서리 바깥은 카드·푸터의 흰색이고 버튼 색은 그림이 맡는다.
    radius = _px(root, 6)
    size = radius * 2 + 24

    def face(fill: str, border: str, line: int = 1) -> ImageTk.PhotoImage:
        return _rounded_image(root, size, radius, fill, border, line=line)

    ring = max(2, _px(root, 2))
    brand, hover = c["brand_primary"], c["brand_hover"]
    faces = {
        "Primary": (face(brand, brand), face(hover, hover), face(brand, c["text_primary"], ring)),
        "Secondary": (
            face(surface, c["border_default"]), face(c["bg_hover"], c["border_strong"]), face(surface, brand, ring)
        ),
        "Danger": (
            face(c["danger_bg"], c["danger_border"]),
            face(c["danger_border"], c["danger_border"]),
            face(c["danger_bg"], c["danger_text"], ring),
        ),
    }
    disabled = face(c["bg_subtle"], c["border_subtle"])
    for kind, (normal, active, focus) in faces.items():
        style.element_create(
            f"{kind}.face", "image", normal,
            ("disabled", disabled), ("pressed", active), ("active", active), ("focus", focus),
            border=radius, padding=0, sticky="nswe",
        )
        name = f"{kind}.TButton"
        style.layout(name, [(f"{kind}.face", {"sticky": "nswe", "children": [
            ("Button.padding", {"sticky": "nswe", "children": [("Button.label", {"sticky": "nswe"})]})
        ]})])
        style.configure(name, background=surface, anchor="center")
        style.map(name, background=[("", surface)], foreground=[("disabled", c["text_muted"])])

    pill = _px(root, 12)
    for name, tone in badges.items():
        fill = c[f"{tone}_subtle" if tone == "brand" else f"{tone}_bg"] if tone else c["bg_subtle"]
        border = c[f"{tone}_border"] if tone else c["border_default"]
        element = name.replace(".TLabel", ".pill")
        style.element_create(
            element, "image", _rounded_image(root, pill * 2 + 8, pill, fill, border), border=pill, padding=0, sticky="nswe"
        )
        style.layout(name, [(element, {"sticky": "nswe", "children": [
            ("Label.padding", {"sticky": "nswe", "children": [("Label.label", {"sticky": "nswe"})]})
        ]})])
        style.configure(name, background=surface)

    # 체크·라디오: clam의 표시는 10픽셀 고정이고 선택 표시가 X 모양이라 그림으로 바꾼다.
    box, gap = _px(root, 16), _px(root, 8)
    for cls, corner, mark in (("Checkbutton", _px(root, 3), "check"), ("Radiobutton", box // 2, "dot")):
        def sign(fill: str, border: str, shown: str = "") -> ImageTk.PhotoImage:
            return _rounded_image(root, box, corner, fill, border, gap=gap, mark=shown)

        style.element_create(
            f"Jj{cls}.indicator", "image", sign(surface, c["border_strong"]),
            ("disabled", "selected", sign(c["border_strong"], c["border_strong"], mark)),
            ("disabled", sign(c["bg_subtle"], c["border_default"])),
            ("selected", sign(brand, brand, mark)),
            ("active", sign(c["brand_subtle"], brand)),
            sticky="w",
        )
        style.layout(f"T{cls}", [(f"{cls}.padding", {"sticky": "nswe", "children": [
            (f"Jj{cls}.indicator", {"side": "left", "sticky": ""}),
            (f"{cls}.focus", {"side": "left", "sticky": "w", "children": [(f"{cls}.label", {"sticky": "nswe"})]}),
        ]})])
        style.configure(f"T{cls}", focuscolor=surface)
        style.map(f"T{cls}", focuscolor=[("focus", brand)])


def run_in_background(
    widget: tk.Misc,
    work: Callable[[], Any],
    on_done: Callable[[Any, Optional[BaseException]], None],
) -> None:
    """work를 별도 스레드에서 실행하고 on_done(결과, 오류)을 메인 스레드에서 부른다.

    작업 스레드에서 root.after()를 부르면 mainloop 밖(마법사의 wait_window)에서
    RuntimeError가 난다. 그래서 결과는 큐로 넘기고 메인 스레드가 꺼내 간다.
    """
    result: queue.Queue = queue.Queue(maxsize=1)
    root = widget.nametowidget(".")

    def target() -> None:
        try:
            result.put((work(), None))
        except BaseException as exc:  # SystemExit 포함: 결과가 없으면 버튼이 계속 잠긴다.
            result.put((None, exc))

    def poll() -> None:
        try:
            value, error = result.get_nowait()
        except queue.Empty:
            root.after(_POLL_MS, poll)
            return
        if widget.winfo_exists():
            on_done(value, error)

    threading.Thread(target=target, name="jjokjipsa-ui-task", daemon=True).start()
    root.after(_POLL_MS, poll)


def describe_telegram_error(exc: BaseException) -> str:
    """텔레그램 오류를 조치 방법이 담긴 문장으로 바꾼다. 토큰은 싣지 않는다."""
    text = str(exc)
    if "HTTP 401" in text or "HTTP 404" in text:
        return "봇 토큰이 올바르지 않습니다. BotFather가 준 토큰을 다시 붙여 넣으십시오."
    if "HTTP 409" in text:
        return "이 봇을 다른 프로그램이 쓰고 있습니다. 새 봇을 만들어 사용하십시오."
    if "HTTP 403" in text:
        return "봇이 차단되었거나 대화를 시작하지 않았습니다. 텔레그램에서 봇에게 /start를 보내십시오."
    if "chat not found" in text.lower():
        return "Chat ID를 찾을 수 없습니다. 봇에게 /start를 보낸 뒤 'Chat ID 자동 찾기'를 누르십시오."
    if "네트워크 오류" in text or isinstance(exc, OSError):
        return "텔레그램 서버에 연결할 수 없습니다. 인터넷 연결과 학교 방화벽을 확인하십시오."
    if isinstance(exc, TelegramError):
        return re.sub(r"\d{5,}:[A-Za-z0-9_-]+", "[토큰 가림]", text)[:200]
    return f"처리하지 못했습니다 ({type(exc).__name__})."


def describe_google_error(exc: BaseException) -> str:
    """구글 인증·캘린더 오류를 조치 방법이 담긴 문장으로 바꾼다. 토큰과 비밀값은 싣지 않는다."""
    text = str(exc)
    if "access_denied" in text:
        return "구글 로그인에서 권한을 허용하지 않았습니다. 다시 로그인하고 캘린더 권한을 허용하십시오."
    if "네트워크 오류" in text:
        return "구글 서버에 연결할 수 없습니다. 인터넷 연결과 학교 방화벽을 확인하십시오."
    if "HTTP 403" in text:
        return (
            "구글이 요청을 거절했습니다 (HTTP 403). Google Cloud에서 Calendar API가 켜져 있는지, "
            "로그인할 때 캘린더 권한을 허용했는지 확인하십시오."
        )
    if isinstance(exc, (GoogleAuthError, GoogleCalendarError)):
        return _GOOGLE_SECRET_RE.sub("[비밀값 가림]", text)[:200]
    if isinstance(exc, (ValueError, AttributeError)):
        return "OAuth 파일 또는 구글 응답의 형식이 맞지 않습니다. client_secret.json 파일을 다시 확인하십시오."
    return f"구글 연결을 처리하지 못했습니다 ({type(exc).__name__})."


def describe_ai_error(exc: BaseException) -> str:
    """AI 오류를 조치 방법으로 바꾼다. 제공사 응답에는 API 키 일부가 섞일 수 있어 원문을 싣지 않는다."""
    text = str(exc) if isinstance(exc, AIAdapterError) else ""
    m = re.match(r"HTTP (\d{3})", text)
    if m:
        code = int(m[1])
        if code in (401, 403):
            return f"API 키가 올바르지 않거나 권한이 없습니다 (HTTP {code}). 제공사와 키를 확인하십시오."
        if code == 400:
            return "제공사가 요청을 거절했습니다 (HTTP 400). API 키, 제공사 선택, 결제 상태를 확인하십시오."
        if code == 404:
            return "제공사에서 AI 모델을 찾을 수 없습니다 (HTTP 404). 프로그램 업데이트가 필요할 수 있습니다."
        if code == 429:
            return "사용 한도를 넘었거나 잔액이 부족합니다 (HTTP 429). 제공사의 결제·한도를 확인하십시오."
        return f"제공사 서버 오류입니다 (HTTP {code}). 잠시 뒤에 다시 시도하십시오."
    if text.startswith("통신/응답 오류"):
        return "AI 서버에 연결할 수 없습니다. 인터넷 연결과 학교 방화벽을 확인하십시오."
    if text.startswith("CLI"):  # LocalCLIAdapter가 만든 문장이며 CLI 출력은 담지 않는다.
        return text
    if text.startswith("AI 응답"):
        return "AI 서버에 연결했지만 응답 형식이 맞지 않습니다. 다시 시도하십시오."
    return f"AI 연결을 확인하지 못했습니다 ({type(exc).__name__})."


def normalize_hhmm(text: str) -> Optional[str]:
    m = _HHMM_RE.fullmatch(text.strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        return None
    return f"{int(m[1]):02d}:{m[2]}"


def parse_keywords(text: str) -> list[str]:
    words = (w.strip() for w in re.split(r"[,\n]", text))
    return list(dict.fromkeys(w for w in words if w))


def _note(parent: tk.Misc, text: str, *, style: str = "Note.TLabel") -> ttk.Label:
    """폭에 맞춰 줄을 바꾸는 안내 글. 부모 폭을 채우도록(fill/sticky) 배치해야 한다."""
    label = ttk.Label(parent, text=text, style=style, wraplength=_px(parent, 400), justify="left")
    spare = _px(parent, 24)  # 상태 배지의 좌우 안쪽 여백

    def fit(event: tk.Event) -> None:
        label.configure(wraplength=max(spare, event.width - (spare if label.cget("style").startswith("Badge") else 2)))

    label.bind("<Configure>", fit)
    return label


def _set_status(label: ttk.Label, text: str, ok: Optional[bool] = None) -> None:
    """연결 상태·오류 문구를 시맨틱 배지로 보인다. ok가 None이면 진행 중 안내이다."""
    style = "BadgeNeutral.TLabel" if ok is None else ("BadgeOk.TLabel" if ok else "BadgeError.TLabel")
    label.configure(text=f"● {text}", style=style)
    if not label.winfo_manager():
        label.grid()  # 처음에는 grid_remove로 감춰 둔다.


def _section(parent: tk.Misc, title: str, note: str = "") -> ttk.Frame:
    """제목이 있는 흰색 카드를 쌓고 안쪽 프레임을 돌려준다."""
    card = theme.make_card(parent)
    card.pack(fill="x", pady=(0, _px(parent, _PAD)))
    body: ttk.Frame = card.body  # type: ignore[attr-defined]
    head = ttk.Frame(body, style="Card.TFrame")
    head.pack(fill="x", pady=(0, _px(parent, 12)))
    ttk.Label(head, text=title, style="Section.TLabel").pack(anchor="w")
    if note:
        _note(head, note).pack(fill="x", pady=(_px(parent, 4), 0))
    return body


def _button(parent: tk.Misc, text: str, command: Callable[[], Any], kind: str = "Secondary") -> ttk.Button:
    return ttk.Button(parent, text=text, command=command, style=f"{kind}.TButton")


def _set_enabled(widgets: list[tk.Widget], enabled: bool) -> None:
    for w in widgets:
        w.configure(state="normal" if enabled else "disabled")


def _commit(cfg: AppConfig, parent: tk.Misc) -> bool:
    """설정을 저장하고 자동 실행을 맞춘다. 저장하지 못하면 False."""
    try:
        save_config(cfg)
    except OSError as exc:
        messagebox.showerror(APP_DISPLAY_NAME, f"설정을 저장하지 못했습니다.\n{exc}", parent=parent)
        return False
    ok, message = set_windows_autostart(cfg.start_with_windows)
    if not ok:
        logger.warning("자동 실행 설정 실패")
        messagebox.showwarning(APP_DISPLAY_NAME, f"설정은 저장했습니다.\n{message}", parent=parent)
    return True


class ScrollFrame(ttk.Frame):
    """낮은 화면(예: 1366×768, 배율 150%)에서도 아래 항목에 닿을 수 있는 세로 스크롤 영역."""

    def __init__(self, parent: tk.Misc, *, top: int = _PAD) -> None:
        super().__init__(parent)
        self._canvas = tk.Canvas(self, highlightthickness=0, borderwidth=0, background=theme.COLOR["bg_canvas"])
        self._bar = ttk.Scrollbar(self, orient="vertical", command=self._canvas.yview)
        self._canvas.configure(yscrollcommand=self._bar.set)
        self._canvas.grid(row=0, column=0, sticky="nsew")
        self._bar.grid(row=0, column=1, sticky="ns")
        self.rowconfigure(0, weight=1)
        self.columnconfigure(0, weight=1)
        # 스크롤바가 숨어도 자리를 비워 둔다. 나타날 때 본문 폭이 바뀌면 카드가 가려지거나 줄이 흔들린다.
        bar_width = self._bar.winfo_reqwidth()
        self.columnconfigure(1, minsize=bar_width)
        side = _px(self, _PAD)
        self.body = ttk.Frame(
            self._canvas, style="Canvas.TFrame", padding=(side, _px(self, top), max(0, side - bar_width), 0)
        )
        self._window = self._canvas.create_window(0, 0, anchor="nw", window=self.body)
        self.body.bind("<Configure>", lambda _e: self._refresh())
        self._canvas.bind("<Configure>", self._on_resize)
        # 숨은 탭에서는 폭을 바꿔도 본문에 반영되지 않는다. 탭이 열릴 때 다시 맞춘다.
        self._canvas.bind("<Map>", lambda _e: self.after_idle(self._fit_width))

    def _fit_width(self) -> None:
        self._canvas.itemconfigure(self._window, width=self._canvas.winfo_width())

    def _on_resize(self, event: tk.Event) -> None:
        self._canvas.itemconfigure(self._window, width=event.width)
        self._refresh()

    def _needs_scroll(self) -> bool:
        return self.body.winfo_reqheight() > self._canvas.winfo_height()

    def _refresh(self) -> None:
        self._canvas.configure(scrollregion=(0, 0, self.body.winfo_reqwidth(), self.body.winfo_reqheight()))
        if self._needs_scroll():
            self._bar.grid()
        else:
            self._bar.grid_remove()
            self._canvas.yview_moveto(0)

    def on_wheel(self, event: tk.Event) -> None:
        if self._needs_scroll():
            self._canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")


def _bind_wheel(window: tk.Toplevel) -> None:
    def on_wheel(event: tk.Event) -> None:
        widget = event.widget
        # 자체 스크롤이 있는 위젯 위에서는 바깥 화면을 움직이지 않는다.
        if not isinstance(widget, tk.Misc) or isinstance(widget, (tk.Text, ttk.Treeview, ttk.Combobox)):
            return
        while widget is not None and not isinstance(widget, ScrollFrame):
            widget = widget.master
        if widget is not None:
            widget.on_wheel(event)

    window.bind("<MouseWheel>", on_wheel)


def _place_window(window: tk.Toplevel, width: int, height: int) -> None:
    w = min(_px(window, width), window.winfo_screenwidth() - 40)
    h = min(_px(window, height), window.winfo_screenheight() - _px(window, 100))
    x = (window.winfo_screenwidth() - w) // 2
    y = max(0, (window.winfo_screenheight() - h) // 2 - _px(window, 20))
    window.geometry(f"{w}x{h}+{x}+{y}")
    window.minsize(min(w, _px(window, 660)), min(h, _px(window, 360)))


# ---- 설정 항목 묶음 (마법사와 설정 창이 같이 쓴다) ----
# 각 패널은 validate() -> 오류 문장 또는 None, apply(cfg) -> cfg에 값 반영을 제공한다.


class DbPanel(ttk.Frame):
    """쿨메신저 DB 자동 탐색과 직접 선택."""

    def __init__(self, parent: tk.Misc, cfg: AppConfig, *, allow_unchanged: bool = False) -> None:
        super().__init__(parent)
        self._saved_path = cfg.db_path
        # 설정 창에서는 DB가 잠시 없어도(드라이브 분리 등) 다른 항목을 저장할 수 있어야 한다.
        self._allow_unchanged = allow_unchanged
        self._infos: dict[str, DBInfo] = {}
        self._busy = False
        self.selected: Optional[DBInfo] = None

        body = _section(
            self,
            "쿨메신저 DB 파일",
            "이 PC의 쿨메신저 쪽지 파일(.udb)을 찾습니다. 파일은 읽기 전용으로 열고 내용을 바꾸지 않습니다.",
        )
        table = ttk.Frame(body, style="Card.TFrame")
        table.pack(fill="x")
        self.tree = ttk.Treeview(
            table, columns=("name", "ok", "rows", "mtime"), show="headings", height=5, selectmode="browse"
        )
        for col, text, width, anchor in (
            ("name", "파일", 230, "w"),
            ("ok", "호환", 80, "center"),
            ("rows", "쪽지 수", 90, "e"),
            ("mtime", "수정일", 140, "center"),
        ):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=_px(self, width), anchor=anchor)
        bar = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.pack(side="left", fill="x", expand=True)
        bar.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        buttons = ttk.Frame(body, style="Card.TFrame")
        buttons.pack(fill="x", pady=_px(self, 12))
        self._search_btn = _button(buttons, "다시 찾기", self.search)
        self._search_btn.pack(side="left")
        self._browse_btn = _button(buttons, "직접 파일 선택(.udb)", self.browse)
        self._browse_btn.pack(side="left", padx=_px(self, 8))
        self.status = _note(body, "", style="Card.TLabel")
        self.status.pack(fill="x")
        self.search()

    def _set_busy(self, busy: bool, text: str = "") -> None:
        self._busy = busy
        _set_enabled([self._search_btn, self._browse_btn], not busy)
        if busy:
            _set_status(self.status, text)

    def search(self) -> None:
        self._set_busy(True, "쿨메신저 DB를 찾는 중입니다…")
        keep = str(self.selected.path) if self.selected else self._saved_path

        def work() -> list[DBInfo]:
            infos = find_coolmsg_dbs()
            if keep and keep.lower() not in {str(i.path).lower() for i in infos}:
                infos.append(check_db_compatibility(Path(keep)))
            return infos

        run_in_background(self, work, lambda infos, err: self._show(infos or [], keep, err))

    def _show(self, infos: list[DBInfo], keep: str, error: Optional[BaseException]) -> None:
        self._set_busy(False)
        self.tree.delete(*self.tree.get_children())
        self._infos.clear()
        self.selected = None
        for info in infos:
            self._add_row(info)
        if error is not None:
            logger.warning("DB 탐색 실패: %s", type(error).__name__)
            _set_status(self.status, "DB를 찾는 중 오류가 났습니다. 직접 파일을 선택하십시오.", ok=False)
            return
        if not infos:
            _set_status(
                self.status, "쿨메신저 DB를 찾지 못했습니다. '직접 파일 선택(.udb)'으로 파일을 지정하십시오.", ok=False
            )
            return
        chosen = next((i for i in infos if str(i.path).lower() == keep.lower()), None)
        chosen = chosen or next((i for i in infos if i.compatible), infos[0])
        self._select(chosen)

    def _add_row(self, info: DBInfo) -> None:
        iid = str(info.path)
        self._infos[iid] = info
        mtime = datetime.fromtimestamp(info.mtime).strftime("%Y-%m-%d %H:%M") if info.mtime else "-"
        values = (
            info.path.name,
            "호환" if info.compatible else "사용 불가",
            f"{info.row_count:,}건" if info.compatible else "-",
            mtime,
        )
        if self.tree.exists(iid):
            self.tree.item(iid, values=values)
        else:
            self.tree.insert("", "end", iid=iid, values=values)

    def _select(self, info: DBInfo) -> None:
        iid = str(info.path)
        self.tree.selection_set(iid)
        self.tree.see(iid)
        self._on_select()

    def _on_select(self, _event: Optional[tk.Event] = None) -> None:
        picked = self.tree.selection()
        if not picked:
            return
        info = self._infos[picked[0]]
        self.selected = info
        if info.compatible:
            _set_status(self.status, f"사용할 수 있는 파일입니다.\n{info.path}", ok=True)
        else:
            _set_status(self.status, f"사용할 수 없는 파일입니다. {info.error}\n{info.path}", ok=False)

    def browse(self) -> None:
        name = filedialog.askopenfilename(
            parent=self,
            title="쿨메신저 DB 파일 선택",
            filetypes=[("쿨메신저 DB", "*.udb"), ("모든 파일", "*.*")],
        )
        if name:
            self.check_file(Path(name).resolve())

    def check_file(self, path: Path) -> None:
        self._set_busy(True, "파일을 점검하는 중입니다…")

        def done(info: Optional[DBInfo], error: Optional[BaseException]) -> None:
            self._set_busy(False)
            if info is None:
                _set_status(self.status, f"파일을 점검하지 못했습니다 ({type(error).__name__}).", ok=False)
                return
            self._add_row(info)
            self._select(info)

        run_in_background(self, lambda: check_db_compatibility(path), done)

    def validate(self) -> Optional[str]:
        if self.selected and self.selected.compatible and not self._busy:
            return None
        same = self.selected is None or str(self.selected.path).lower() == self._saved_path.lower()
        if self._allow_unchanged and self._saved_path and same:
            return None
        if self._busy:
            return "DB를 확인하는 중입니다. 잠시 뒤에 다시 누르십시오."
        if self.selected is None:
            return "쿨메신저 DB 파일을 선택하십시오."
        return f"선택한 DB는 사용할 수 없습니다.\n{self.selected.error}"

    def apply(self, cfg: AppConfig) -> None:
        if self.selected and self.selected.compatible:
            cfg.db_path = str(self.selected.path)


class StartupPanel(ttk.Frame):
    def __init__(self, parent: tk.Misc, cfg: AppConfig) -> None:
        super().__init__(parent)
        self.autostart = tk.BooleanVar(self, cfg.start_with_windows)
        body = _section(self, "시작 옵션")
        ttk.Checkbutton(body, text="Windows 시작 시 자동 실행", variable=self.autostart).pack(anchor="w")

    def validate(self) -> Optional[str]:
        return None

    def apply(self, cfg: AppConfig) -> None:
        cfg.start_with_windows = self.autostart.get()


class ChannelPanel(ttk.Frame):
    """알림 채널, 구글 캘린더와 텔레그램 연결."""

    def __init__(self, parent: tk.Misc, cfg: AppConfig) -> None:
        super().__init__(parent)
        pad = _px(self, 24)
        self.realtime = tk.BooleanVar(self, cfg.enable_telegram_realtime)
        self.filter = tk.StringVar(self, cfg.telegram_realtime_filter)
        self.briefing = tk.BooleanVar(self, cfg.enable_telegram_briefing)
        self.briefing_time = tk.StringVar(self, cfg.briefing_time)
        self.send_empty = tk.BooleanVar(self, cfg.briefing_send_when_empty)
        self.reminder = tk.BooleanVar(self, cfg.enable_due_reminder)
        self.reminder_time = tk.StringVar(self, cfg.reminder_time)
        self.calendar = tk.BooleanVar(self, cfg.enable_google_calendar)
        self.secret_path = tk.StringVar(self, cfg.google_client_secret_path)
        self.calendar_id = tk.StringVar(self, "" if cfg.google_calendar_id == "primary" else cfg.google_calendar_id)
        self._calendar_labels: dict[str, str] = {}
        self.review_prefix = tk.BooleanVar(self, cfg.calendar_review_prefix)
        self._google_busy = False
        self.token = tk.StringVar(self, cfg.telegram_bot_token)
        self.chat_id = tk.StringVar(self, cfg.telegram_chat_id)
        self._show_token = tk.BooleanVar(self, False)

        body = _section(self, "수신할 알림 채널 선택", "필요한 알림 항목을 선택하고 아래에서 연결 상태를 확인하십시오.")
        ttk.Checkbutton(
            body, text="텔레그램 실시간 쪽지 알림", variable=self.realtime, command=self._sync
        ).pack(anchor="w")
        row = ttk.Frame(body, style="Card.TFrame")
        row.pack(anchor="w", padx=(pad, 0), pady=(_px(self, 2), _px(self, 12)))
        self._realtime_widgets: list[tk.Widget] = [
            ttk.Radiobutton(row, text="전체 쪽지", value="all", variable=self.filter),
            ttk.Radiobutton(row, text="기한 있는 쪽지만", value="todo_only", variable=self.filter),
        ]
        for w in self._realtime_widgets:
            w.pack(side="left", padx=(0, _px(self, 16)))

        ttk.Checkbutton(
            body, text="텔레그램 일일 브리핑 & 마감 리마인더", variable=self.briefing, command=self._sync
        ).pack(anchor="w")
        grid = ttk.Frame(body, style="Card.TFrame")
        grid.pack(anchor="w", padx=(pad, 0), pady=(_px(self, 2), _px(self, 12)))
        gap = _px(self, 8)
        ttk.Label(grid, text="브리핑 시각 (평일)", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        brief_entry = ttk.Entry(grid, textvariable=self.briefing_time, width=7, justify="center")
        brief_entry.grid(row=0, column=1, padx=gap, pady=_px(self, 2))
        empty_check = ttk.Checkbutton(grid, text="할 일이 0건이어도 보내기(생존 확인)", variable=self.send_empty)
        empty_check.grid(row=1, column=0, columnspan=2, sticky="w")
        reminder_check = ttk.Checkbutton(
            grid, text="당일 마감 리마인더 시각", variable=self.reminder, command=self._sync
        )
        reminder_check.grid(row=2, column=0, sticky="w")
        self._reminder_entry = ttk.Entry(grid, textvariable=self.reminder_time, width=7, justify="center")
        self._reminder_entry.grid(row=2, column=1, padx=gap, pady=_px(self, 2))
        self._briefing_widgets: list[tk.Widget] = [brief_entry, empty_check, reminder_check]

        ttk.Checkbutton(
            body,
            text="구글 캘린더 자동 등록 (Duet·Muse·피클 브리핑 연동)",
            variable=self.calendar,
            command=self._sync,
        ).pack(anchor="w")

        self._build_telegram_card()
        self._build_google_card()
        self._sync()

    def _build_telegram_card(self) -> None:
        gap = _px(self, 8)
        box = ttk.Frame(
            _section(
                self,
                "텔레그램 연결",
                "1. 텔레그램에서 @BotFather에게 /newbot을 보내 봇을 만들고 토큰을 복사합니다.\n"
                "2. 토큰을 아래에 붙여 넣습니다.\n"
                "3. 만든 봇에게 /start를 보낸 뒤 'Chat ID 자동 찾기'를 누릅니다.",
            ),
            style="Card.TFrame",
        )
        box.pack(fill="x")
        box.columnconfigure(1, weight=1)
        ttk.Label(box, text="봇 토큰", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        self._token_entry = ttk.Entry(box, textvariable=self.token, show="●")
        self._token_entry.grid(row=0, column=1, sticky="ew", padx=gap)
        ttk.Checkbutton(
            box,
            text="보기",
            variable=self._show_token,
            command=lambda: self._token_entry.configure(show="" if self._show_token.get() else "●"),
        ).grid(row=0, column=2)
        ttk.Label(box, text="Chat ID", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        ttk.Entry(box, textvariable=self.chat_id).grid(row=1, column=1, sticky="ew", padx=gap, pady=gap)
        actions = ttk.Frame(box, style="Card.TFrame")
        actions.grid(row=2, column=0, columnspan=3, sticky="w", pady=(_px(self, 4), 0))
        self._detect_btn = _button(actions, "Chat ID 자동 찾기", self.detect_chat_id)
        self._detect_btn.pack(side="left")
        self._test_btn = _button(actions, "테스트 메시지 보내기", self.send_test)
        self._test_btn.pack(side="left", padx=gap)
        self.status = _note(box, "", style="Card.TLabel")
        self.status.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(_px(self, 12), 0))
        self.status.grid_remove()

    def _build_google_card(self) -> None:
        gap = _px(self, 8)
        area = ttk.Frame(
            _section(
                self,
                "구글 캘린더 연결",
                "기한이 있는 할 일을 로그인한 구글 계정의 기본 캘린더에 등록합니다.\n"
                "1. 아래 링크에서 Calendar API를 켠 뒤, '사용자 인증 정보 만들기 → OAuth 클라이언트 ID → 데스크톱 앱'으로 JSON 파일을 내려받습니다.\n"
                "2. 위에서 '구글 캘린더 자동 등록'을 선택하고 내려받은 파일을 지정한 뒤 로그인하십시오.",
            ),
            style="Card.TFrame",
        )
        area.pack(fill="x")
        area.columnconfigure(0, weight=1)
        links = ttk.Frame(area, style="Card.TFrame")
        links.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, _px(self, 12)))
        _link(links, "Google Cloud 인증 정보 ↗", _GOOGLE_CREDENTIALS_URL).pack(side="left")
        ttk.Label(links, text="·", style="CardMuted.TLabel").pack(side="left", padx=_px(self, 6))
        _link(links, "Calendar API 켜기 ↗", _GOOGLE_CALENDAR_API_URL).pack(side="left")
        ttk.Label(links, text="·", style="CardMuted.TLabel").pack(side="left", padx=_px(self, 6))
        _link(links, "발급 가이드(공식) ↗", _GOOGLE_OAUTH_GUIDE_URL).pack(side="left")

        drop_box = tk.Frame(
            area,
            background=theme.COLOR["bg_subtle"],
            highlightthickness=1,
            highlightbackground=theme.COLOR["border_default"],
            padx=_px(self, 12),
            pady=_px(self, 10),
        )
        drop_box.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, _px(self, 4)))
        drop_box.columnconfigure(0, weight=1)
        drop_title = tk.Label(
            drop_box,
            text="OAuth 파일 (client_secret.json)",
            fg=theme.COLOR["text_primary"],
            bg=theme.COLOR["bg_subtle"],
            anchor="w",
        )
        drop_title.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, _px(self, 4)))
        secret_entry = ttk.Entry(drop_box, textvariable=self.secret_path)
        secret_entry.grid(row=1, column=0, sticky="ew", padx=(0, gap))
        browse_btn = _button(drop_box, "파일 선택", self.browse_secret)
        browse_btn.grid(row=1, column=1)
        drop_hint = tk.Label(
            drop_box,
            text="탐색기에서 client_secret.json 파일을 이 영역으로 끌어다 놓거나 '파일 선택'을 누르십시오.",
            fg=theme.COLOR["text_secondary"],
            bg=theme.COLOR["bg_subtle"],
            anchor="w",
        )
        drop_hint.grid(row=2, column=0, columnspan=2, sticky="w", pady=(_px(self, 6), 0))
        for target in (drop_box, drop_title, secret_entry, browse_btn, drop_hint):
            _enable_file_drop(target, self._on_secret_drop)

        ttk.Label(area, text="등록할 캘린더 (비워두면 기본 내 캘린더)", style="Card.TLabel").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(gap, _px(self, 4))
        )
        self._cal_combo = ttk.Combobox(area, textvariable=self.calendar_id)
        self._cal_combo.grid(row=3, column=0, sticky="ew", padx=(0, gap))
        self._load_cal_btn = _button(area, "목록 불러오기", self.load_calendars)
        self._load_cal_btn.grid(row=3, column=1)
        _note(
            area,
            "캘린더 ID를 직접 붙여 넣거나 '목록 불러오기'로 선택하십시오. (목록 조회는 재로그인 1회 필요)",
        ).grid(row=4, column=0, columnspan=2, sticky="ew", pady=(_px(self, 4), 0))

        prefix_check = ttk.Checkbutton(
            area, text="[확인] 검토 접두사 붙이기 (초기 1주 권장)", variable=self.review_prefix
        )
        prefix_check.grid(row=5, column=0, columnspan=2, sticky="w", pady=gap)
        actions = ttk.Frame(area, style="Card.TFrame")
        actions.grid(row=6, column=0, columnspan=2, sticky="w")
        self._login_btn = _button(actions, "구글 계정 로그인", self.google_login)
        self._login_btn.pack(side="left")
        self._calendar_test_btn = _button(actions, "캘린더 연결 테스트", self.test_calendar)
        self._calendar_test_btn.pack(side="left", padx=gap)
        self._move_cal_btn = _button(actions, "기존 일정 이동", self.move_existing_events)
        self._move_cal_btn.pack(side="left")
        self.google_status = _note(area, "", style="Card.TLabel")
        self.google_status.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(_px(self, 12), 0))
        self.google_status.grid_remove()
        self._google_widgets: list[tk.Widget] = [secret_entry, browse_btn, self._cal_combo, prefix_check]

    def _sync_google(self) -> None:
        on = self.calendar.get()
        _set_enabled(self._google_widgets, on)
        _set_enabled(
            [self._login_btn, self._calendar_test_btn, self._load_cal_btn, self._move_cal_btn],
            on and not self._google_busy,
        )

    def _sync(self) -> None:
        self._sync_google()
        _set_enabled(self._realtime_widgets, self.realtime.get())
        _set_enabled(self._briefing_widgets, self.briefing.get())
        _set_enabled([self._reminder_entry], self.briefing.get() and self.reminder.get())

    # 구글 캘린더

    def _secret_value(self) -> str:
        # 탐색기의 '경로로 복사'는 경로를 큰따옴표로 감싼다.
        return self.secret_path.get().strip().strip('"')

    def browse_secret(self) -> None:
        name = filedialog.askopenfilename(
            parent=self,
            title="OAuth 파일 선택 (client_secret.json)",
            filetypes=[("OAuth 파일", "*.json"), ("모든 파일", "*.*")],
        )
        if name:
            self.secret_path.set(str(Path(name).resolve()))

    def _on_secret_drop(self, paths: list[str]) -> None:
        chosen = next((p for p in paths if p.lower().endswith(".json")), "")
        if not chosen:
            self._report_google(
                "JSON 파일(.json)만 넣을 수 있습니다. Google Cloud에서 내려받은 client_secret.json 파일을 끌어다 놓으십시오.",
                ok=False,
            )
            return
        if not self.calendar.get():
            self.calendar.set(True)
            self._sync()
        self.secret_path.set(str(Path(chosen).resolve()))
        self._report_google(
            f"OAuth 파일을 불러왔습니다 ({Path(chosen).name}). '구글 계정 로그인'을 누르십시오.", ok=True
        )

    def _secret_error(self) -> Optional[str]:
        secret = self._secret_value()
        if not secret:
            return "OAuth 파일(client_secret.json)을 선택하십시오."
        if not Path(secret).is_file():
            return "OAuth 파일을 찾을 수 없습니다. '파일 선택'으로 다시 지정하십시오."
        return None

    def _report_google(self, text: str, ok: Optional[bool] = None) -> None:
        _set_status(self.google_status, text, ok)

    def _call_google(self, waiting: str, work: Callable[[], Any], on_ok: Callable[[Any], None]) -> None:
        self._google_busy = True
        self._sync_google()
        self._report_google(waiting)

        def done(value: Any, error: Optional[BaseException]) -> None:
            self._google_busy = False
            self._sync_google()
            if error is not None:
                logger.info("구글 캘린더 확인 실패: %s", type(error).__name__)
                self._report_google(describe_google_error(error), ok=False)
            else:
                on_ok(value)

        run_in_background(self, work, done)

    def google_login(self) -> None:
        problem = self._secret_error()
        if problem:
            self._report_google(problem, ok=False)
            return
        secret = Path(self._secret_value())
        self._call_google(
            "브라우저에서 구글 계정으로 로그인하십시오. 3분 안에 마쳐야 합니다…",
            lambda: run_oauth_loopback_flow(secret),
            # 반환값에는 토큰이 들어 있으므로 화면이나 로그에 쓰지 않는다.
            lambda _token: self._report_google("구글 계정에 로그인했습니다. '캘린더 연결 테스트'로 확인하십시오.", ok=True),
        )

    def _calendar_id_value(self) -> str:
        raw = self.calendar_id.get().strip()
        if not raw:
            return "primary"
        return self._calendar_labels.get(raw, raw)

    def _make_google_client(self) -> GoogleCalendarClient:
        secret = self._secret_value()
        return GoogleCalendarClient(
            client_secret_path=Path(secret) if secret else None,
            calendar_id=self._calendar_id_value(),
        )

    def load_calendars(self) -> None:
        client = self._make_google_client()

        def on_ok(calendars: list[dict[str, Any]]) -> None:
            self._calendar_labels.clear()
            labels: list[str] = []
            current_id = self._calendar_id_value()
            matched_label = ""
            for cal in calendars:
                cid = cal["id"]
                label = f"{cal['summary']} (기본)" if cal.get("primary") else f"{cal['summary']} ({cid})"
                self._calendar_labels[label] = "primary" if cal.get("primary") else cid
                labels.append(label)
                if cid == current_id or (cal.get("primary") and current_id == "primary"):
                    matched_label = label
            self._cal_combo.configure(values=labels)
            if matched_label:
                self.calendar_id.set(matched_label)
            self._report_google(f"캘린더 {len(labels)}개를 불러왔습니다. 위 목록에서 선택하십시오.", ok=True)

        self._call_google("구글 캘린더 목록을 불러오는 중입니다…", client.list_calendars, on_ok)

    def move_existing_events(self) -> None:
        dest = self._calendar_id_value()
        if dest == "primary":
            self._report_google("먼저 이동할 대상 캘린더(예: 학교 업무계획)를 선택하거나 ID를 입력하십시오.", ok=False)
            return
        if not messagebox.askyesno(
            APP_DISPLAY_NAME,
            "기본 캘린더에 이미 등록된 쪽집사 일정을 선택한 캘린더로 옮길까요?\n(이동 후 아래 '저장'을 눌러 대상 캘린더를 확정하십시오.)",
            parent=self,
        ):
            return
        client = self._make_google_client()

        def work() -> tuple[int, int, int]:
            store = StateStore(get_default_data_dir() / "state.db")
            return move_synced_todos(store, client, dest, source_calendar_id="primary")

        def on_ok(result: tuple[int, int, int]) -> None:
            moved, skipped, failed = result
            msg = f"기존 일정 이동 완료: {moved}건 이동"
            if skipped:
                msg += f", {skipped}건 이미 없음/이동됨"
            if failed:
                msg += f", {failed}건 실패"
            self._report_google(msg, ok=(failed == 0))

        self._call_google("기존 일정을 선택한 캘린더로 옮기는 중입니다…", work, on_ok)

    def test_calendar(self) -> None:
        client = self._make_google_client()
        self._call_google(
            "구글 캘린더 연결을 확인하는 중입니다…",
            client.test_connection,
            lambda name: self._report_google(f"캘린더 연결이 정상입니다. ({name})", ok=True),
        )

    # 텔레그램

    def _token_error(self) -> Optional[str]:
        token = self.token.get().strip()
        if not token:
            return "텔레그램 봇 토큰을 입력하십시오."
        if not _TOKEN_RE.fullmatch(token):
            return "봇 토큰 형식이 맞지 않습니다. '숫자:영문·숫자' 전체를 붙여 넣으십시오."
        return None

    def _chat_error(self) -> Optional[str]:
        chat = self.chat_id.get().strip()
        if not chat:
            return "Chat ID를 입력하거나 'Chat ID 자동 찾기'를 누르십시오."
        if not _CHAT_ID_RE.fullmatch(chat):
            return "Chat ID는 숫자로 입력하십시오."
        if chat.startswith("-"):
            # 음수는 단체방이다. 쪽지 내용이 다른 사람에게 전달되는 일을 막는다.
            return "단체방 Chat ID는 사용할 수 없습니다. 봇과의 1:1 대화에서 /start를 보내십시오."
        return None

    def _report(self, text: str, ok: Optional[bool] = None) -> None:
        _set_status(self.status, text, ok)

    def _call(self, waiting: str, work: Callable[[], Any], on_ok: Callable[[Any], None]) -> None:
        _set_enabled([self._detect_btn, self._test_btn], False)
        self._report(waiting)

        def done(value: Any, error: Optional[BaseException]) -> None:
            _set_enabled([self._detect_btn, self._test_btn], True)
            if error is not None:
                logger.info("텔레그램 확인 실패: %s", type(error).__name__)
                self._report(describe_telegram_error(error), ok=False)
            else:
                on_ok(value)

        run_in_background(self, work, done)

    def detect_chat_id(self) -> None:
        problem = self._token_error()
        if problem:
            self._report(problem, ok=False)
            return
        token = self.token.get().strip()
        notifier = TelegramNotifier(token, "")

        def on_ok(value: tuple[str, Optional[str]]) -> None:
            bot, chat = value
            if token != self.token.get().strip():
                self._report("조회 중에 토큰이 바뀌었습니다. 다시 누르십시오.", ok=False)
            elif chat is None:
                self._report(
                    f"봇 {bot} 연결은 정상입니다. 받은 메시지가 없습니다. "
                    f"텔레그램에서 {bot}에게 /start를 보낸 뒤 다시 누르십시오.",
                    ok=False,
                )
            else:
                self.chat_id.set(chat)
                problem = self._chat_error()
                self._report(problem or f"봇 {bot}에서 Chat ID를 찾았습니다. 테스트 메시지로 확인하십시오.", ok=not problem)

        self._call("텔레그램에서 Chat ID를 찾는 중입니다…", lambda: (notifier.check_bot(), notifier.detect_latest_chat_id()), on_ok)

    def send_test(self) -> None:
        problem = self._token_error() or self._chat_error()
        if problem:
            self._report(problem, ok=False)
            return
        notifier = TelegramNotifier(self.token.get(), self.chat_id.get())
        self._call(
            "테스트 메시지를 보내는 중입니다…",
            notifier.send_test_message,
            lambda _n: self._report("테스트 메시지를 보냈습니다. 텔레그램에서 확인하십시오.", ok=True),
        )

    def validate(self) -> Optional[str]:
        if self.briefing.get():
            if normalize_hhmm(self.briefing_time.get()) is None:
                return "브리핑 시각을 17:20 형식으로 입력하십시오."
            if self.reminder.get() and normalize_hhmm(self.reminder_time.get()) is None:
                return "리마인더 시각을 08:30 형식으로 입력하십시오."
        if self.realtime.get() or self.briefing.get():
            problem = self._token_error() or self._chat_error()
            if problem:
                return f"{problem}\n텔레그램을 쓰지 않으려면 텔레그램 항목 두 개의 선택을 해제하십시오."
        # 이미 로그인한 PC에서는 토큰 파일로 동작하므로 OAuth 파일이 없어도 된다.
        if self.calendar.get() and not get_default_token_path().is_file():
            problem = self._secret_error()
            if problem:
                return f"{problem}\n구글 캘린더를 쓰지 않으려면 '구글 캘린더 자동 등록'의 선택을 해제하십시오."
        return None

    def apply(self, cfg: AppConfig) -> None:
        cfg.enable_telegram_realtime = self.realtime.get()
        cfg.telegram_realtime_filter = "todo_only" if self.filter.get() == "todo_only" else "all"
        cfg.enable_telegram_briefing = self.briefing.get()
        cfg.briefing_time = normalize_hhmm(self.briefing_time.get()) or cfg.briefing_time
        cfg.briefing_send_when_empty = self.send_empty.get()
        cfg.enable_due_reminder = self.reminder.get()
        cfg.reminder_time = normalize_hhmm(self.reminder_time.get()) or cfg.reminder_time
        cfg.enable_google_calendar = self.calendar.get()
        cfg.google_client_secret_path = self._secret_value()
        cfg.google_calendar_id = self._calendar_id_value()
        cfg.calendar_review_prefix = self.review_prefix.get()
        cfg.telegram_bot_token = self.token.get().strip()
        cfg.telegram_chat_id = self.chat_id.get().strip()


class SecurityPanel(ttk.Frame):
    """전송 보안 수준과 정보보안 지침 동의."""

    def __init__(self, parent: tk.Misc, cfg: AppConfig) -> None:
        super().__init__(parent)
        self.mode = tk.StringVar(self, cfg.privacy_mode)
        self.include_sender = tk.BooleanVar(self, not cfg.mask_sender_name)
        self.downgrade = tk.BooleanVar(self, cfg.auto_downgrade_sensitive)
        self.acked = tk.BooleanVar(self, cfg.security_policy_acked)

        indent = _px(self, 26)
        box = _section(
            self,
            "실시간 알림 전송 보안 수준",
            "브리핑과 리마인더는 이 선택과 관계없이 '부서·기한만' 형식을 기본으로 씁니다.",
        )
        for value, title, detail in (
            ("raw_full", "원본 전체", "제목과 본문을 그대로 보냅니다. 쪽지 내용이 외부 서버(텔레그램)에 저장됩니다."),
            ("masked", "민감정보 마스킹", "본문은 보내지 않습니다. 이름·연락처 등을 가린 제목과 기한을 보냅니다."),
            ("structured_only", "부서·기한만", "제목과 본문을 보내지 않습니다. 보낸 곳과 기한을 보냅니다."),
        ):
            ttk.Radiobutton(box, text=title, value=value, variable=self.mode).pack(anchor="w")
            _note(box, detail).pack(fill="x", padx=(indent, 0), pady=(0, _px(self, 8)))

        body = _section(self, "개인정보 보호")
        ttk.Checkbutton(body, text="보낸 사람 이름 포함", variable=self.include_sender).pack(anchor="w")
        ttk.Checkbutton(
            body, text="민감어 포함 쪽지는 자동으로 가림", variable=self.downgrade, command=self._sync
        ).pack(anchor="w", pady=(_px(self, 4), 0))
        head = ttk.Frame(body, style="Card.TFrame")
        head.pack(fill="x", padx=(indent, 0), pady=(_px(self, 4), 0))
        ttk.Label(head, text="민감어 (쉼표로 구분)", style="Note.TLabel").pack(side="left")
        self._reset_btn = _button(head, "기본값", lambda: self._set_keywords(PrivacyConfig().sensitive_keywords))
        self._reset_btn.pack(side="right")
        self.keywords = tk.Text(
            body,
            height=4,
            wrap="word",
            font="TkTextFont",
            relief="flat",
            borderwidth=0,
            padx=_px(self, 8),
            pady=_px(self, 6),
            highlightthickness=1,
            highlightbackground=theme.COLOR["border_default"],
            highlightcolor=theme.COLOR["brand_primary"],
        )
        self.keywords.pack(fill="x", padx=(indent, 0), pady=(_px(self, 8), _px(self, 12)))
        self._set_keywords(cfg.sensitive_keywords)

        ttk.Checkbutton(body, text="학교 정보보안 지침을 확인했습니다 (필수)", variable=self.acked).pack(anchor="w")
        _note(
            body, "쪽지에는 학생·교직원의 개인정보가 있을 수 있습니다. 소속 학교의 지침에 맞는 보안 수준을 선택하십시오."
        ).pack(fill="x", padx=(indent, 0))
        self._sync()

    def _set_keywords(self, words: list[str]) -> None:
        self.keywords.configure(state="normal")
        self.keywords.delete("1.0", "end")
        self.keywords.insert("1.0", ", ".join(words))

    def _sync(self) -> None:
        on = self.downgrade.get()
        self.keywords.configure(
            state="normal" if on else "disabled",
            foreground=theme.COLOR["text_primary" if on else "text_muted"],
            background=theme.COLOR["bg_surface" if on else "bg_subtle"],
        )
        _set_enabled([self._reset_btn], on)

    def validate(self) -> Optional[str]:
        if self.downgrade.get() and not parse_keywords(self.keywords.get("1.0", "end")):
            return "민감어를 한 개 이상 입력하십시오. '기본값'을 누르면 처음 목록으로 돌아갑니다."
        if not self.acked.get():
            return "'학교 정보보안 지침을 확인했습니다'를 선택해야 진행할 수 있습니다."
        return None

    def apply(self, cfg: AppConfig) -> None:
        cfg.privacy_mode = self.mode.get()  # type: ignore[assignment]
        cfg.mask_sender_name = not self.include_sender.get()
        cfg.auto_downgrade_sensitive = self.downgrade.get()
        cfg.sensitive_keywords = parse_keywords(self.keywords.get("1.0", "end"))
        cfg.security_policy_acked = self.acked.get()


class AiPanel(ttk.Frame):
    """선택 AI 요약·추출 설정 (로컬 CLI 또는 클라우드 API 키)."""

    def __init__(self, parent: tk.Misc, cfg: AppConfig) -> None:
        super().__init__(parent)
        self.enabled = tk.BooleanVar(self, cfg.enable_ai)
        self.connection = tk.StringVar(self, "cli" if cfg.ai_mode == "cli" else "api")
        self.provider = tk.StringVar(self, _AI_PROVIDERS.get(cfg.ai_provider, _AI_PROVIDERS["openai"]))
        self.api_key = tk.StringVar(self, cfg.ai_api_key)
        self.cli_provider = tk.StringVar(self, _AI_CLIS.get(cfg.ai_cli_provider, _AI_CLIS["claude_code"]))
        self.cli_path = tk.StringVar(self, cfg.ai_cli_path)
        self.cli_model = tk.StringVar(self, cfg.ai_cli_model)
        self.mode = tk.StringVar(self, "all" if cfg.ai_scope == "all" else "ambiguous_only")
        self._busy = False
        gap = _px(self, 8)

        box = ttk.Frame(
            _section(self, "AI 요약 (선택)", "AI가 쪽지에서 기한과 할 일을 찾아 정리합니다."), style="Card.TFrame"
        )
        box.pack(fill="x")
        box.columnconfigure(0, weight=1)
        ttk.Checkbutton(box, text="AI 요약 사용", variable=self.enabled, command=self._sync).grid(
            row=0, column=0, sticky="w"
        )
        connections = ttk.Frame(box, style="Card.TFrame")
        connections.grid(row=1, column=0, sticky="w", pady=(gap, 0))
        self._cli_radio = ttk.Radiobutton(
            connections, text="로컬 CLI 연동 (API 키 불필요)", value="cli", variable=self.connection, command=self._switch
        )
        self._api_radio = ttk.Radiobutton(
            connections, text="클라우드 API 키", value="api", variable=self.connection, command=self._switch
        )
        for w in (self._cli_radio, self._api_radio):
            w.pack(side="left", padx=(0, _px(self, 16)))
        # 전송 내용이 연결 방식마다 다르다. 전송 보안 수준이 적용된다고 오해하지 않게 알린다.
        self._privacy_note = _note(box, "")
        self._privacy_note.grid(row=2, column=0, sticky="ew", pady=(_px(self, 4), gap))

        self._api_form = self._build_api_form(box)
        self._cli_form = self._build_cli_form(box)
        for form in (self._api_form, self._cli_form):
            form.grid(row=3, column=0, sticky="ew")

        modes = ttk.Frame(box, style="Card.TFrame")
        modes.grid(row=4, column=0, sticky="w", pady=gap)
        self._mode_widgets: list[tk.Widget] = [
            ttk.Radiobutton(
                modes, text="애매한 쪽지만 AI 보정 (비용 최소, 추천)", value="ambiguous_only", variable=self.mode
            ),
            ttk.Radiobutton(modes, text="모든 쪽지 AI 요약·추출", value="all", variable=self.mode),
        ]
        for w in self._mode_widgets:
            w.pack(anchor="w")
        tests = ttk.Frame(box, style="Card.TFrame")
        tests.grid(row=5, column=0, sticky="w")
        self._test_btn = _button(tests, "AI 연결 테스트", self.test_connection)
        self._cli_test_btn = _button(tests, "CLI 연결 테스트", self.test_connection)
        for button in (self._test_btn, self._cli_test_btn):
            button.grid(row=0, column=0)
        self.status = _note(box, "", style="Card.TLabel")
        self.status.grid(row=6, column=0, sticky="ew", pady=(_px(self, 12), 0))
        self._switch()

    def _build_api_form(self, parent: tk.Misc) -> ttk.Frame:
        gap = _px(self, 8)
        form = ttk.Frame(parent, style="Card.TFrame")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="제공사", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        self._provider_box = ttk.Combobox(
            form, textvariable=self.provider, values=list(_AI_PROVIDERS.values()), state="readonly", width=20
        )
        self._provider_box.grid(row=0, column=1, sticky="w", padx=gap, pady=gap)
        ttk.Label(form, text="API 키", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        self._key_entry = ttk.Entry(form, textvariable=self.api_key, show="●")
        self._key_entry.grid(row=1, column=1, sticky="ew", padx=(gap, 0))
        return form

    def _build_cli_form(self, parent: tk.Misc) -> ttk.Frame:
        gap = _px(self, 8)
        form = ttk.Frame(parent, style="Card.TFrame")
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="CLI 선택", style="Card.TLabel").grid(row=0, column=0, sticky="w")
        self._cli_box = ttk.Combobox(
            form, textvariable=self.cli_provider, values=list(_AI_CLIS.values()), state="readonly", width=24
        )
        self._cli_box.grid(row=0, column=1, sticky="w", padx=gap, pady=gap)
        self._cli_box.bind("<<ComboboxSelected>>", self._on_cli_selected)
        ttk.Label(form, text="실행 파일", style="Card.TLabel").grid(row=1, column=0, sticky="w")
        path_entry = ttk.Entry(form, textvariable=self.cli_path)
        path_entry.grid(row=1, column=1, sticky="ew", padx=gap)
        find_btn = _button(form, "자동 찾기", self.find_cli)
        find_btn.grid(row=1, column=2)
        browse_btn = _button(form, "찾아보기", self.browse_cli)
        browse_btn.grid(row=1, column=3, padx=(gap, 0))
        self.cli_status = _note(form, "", style="Card.TLabel")
        self.cli_status.grid(row=2, column=1, columnspan=3, sticky="ew", padx=(gap, 0), pady=gap)
        ttk.Label(form, text="모델", style="Card.TLabel").grid(row=3, column=0, sticky="w")
        model_entry = ttk.Entry(form, textvariable=self.cli_model)
        model_entry.grid(row=3, column=1, columnspan=3, sticky="ew", padx=(gap, 0))
        _note(form, "비워두면 CLI 기본 모델 사용").grid(row=4, column=1, columnspan=3, sticky="ew", padx=(gap, 0))
        self._cli_widgets: list[tk.Widget] = [path_entry, find_btn, browse_btn, model_entry]
        return form

    def _uses_cli(self) -> bool:
        return self.connection.get() == "cli"

    def _switch(self) -> None:
        cli = self._uses_cli()
        self._privacy_note.configure(text=_AI_NOTES["cli" if cli else "api"])
        for widget, shown in (
            (self._cli_form, cli), (self._cli_test_btn, cli), (self._api_form, not cli), (self._test_btn, not cli)
        ):
            if shown:
                widget.grid()
            else:
                widget.grid_remove()
        self.status.grid_remove()  # 다른 연결 방식의 시험 결과를 남겨 두지 않는다.
        self._sync()
        if cli:
            self._detect_cli()

    def _sync(self) -> None:
        on = self.enabled.get()
        idle = on and not self._busy
        self._provider_box.configure(state="readonly" if idle else "disabled")
        self._cli_box.configure(state="readonly" if idle else "disabled")
        _set_enabled([self._cli_radio, self._api_radio, self._test_btn, self._cli_test_btn], idle)
        _set_enabled([self._key_entry, *self._cli_widgets], idle)
        _set_enabled(self._mode_widgets, on)

    def _provider_key(self) -> str:
        return next(k for k, v in _AI_PROVIDERS.items() if v == self.provider.get())

    # 로컬 CLI

    def _cli_key(self) -> str:
        return next(k for k, v in _AI_CLIS.items() if v == self.cli_provider.get())

    def _cli_path_value(self) -> str:
        # 탐색기의 '경로로 복사'는 경로를 큰따옴표로 감싼다.
        return self.cli_path.get().strip().strip('"')

    def _on_cli_selected(self, _event: Optional[tk.Event] = None) -> None:
        self._cli_box.selection_clear()
        self.cli_path.set("")  # 앞서 고른 CLI의 경로로 다른 CLI를 실행하지 않게 한다.
        self.status.grid_remove()
        self._detect_cli()

    def _detect_cli(self, *, fill: bool = False) -> None:
        provider, path = self._cli_key(), self._cli_path_value()
        _set_status(self.cli_status, "실행 파일을 찾는 중입니다…")

        def done(found: Optional[str], _error: Optional[BaseException]) -> None:
            if (provider, path) != (self._cli_key(), self._cli_path_value()):
                return  # 찾는 동안 선택이 바뀌었다.
            if found is None:
                _set_status(
                    self.cli_status, "실행 파일을 찾지 못했습니다. CLI를 설치하거나 '찾아보기'로 지정하십시오.", ok=False
                )
                return
            if fill:
                self.cli_path.set(found)
            _set_status(self.cli_status, f"실행 파일을 찾았습니다.\n{found}", ok=True)

        run_in_background(self, lambda: detect_cli_executable(provider, path), done)

    def find_cli(self) -> None:
        self.cli_path.set("")
        self._detect_cli(fill=True)

    def browse_cli(self) -> None:
        name = filedialog.askopenfilename(
            parent=self,
            title="AI CLI 실행 파일 선택",
            filetypes=[("실행 파일", "*.exe *.cmd *.bat *.ps1"), ("모든 파일", "*.*")],
        )
        if name:
            self.cli_path.set(str(Path(name)))
            self._detect_cli()

    def _cli_error(self) -> Optional[str]:
        if not is_valid_cli_model(self.cli_model.get().strip()):
            return "모델 이름에 쓸 수 없는 글자가 있습니다. 영문·숫자로 된 모델 이름을 입력하거나 비워 두십시오."
        if detect_cli_executable(self._cli_key(), self._cli_path_value()) is None:
            return f"{self.cli_provider.get()} 실행 파일을 찾지 못했습니다. 설치 상태와 경로를 확인하십시오."
        return None

    # 클라우드 API

    def _key_error(self) -> Optional[str]:
        key = self.api_key.get().strip()
        if not key:
            return "AI API 키를 입력하십시오."
        if not key.isascii() or re.search(r"\s", key):
            return "AI API 키에 공백이나 한글이 있습니다. 키 전체를 다시 붙여 넣으십시오."
        return None

    def _problem(self) -> Optional[str]:
        return self._cli_error() if self._uses_cli() else self._key_error()

    def test_connection(self) -> None:
        problem = self._problem()
        if problem:
            _set_status(self.status, problem, ok=False)
            return
        adapter: CloudAIAdapter | LocalCLIAdapter
        if self._uses_cli():
            name = self.cli_provider.get()
            adapter = LocalCLIAdapter(self._cli_key(), self._cli_path_value(), model=self.cli_model.get())
        else:
            name = self.provider.get()
            adapter = CloudAIAdapter(self._provider_key(), self.api_key.get().strip(), mode=self.mode.get())
        self._busy = True
        self._sync()
        _set_status(self.status, f"{name} 연결을 확인하는 중입니다…")

        def done(_value: Any, error: Optional[BaseException]) -> None:
            self._busy = False
            self._sync()
            if error is not None:
                logger.info("AI 연결 확인 실패: %s", type(error).__name__)
                _set_status(self.status, describe_ai_error(error), ok=False)
            else:
                _set_status(self.status, f"{name} 연결이 정상입니다.", ok=True)

        run_in_background(self, adapter.test_connection, done)

    def validate(self) -> Optional[str]:
        problem = self._problem() if self.enabled.get() else None
        if problem:
            return f"{problem}\nAI를 쓰지 않으려면 'AI 요약 사용'의 선택을 해제하십시오."
        return None

    def apply(self, cfg: AppConfig) -> None:
        cfg.enable_ai = self.enabled.get()
        cfg.ai_mode = "cli" if self._uses_cli() else "api"
        cfg.ai_provider = self._provider_key()
        cfg.ai_api_key = self.api_key.get().strip()
        cfg.ai_cli_provider = self._cli_key()
        cfg.ai_cli_path = self._cli_path_value()
        cfg.ai_cli_model = self.cli_model.get().strip()
        cfg.ai_scope = "all" if self.mode.get() == "all" else "ambiguous_only"


# ---- 창 ----


class Stepper(ttk.Frame):
    """진행 단계 표시줄. 완료는 녹색 ✓, 현재는 파란색 ●, 대기는 회색이다."""

    def __init__(self, parent: tk.Misc, titles: tuple[str, ...]) -> None:
        super().__init__(parent, style="Canvas.TFrame")
        self._titles = titles
        size = _px(self, 24)
        self._circles = {
            state: _rounded_image(self, size, size // 2, theme.COLOR[color], theme.COLOR[color])
            for state, color in (("done", "success_text"), ("current", "brand_primary"), ("waiting", "text_muted"))
        }
        canvas = theme.COLOR["bg_canvas"]
        self._numbers: list[tk.Label] = []
        self._labels: list[tk.Label] = []
        self._lines: list[tk.Frame] = []
        for i in range(len(titles)):
            if i:
                line = tk.Frame(self, height=_px(self, 2))
                line.grid(row=0, column=i * 3 - 1, sticky="ew", padx=_px(self, 12))
                self.columnconfigure(i * 3 - 1, weight=1)
                self._lines.append(line)
            number = tk.Label(
                self, text=str(i + 1), compound="center", borderwidth=0, background=canvas,
                foreground=theme.COLOR["text_inverse"], font=(theme.FONT_FAMILY, 9, "bold"),
            )
            number.grid(row=0, column=i * 3)
            label = tk.Label(self, borderwidth=0, background=canvas)
            label.grid(row=0, column=i * 3 + 1, padx=(_px(self, 8), 0))
            self._numbers.append(number)
            self._labels.append(label)

    def show(self, current: int) -> None:
        c = theme.COLOR
        for i, title in enumerate(self._titles):
            state = "done" if i < current else ("current" if i == current else "waiting")
            mark, color = {
                "done": ("✓ ", c["success_text"]), "current": ("● ", c["brand_primary"]), "waiting": ("", c["text_muted"])
            }[state]
            self._numbers[i].configure(image=self._circles[state])
            self._labels[i].configure(
                text=mark + title,
                foreground=color,
                font=(theme.FONT_FAMILY, 10, "bold" if state == "current" else "normal"),
            )
        for i, line in enumerate(self._lines):
            line.configure(background=c["brand_primary"] if i < current else c["border_default"])


def _footer(window: tk.Toplevel) -> ttk.Frame:
    footer = ttk.Frame(window, style="Footer.TFrame", padding=(_px(window, _PAD), _px(window, 12)))
    footer.pack(side="bottom", fill="x")
    divider(window).pack(side="bottom", fill="x")
    return footer


class SetupWizard(tk.Toplevel):
    """첫 실행 마법사. 닫힌 뒤 result가 AppConfig이면 완료, None이면 취소이다."""

    _TITLES = ("DB 찾기", "알림 채널", "보안·시작")

    def __init__(self, parent: tk.Misc, cfg: AppConfig) -> None:
        super().__init__(parent, background=theme.COLOR["bg_canvas"])
        self.title(f"{APP_DISPLAY_NAME} 첫 실행 설정")
        self._cfg = cfg
        self.result: Optional[AppConfig] = None
        self._step = 0

        header = brand_header(self, f"{APP_DISPLAY_NAME} 첫 실행 설정")
        header.configure(padding=(_px(self, _PAD), _px(self, 12)))
        header.pack(fill="x")
        divider(self).pack(fill="x")
        self._stepper = Stepper(self, self._TITLES)
        self._stepper.pack(fill="x", padx=_px(self, 32), pady=(_px(self, 16), _px(self, 12)))

        footer = _footer(self)
        # Tab 키가 화면의 왼쪽부터 차례로 움직이도록 만드는 순서를 화면 순서에 맞춘다.
        _button(footer, "취소", self.cancel).pack(side="left")
        self._back_btn = _button(footer, "이전", self.go_back)
        self._next_btn = _button(footer, "다음", self.go_next, "Primary")
        self._next_btn.pack(side="right")
        self._back_btn.pack(side="right", padx=_px(self, 8))

        self._pages = [ScrollFrame(self, top=theme.SPACE["150"]) for _ in self._TITLES]
        self.db = DbPanel(self._pages[0].body, cfg)
        self.channel = ChannelPanel(self._pages[1].body, cfg)
        self.security = SecurityPanel(self._pages[2].body, cfg)
        self.startup = StartupPanel(self._pages[2].body, cfg)
        for panel in (self.db, self.channel, self.security, self.startup):
            panel.pack(fill="x")
        self._panels = [[self.db], [self.channel], [self.security, self.startup]]

        _bind_wheel(self)
        _place_window(self, 720, 760)
        self.protocol("WM_DELETE_WINDOW", self.cancel)
        self._show_step()
        self.lift()
        self.focus_force()

    def _show_step(self) -> None:
        for page in self._pages:
            page.pack_forget()
        self._pages[self._step].pack(fill="both", expand=True)
        self._stepper.show(self._step)
        self._back_btn.configure(state="normal" if self._step else "disabled")
        self._next_btn.configure(text="완료" if self._step == len(self._pages) - 1 else "다음")

    def go_back(self) -> None:
        self._step = max(0, self._step - 1)
        self._show_step()

    def go_next(self) -> None:
        for panel in self._panels[self._step]:
            problem = panel.validate()
            if problem:
                messagebox.showwarning(APP_DISPLAY_NAME, problem, parent=self)
                return
        if self._step < len(self._pages) - 1:
            self._step += 1
            self._show_step()
            return
        draft = replace(self._cfg)
        for panels in self._panels:
            for panel in panels:
                panel.apply(draft)
        draft.setup_completed = True
        if _commit(draft, self):
            self.result = draft
            self.destroy()

    def cancel(self) -> None:
        if messagebox.askyesno(
            APP_DISPLAY_NAME, "설정을 취소하고 쪽집사를 종료합니까?\n입력한 내용은 저장되지 않습니다.", parent=self
        ):
            self.destroy()


def run_setup_wizard(root: tk.Tk, cfg: AppConfig) -> Optional[AppConfig]:
    """마법사를 띄우고 닫힐 때까지 기다린다. 취소하면 None."""
    wizard = SetupWizard(root, cfg)
    root.wait_window(wizard)
    return wizard.result


class UpdatePanel(ttk.Frame):
    """현재 버전 표시 및 GitHub 릴리스 업데이트 확인."""

    def __init__(
        self, parent: tk.Misc, on_update_found: Optional[Callable[[Any], None]] = None
    ) -> None:
        super().__init__(parent)
        self._on_update_found = on_update_found
        self._busy = False
        body = _section(
            self,
            "프로그램 정보 / 업데이트",
            f"현재 버전: v{__version__} · GitHub 최신 릴리스를 확인하고 SHA-256 검증 후 1클릭으로 업데이트합니다.",
        )
        actions = ttk.Frame(body, style="Card.TFrame")
        actions.pack(anchor="w")
        self._check_btn = _button(actions, "업데이트 확인", self.check_update)
        self._check_btn.pack(side="left")
        _link(actions, "GitHub 릴리스 열기 ↗", f"https://github.com/{GITHUB_REPO}/releases").pack(
            side="left", padx=(_px(self, 16), 0)
        )
        self.status = _note(body, "", style="Card.TLabel")
        self.status.pack(fill="x", pady=(_px(self, 12), 0))
        self.status.pack_forget()
        divider(body).pack(fill="x", pady=(_px(self, 16), _px(self, 12)))
        _note(body, f"{APP_COPYRIGHT}\n{APP_DISCLAIMER}").pack(fill="x")

    def check_update(self) -> None:
        if self._busy:
            return
        self._busy = True
        self._check_btn.configure(state="disabled")
        self.status.pack(fill="x", pady=(_px(self, 12), 0))
        _set_status(self.status, "최신 버전을 확인하는 중입니다…")

        def done(release: Any, error: Optional[BaseException]) -> None:
            self._busy = False
            self._check_btn.configure(state="normal")
            if error is not None:
                _set_status(self.status, str(error), ok=False)
                return
            if release is None:
                _set_status(self.status, f"현재 최신 버전(v{__version__})을 사용 중입니다.", ok=True)
                return
            _set_status(self.status, f"새 버전 v{release.version}이 출시되었습니다.", ok=True)
            if self._on_update_found is not None:
                self._on_update_found(release)

        run_in_background(self, check_for_update, done)


class SettingsDialog(tk.Toplevel):
    """설정 창. 저장하면 on_saved(새 설정)을 부르고 닫는다."""

    def __init__(
        self,
        parent: tk.Misc,
        cfg: AppConfig,
        on_saved: Optional[Callable[[AppConfig], None]] = None,
        on_update_found: Optional[Callable[[Any], None]] = None,
    ) -> None:
        super().__init__(parent, background=theme.COLOR["bg_canvas"])
        self.title(f"{APP_DISPLAY_NAME} 설정")
        self._cfg = cfg
        self._on_saved = on_saved

        footer = _footer(self)
        ttk.Label(footer, text=f"{APP_DISPLAY_NAME} v{__version__} · © 2026 blueshadow62", style="Note.TLabel").pack(
            side="left"
        )
        _link(footer, "이용 안내", self._open_usage_notice).pack(side="left", padx=(_px(self, 12), 0))
        cancel_btn = _button(footer, "취소", self.destroy)
        _button(footer, "저장", self.save, "Primary").pack(side="right")
        cancel_btn.pack(side="right", padx=_px(self, 8))

        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=_px(self, 16), pady=_px(self, 16))
        pages = [ScrollFrame(self.notebook) for _ in range(3)]
        for page, text in zip(pages, ("기본 / DB", "알림 / 채널", "보안 / AI(선택)")):
            self.notebook.add(page, text=text)
        self.db = DbPanel(pages[0].body, cfg, allow_unchanged=True)
        self.startup = StartupPanel(pages[0].body, cfg)
        self.update_panel = UpdatePanel(pages[0].body, on_update_found=on_update_found)
        self.channel = ChannelPanel(pages[1].body, cfg)
        self.security = SecurityPanel(pages[2].body, cfg)
        self.ai = AiPanel(pages[2].body, cfg)
        for panel in (self.db, self.startup, self.update_panel, self.channel, self.security, self.ai):
            panel.pack(fill="x")
        self._panels = [
            (0, self.db), (0, self.startup), (1, self.channel), (2, self.security), (2, self.ai)
        ]

        _bind_wheel(self)
        _place_window(self, 740, 780)
        self.lift()
        self.focus_force()

    def _open_usage_notice(self) -> None:
        try:
            path = write_usage_notice()
        except OSError:
            messagebox.showwarning(APP_DISPLAY_NAME, "이용 안내 파일을 만들지 못했습니다.", parent=self)
            return

        try:
            if webbrowser.open(path.as_uri()):
                return
        except (OSError, webbrowser.Error):
            logger.warning("이용 안내 열기 실패")
        messagebox.showwarning(APP_DISPLAY_NAME, f"브라우저를 열지 못했습니다. 파일을 직접 여십시오.\n{path}", parent=self)

    def save(self) -> None:
        for tab, panel in self._panels:
            problem = panel.validate()
            if problem:
                self.notebook.select(tab)
                messagebox.showwarning(APP_DISPLAY_NAME, problem, parent=self)
                return
        draft = replace(self._cfg)
        for _tab, panel in self._panels:
            panel.apply(draft)
        if not _commit(draft, self):
            return
        self.destroy()
        if self._on_saved:
            self._on_saved(draft)

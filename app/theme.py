"""쪽집사 공통 디자인 토큰 및 ttk 스타일 테마 (Profile C: Microsoft Fluent 2 + Atlassian).

Single Source of Truth: DESIGN.md
"""

from __future__ import annotations

import tkinter as tk
from tkinter import font as tkfont, ttk

FONT_FAMILY = "맑은 고딕"

# Profile C Color System (WCAG 2.1 AA)
COLOR = {
    "bg_canvas": "#F5F7FA",
    "bg_surface": "#FFFFFF",
    "bg_subtle": "#EEF2F6",
    "bg_hover": "#F1F5F9",
    "border_subtle": "#E2E8F0",
    "border_default": "#CBD5E1",
    "border_strong": "#94A3B8",
    "text_primary": "#111827",
    "text_secondary": "#4B5563",
    "text_muted": "#6B7280",
    "text_inverse": "#FFFFFF",
    "brand_primary": "#1D4ED8",
    "brand_hover": "#1E40AF",
    "brand_subtle": "#EFF6FF",
    "brand_border": "#BFDBFE",
    "success_text": "#15803D",
    "success_bg": "#F0FDF4",
    "success_border": "#BBF7D0",
    "warning_text": "#B45309",
    "warning_bg": "#FFFBEB",
    "warning_border": "#FDE68A",
    "danger_text": "#B91C1C",
    "danger_bg": "#FEF2F2",
    "danger_border": "#FECACA",
}

# 4px base / 8px major rhythm
SPACE = {
    "0": 0,
    "025": 2,
    "050": 4,
    "075": 6,
    "100": 8,
    "150": 12,
    "200": 16,
    "250": 20,
    "300": 24,
    "400": 32,
}


def px(widget: tk.Misc, value: int) -> int:
    """96dpi 기준 논리 픽셀을 현재 화면 배율에 맞춰 변환."""
    return round(value * widget.winfo_fpixels("1i") / 96)


def apply_theme(root: tk.Tk) -> ttk.Style:
    """clam 테마 기반으로 Profile C (Fluent 2 + Atlassian) 스타일을 root에 적용."""
    root.configure(background=COLOR["bg_canvas"])

    for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont", "TkCaptionFont"):
        tkfont.nametofont(name, root=root).configure(family=FONT_FAMILY, size=10)

    style = ttk.Style(root)
    if "clam" in style.theme_names():
        style.theme_use("clam")

    # ---- Frames & Surfaces ----
    style.configure("TFrame", background=COLOR["bg_canvas"])
    style.configure("Canvas.TFrame", background=COLOR["bg_canvas"])
    style.configure("Header.TFrame", background=COLOR["bg_surface"])
    style.configure("Footer.TFrame", background=COLOR["bg_surface"])
    style.configure("Card.TFrame", background=COLOR["bg_surface"])
    style.configure("Subtle.TFrame", background=COLOR["bg_subtle"])
    style.configure("TSeparator", background=COLOR["border_subtle"])

    # ---- Labels & Typography Hierarchy ----
    style.configure("TLabel", background=COLOR["bg_canvas"], foreground=COLOR["text_primary"])
    style.configure("Card.TLabel", background=COLOR["bg_surface"], foreground=COLOR["text_primary"])
    style.configure(
        "Title.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        font=(FONT_FAMILY, 14, "bold"),
    )
    style.configure(
        "Section.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        font=(FONT_FAMILY, 11, "bold"),
    )
    style.configure(
        "Note.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_secondary"],
        font=(FONT_FAMILY, 9),
    )
    style.configure(
        "CanvasNote.TLabel",
        background=COLOR["bg_canvas"],
        foreground=COLOR["text_secondary"],
        font=(FONT_FAMILY, 9),
    )
    style.configure(
        "Ok.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["success_text"],
        font=(FONT_FAMILY, 9, "bold"),
    )
    style.configure(
        "Warn.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["warning_text"],
        font=(FONT_FAMILY, 9, "bold"),
    )
    style.configure(
        "Error.TLabel",
        background=COLOR["bg_surface"],
        foreground=COLOR["danger_text"],
        font=(FONT_FAMILY, 9, "bold"),
    )

    # ---- Semantic Pill Badges ----
    for style_name, fg, bg in (
        ("BadgeOk.TLabel", COLOR["success_text"], COLOR["success_bg"]),
        ("BadgeWarn.TLabel", COLOR["warning_text"], COLOR["warning_bg"]),
        ("BadgeError.TLabel", COLOR["danger_text"], COLOR["danger_bg"]),
        ("BadgeNeutral.TLabel", COLOR["text_secondary"], COLOR["bg_subtle"]),
        ("BadgeBrand.TLabel", COLOR["brand_primary"], COLOR["brand_subtle"]),
    ):
        style.configure(
            style_name,
            background=bg,
            foreground=fg,
            font=(FONT_FAMILY, 9, "bold"),
            padding=(10, 4),
        )

    # ---- Buttons (Max 1 Primary CTA per window/section) ----
    style.configure(
        "TButton",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        bordercolor=COLOR["border_default"],
        lightcolor=COLOR["bg_surface"],
        darkcolor=COLOR["border_default"],
        padding=(14, 7),
        relief="solid",
        borderwidth=1,
    )
    style.map(
        "TButton",
        background=[
            ("disabled", COLOR["bg_subtle"]),
            ("pressed", COLOR["bg_subtle"]),
            ("active", COLOR["bg_hover"]),
        ],
        foreground=[("disabled", COLOR["text_muted"])],
        bordercolor=[("focus", COLOR["brand_primary"]), ("active", COLOR["border_strong"])],
    )

    style.configure(
        "Secondary.TButton",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        bordercolor=COLOR["border_default"],
        padding=(14, 7),
        relief="solid",
        borderwidth=1,
    )
    style.map(
        "Secondary.TButton",
        background=[
            ("disabled", COLOR["bg_subtle"]),
            ("pressed", COLOR["bg_subtle"]),
            ("active", COLOR["bg_hover"]),
        ],
        foreground=[("disabled", COLOR["text_muted"])],
    )

    style.configure(
        "Primary.TButton",
        background=COLOR["brand_primary"],
        foreground=COLOR["text_inverse"],
        bordercolor=COLOR["brand_primary"],
        lightcolor=COLOR["brand_primary"],
        darkcolor=COLOR["brand_hover"],
        font=(FONT_FAMILY, 10, "bold"),
        padding=(18, 7),
        relief="flat",
        borderwidth=0,
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", COLOR["border_strong"]),
            ("pressed", COLOR["brand_hover"]),
            ("active", COLOR["brand_hover"]),
        ],
        foreground=[("disabled", COLOR["bg_surface"])],
    )

    style.configure(
        "Danger.TButton",
        background=COLOR["danger_bg"],
        foreground=COLOR["danger_text"],
        bordercolor=COLOR["danger_border"],
        padding=(14, 7),
        relief="solid",
        borderwidth=1,
    )
    style.map(
        "Danger.TButton",
        background=[("active", COLOR["danger_border"]), ("pressed", COLOR["danger_border"])],
    )

    # ---- Checkbutton / Radiobutton (Card Surface Matched) ----
    for cls in ("TCheckbutton", "TRadiobutton"):
        style.configure(
            cls,
            background=COLOR["bg_surface"],
            foreground=COLOR["text_primary"],
            focuscolor=COLOR["brand_subtle"],
            padding=(2, 3),
        )
        style.map(
            cls,
            background=[("active", COLOR["bg_surface"])],
            foreground=[("disabled", COLOR["text_muted"])],
        )

    # ---- Inputs (Entry / Combobox) ----
    style.configure(
        "TEntry",
        fieldbackground=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        bordercolor=COLOR["border_default"],
        lightcolor=COLOR["bg_surface"],
        darkcolor=COLOR["border_default"],
        padding=(8, 6),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", COLOR["brand_primary"])],
        fieldbackground=[("disabled", COLOR["bg_subtle"])],
    )
    style.configure(
        "TCombobox",
        fieldbackground=COLOR["bg_surface"],
        background=COLOR["bg_subtle"],
        foreground=COLOR["text_primary"],
        bordercolor=COLOR["border_default"],
        padding=(8, 5),
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", COLOR["bg_surface"]), ("disabled", COLOR["bg_subtle"])],
    )

    # ---- LabelFrame (Clean Card-like Group) ----
    style.configure(
        "TLabelframe",
        background=COLOR["bg_surface"],
        bordercolor=COLOR["border_subtle"],
        relief="solid",
        borderwidth=1,
    )
    style.configure(
        "TLabelframe.Label",
        background=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        font=(FONT_FAMILY, 10, "bold"),
    )

    # ---- Notebook Tabs ----
    style.configure("TNotebook", background=COLOR["bg_canvas"], borderwidth=0, tabmargins=(0, 0, 0, 0))
    style.configure(
        "TNotebook.Tab",
        background=COLOR["bg_subtle"],
        foreground=COLOR["text_secondary"],
        padding=(16, 8),
        borderwidth=0,
        font=(FONT_FAMILY, 10),
    )
    style.map(
        "TNotebook.Tab",
        background=[("selected", COLOR["bg_surface"]), ("active", COLOR["bg_hover"])],
        foreground=[("selected", COLOR["brand_primary"])],
        font=[("selected", (FONT_FAMILY, 10, "bold"))],
    )

    # ---- Treeview ----
    line_h = tkfont.nametofont("TkDefaultFont", root=root).metrics("linespace")
    style.configure(
        "Treeview",
        background=COLOR["bg_surface"],
        fieldbackground=COLOR["bg_surface"],
        foreground=COLOR["text_primary"],
        bordercolor=COLOR["border_subtle"],
        rowheight=line_h + 12,
    )
    style.configure(
        "Treeview.Heading",
        background=COLOR["bg_subtle"],
        foreground=COLOR["text_secondary"],
        bordercolor=COLOR["border_subtle"],
        font=(FONT_FAMILY, 9, "bold"),
        padding=(8, 6),
    )
    style.map(
        "Treeview",
        background=[("selected", COLOR["brand_subtle"])],
        foreground=[("selected", COLOR["brand_primary"])],
    )

    # ---- Scrollbar ----
    style.configure(
        "Vertical.TScrollbar",
        background=COLOR["border_default"],
        troughcolor=COLOR["bg_canvas"],
        bordercolor=COLOR["bg_canvas"],
        arrowcolor=COLOR["text_secondary"],
    )
    return style


def make_card(parent: tk.Misc, *, padding: int = SPACE["250"]) -> ttk.Frame:
    """1px 얇은 테두리(#E2E8F0)가 있는 흰색 카드 서피스 프레임을 만들어 내부 body를 반환."""
    outer = tk.Frame(
        parent,
        background=COLOR["bg_surface"],
        highlightthickness=1,
        highlightbackground=COLOR["border_subtle"],
        highlightcolor=COLOR["border_subtle"],
        bd=0,
    )
    inner = ttk.Frame(outer, style="Card.TFrame", padding=px(parent, padding))
    inner.pack(fill="both", expand=True)
    # 호출자가 outer를 pack/grid하고 inner에 위젯을 넣거나, outer.body로 접근할 수 있게 연결
    outer.body = inner  # type: ignore[attr-defined]
    return outer  # type: ignore[return-value]

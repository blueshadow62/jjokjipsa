# 쪽집사 (Jjokjipsa) Design System Specification

- **Selected Official Profile**: **Profile C — Productivity & Team Collaboration (Microsoft Fluent 2 + Atlassian Design System)**
- **Single-System Rule**: Do not mix conflicting design systems within this project. Both web HTML reports (`app/dry_run.py`) and Windows desktop GUI (`app/theme.py`, `app/ui.py`, `app/main.py`) share the exact tokens below.

## 1. Core Tokens (Profile C)
- **Spacing (4px base / 8px major rhythm)**: `0, 2, 4, 6, 8, 12, 16, 20, 24, 32, 40, 48, 64px`
  - Rule: Inner card padding (`20px`) ≤ outer gap between sibling cards (`16px~24px`) ≤ section gap (`32px`).
- **Radius**: `none 0px`, `sm 4px`, `md 8px` (controls), `lg 12px` (cards), `pill 9999px` (badges).
- **Typography**: `Display 32px > H1 24px > H2 20px > H3 16px ≥ Body 14px ≥ Caption 12px`. Numeric KPIs and table counters use `tabular-nums`.
- **Control Heights**: Desktop default `36px` (`--control-height-md`), Mobile `< 600px` minimum `44px` (`--control-height-lg`).
- **CTA Hierarchy**: Maximum **1 Primary CTA** (`#1D4ED8`) per viewport/window; all other actions use Secondary (`#FFFFFF` / `#CBD5E1`) or Danger (`#B91C1C` / `#FEF2F2`).

## 2. Color Palette (WCAG 2.1 AA)
- **Canvas**: `#F5F7FA` · **Surface (Card)**: `#FFFFFF` · **Subtle**: `#EEF2F6` · **Hover**: `#F1F5F9`
- **Border**: Subtle `#E2E8F0` · Default `#CBD5E1` · Strong `#94A3B8`
- **Text**: Primary `#111827` · Secondary `#4B5563` · Muted `#6B7280` · Inverse `#FFFFFF`
- **Brand**: Primary `#1D4ED8` · Hover `#1E40AF` · Subtle `#EFF6FF` · Border `#BFDBFE`
- **Semantic**:
  - Success: Text `#15803D`, Bg `#F0FDF4`, Border `#BBF7D0`
  - Warning: Text `#B45309`, Bg `#FFFBEB`, Border `#FDE68A`
  - Danger: Text `#B91C1C`, Bg `#FEF2F2`, Border `#FECACA`

## 3. Responsive & Print Rules (HTML Reports)
- 12-column desktop (`max-width: 1280px`, margin `32px`), 8-column tablet (`834px`, margin `24px`), 4-column mobile (`390px`, margin `16px`).
- Zero horizontal page overflow (`scrollWidth <= clientWidth`); all wide tables wrapped in `.ds-table-scroll`.
- Zero raw pixel literals in HTML/CSS (`audit_tokens.py` must pass with 0 violations).

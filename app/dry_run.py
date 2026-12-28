"""로컬 모의고사 리포트: 지난 쪽지로 추출 정확도를 O/X 평가하는 오프라인 HTML 1개를 만든다.

디자인 시스템: Profile C (Microsoft Fluent 2 + Atlassian Design System, DESIGN.md)
사용: python -m app.dry_run --start 2026-11-01 --end 2026-11-30 --out report.html
"""

from __future__ import annotations

import argparse
import os
import random
import re
import sys
from datetime import date, timedelta
from html import escape
from pathlib import Path
from typing import Optional, Sequence

from app import APP_COPYRIGHT, APP_DISCLAIMER, APP_DISPLAY_NAME, __version__
from app.collect import fetch_messages_by_date_range
from app.discovery import find_best_db
from app.extract import extract_todos
from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.privacy import sanitize_text

MISS_SAMPLE_SIZE = 30
_TITLE_LEN = 60
_EVIDENCE_LEN = 80
_HINT_LEN = 60

_ISO_DATE_RE = re.compile(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)")
# 근거 문구가 전화번호 중간에서 잘리면 privacy의 전체 번호 패턴에 걸리지 않는다.
_PARTIAL_PHONE_RE = re.compile(r"(?<!\d)01[016789][-.\s]?\d{0,4}[-.\s]?\d{0,4}(?!\d)|(?<!\d)\d{3,4}-\d{4}(?!\d)")
_HINT_RE = re.compile(
    r"까지|마감|기한|제출|회신|신청|입력|취합|보고|결재|설문|응답|작성"
    r"|\d{1,2}\s*/\s*\d{1,2}|\d{1,2}\s*월\s*\d{1,2}\s*일|오늘|내일|모레|이번\s*주|다음\s*주|금주|차주"
)


def mask_snippet(text: str, max_len: int, config: Optional[PrivacyConfig] = None) -> str:
    dotted = _ISO_DATE_RE.sub(r"\1.\2.\3", text or "")
    masked = sanitize_text(dotted, config or PrivacyConfig(), max_len=0)
    masked = _PARTIAL_PHONE_RE.sub("[연락처 가림]", masked)
    return masked if len(masked) <= max_len else masked[: max_len - 1].rstrip() + "…"


def _hint(msg: RawMessage) -> str:
    """미추출 쪽지에서 놓쳤을 만한 짧은 단서. 본문 전체는 싣지 않는다."""
    masked = mask_snippet(msg.message_text, sys.maxsize)
    m = _HINT_RE.search(masked)
    if not m:
        return "(기한 단서 없음)"
    left = max(0, m.start() - 20)
    piece = masked[left : left + _HINT_LEN]
    return ("…" if left else "") + piece + ("…" if left + _HINT_LEN < len(masked) else "")


def resolve_range(
    days: int, start: Optional[date], end: Optional[date], today: Optional[date] = None
) -> tuple[date, date]:
    """시작·끝 가운데 빠진 쪽을 days로 채운다 (양 끝 포함)."""
    if days < 1:
        raise ValueError("--days는 1 이상이어야 합니다.")
    span = timedelta(days=days - 1)
    if start and not end:
        end = start + span
    end = end or today or date.today()
    start = start or end - span
    if start > end:
        raise ValueError("--start가 --end보다 늦습니다.")
    return start, end


def _radios(name: str, good: str, bad: str) -> str:
    return (
        '<div class="seg-group">'
        f'<label class="seg-btn seg-o"><input type="radio" name="{name}" value="O"><span>{good}</span></label>'
        f'<label class="seg-btn seg-x"><input type="radio" name="{name}" value="X"><span>{bad}</span></label>'
        "</div>"
    )


def _received(msg: RawMessage) -> str:
    return msg.receive_dt.strftime("%Y-%m-%d %H:%M") if msg.receive_dt else "수신일 미상"


def _todo_row(i: int, msg: RawMessage, todo: ExtractedTodo) -> str:
    if todo.due_date:
        due = f"{todo.due_date:%Y-%m-%d} ({'월화수목금토일'[todo.due_date.weekday()]})"
    else:
        due = "기한 미상"
    if todo.due_time:
        due += f" {todo.due_time}"
    marks = []
    if todo.needs_check:
        marks.append(("warn", "확인 필요"))
    if todo.update_kind != "none":
        kind_map = {"update": ("brand", "수정"), "cancel": ("danger", "취소")}
        marks.append(kind_map[todo.update_kind])
    badges = "".join(f' <span class="badge badge-{cls}">{lbl}</span>' for cls, lbl in marks)
    return (
        f'<tr data-kind="todo" data-name="t{i}" data-msg="{msg.message_key}">'
        f'<td class="ds-tabular">{_received(msg)}<br><small>CM-{msg.message_key}</small></td>'
        f"<td>{escape(mask_snippet(msg.sender_dept, 30))}</td>"
        f"<td>{escape(mask_snippet(msg.title, _TITLE_LEN))}</td>"
        f'<td class="ds-tabular">{due}{badges}</td>'
        f'<td class="num-col ds-tabular"><span class="task-tag">{escape(todo.task_type)}</span><br><small>{todo.confidence:.2f}</small></td>'
        f"<td>{escape(mask_snippet(todo.evidence_snippet, _EVIDENCE_LEN))}</td>"
        f'<td class="ox">{_radios(f"t{i}", "O", "X")}</td></tr>'
    )


def _miss_row(i: int, msg: RawMessage) -> str:
    return (
        f'<tr data-kind="miss" data-name="m{i}" data-msg="{msg.message_key}">'
        f'<td class="ds-tabular">{_received(msg)}<br><small>CM-{msg.message_key}</small></td>'
        f"<td>{escape(mask_snippet(msg.sender_dept, 30))}</td>"
        f"<td>{escape(mask_snippet(msg.title, _TITLE_LEN))}</td>"
        f"<td>{escape(_hint(msg))}</td>"
        f'<td class="ox">{_radios(f"m{i}", "할 일 없음", "누락")}</td></tr>'
    )


_CSS = """
:root {
  --space-0: 0px;
  --space-025: 2px;
  --space-050: 4px;
  --space-075: 6px;
  --space-100: 8px;
  --space-150: 12px;
  --space-200: 16px;
  --space-250: 20px;
  --space-300: 24px;
  --space-400: 32px;
  --space-500: 40px;
  --space-600: 48px;
  --grid-columns: 12;
  --grid-gutter: var(--space-300);
  --grid-margin: var(--space-400);
  --container-max-lg: 1280px;
  --radius-none: 0px;
  --radius-sm: 4px;
  --radius-md: 8px;
  --radius-lg: 12px;
  --radius-pill: 9999px;
  --radius-card: var(--radius-lg);
  --radius-control: var(--radius-md);
  --section-gap: var(--space-400);
  --card-padding: var(--space-250);
  --font-family-sans: "Pretendard Variable", "Pretendard", "Segoe UI", "Apple SD Gothic Neo", "Malgun Gothic", system-ui, -apple-system, sans-serif;
  --font-size-caption: 12px;
  --font-size-body-sm: 13px;
  --font-size-body: 14px;
  --font-size-h3: 16px;
  --font-size-h2: 20px;
  --font-size-h1: 24px;
  --font-size-display: 32px;
  --line-height-h1: 1.33;
  --line-height-h2: 1.4;
  --line-height-body: 1.55;
  --line-height-caption: 1.4;
  --control-height-sm: 32px;
  --control-height-md: 36px;
  --control-height-lg: 44px;
  --control-height-default: var(--control-height-md);
  --color-bg-canvas: #F5F7FA;
  --color-bg-surface: #FFFFFF;
  --color-bg-subtle: #EEF2F6;
  --color-bg-hover: #F1F5F9;
  --color-border-subtle: #E2E8F0;
  --color-border-default: #CBD5E1;
  --color-border-strong: #94A3B8;
  --color-text-primary: #111827;
  --color-text-secondary: #4B5563;
  --color-text-muted: #6B7280;
  --color-text-inverse: #FFFFFF;
  --color-brand-primary: #1D4ED8;
  --color-brand-hover: #1E40AF;
  --color-brand-subtle: #EFF6FF;
  --color-brand-border: #BFDBFE;
  --color-success-text: #15803D;
  --color-success-bg: #F0FDF4;
  --color-success-border: #BBF7D0;
  --color-warning-text: #B45309;
  --color-warning-bg: #FFFBEB;
  --color-warning-border: #FDE68A;
  --color-danger-text: #B91C1C;
  --color-danger-bg: #FEF2F2;
  --color-danger-border: #FECACA;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.06), 0 1px 3px rgba(15, 23, 42, 0.04);
  --shadow-md: 0 4px 12px rgba(15, 23, 42, 0.08), 0 2px 4px rgba(15, 23, 42, 0.04);
  --z-sticky: 100;
}

@media (max-width: 1199px) {
  :root {
    --grid-gutter: var(--space-250);
    --grid-margin: var(--space-300);
  }
}

@media (max-width: 839px) {
  :root {
    --grid-columns: 8;
    --grid-gutter: var(--space-200);
    --grid-margin: var(--space-300);
  }
}

@media (max-width: 599px) {
  :root {
    --grid-columns: 4;
    --grid-gutter: var(--space-150);
    --grid-margin: var(--space-200);
    --control-height-default: var(--control-height-lg);
  }
}

@page {
  size: A4 landscape;
  margin: 12mm;
}

*, *::before, *::after {
  box-sizing: border-box;
}

html {
  font-family: var(--font-family-sans);
  font-size: var(--font-size-body);
  line-height: var(--line-height-body);
  color: var(--color-text-primary);
  background-color: var(--color-bg-canvas);
  -webkit-font-smoothing: antialiased;
}

body {
  margin: var(--space-0);
  min-height: 100vh;
  word-break: keep-all;
  overflow-wrap: anywhere;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}

.ds-container {
  width: 100%;
  max-width: var(--container-max-lg);
  margin-inline: auto;
  padding-inline: var(--grid-margin);
  padding-block: var(--space-300);
}

.ds-tabular {
  font-variant-numeric: tabular-nums;
}

.ds-table-scroll {
  width: 100%;
  overflow-x: auto;
  -webkit-overflow-scrolling: touch;
  background-color: var(--color-bg-surface);
  border: 1px solid var(--color-border-subtle);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-sm);
}

.page-header {
  background-color: var(--color-bg-surface);
  border: 1px solid var(--color-border-subtle);
  border-radius: var(--radius-card);
  padding: var(--card-padding);
  box-shadow: var(--shadow-sm);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--space-200);
  margin-bottom: var(--space-300);
}

.header-main h1 {
  margin: var(--space-0);
  font-size: var(--font-size-h1);
  line-height: var(--line-height-h1);
  color: var(--color-text-primary);
}

.meta-line {
  margin-top: var(--space-100);
  margin-bottom: var(--space-0);
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
}

.notice-line {
  margin-top: var(--space-050);
  margin-bottom: var(--space-0);
  color: var(--color-text-muted);
  font-size: var(--font-size-caption);
  line-height: var(--line-height-caption);
}

.header-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--space-100);
}

.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  min-height: var(--control-height-default);
  padding-inline: var(--space-200);
  padding-block: var(--space-075);
  border-radius: var(--radius-control);
  font-family: inherit;
  font-size: var(--font-size-body);
  font-weight: 600;
  cursor: pointer;
  border: 1px solid var(--color-border-default);
  background-color: var(--color-bg-surface);
  color: var(--color-text-primary);
}

.btn:hover {
  background-color: var(--color-bg-hover);
}

.btn-primary {
  background-color: var(--color-brand-primary);
  border-color: var(--color-brand-primary);
  color: var(--color-text-inverse);
}

.btn-primary:hover {
  background-color: var(--color-brand-hover);
}

.btn-danger {
  background-color: var(--color-danger-bg);
  border-color: var(--color-danger-border);
  color: var(--color-danger-text);
}

.kpi-bar {
  position: sticky;
  top: var(--space-0);
  z-index: var(--z-sticky);
  background-color: var(--color-bg-canvas);
  padding-block: var(--space-150);
  margin-bottom: var(--space-200);
}

.kpi-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-200);
}

.kpi-card {
  background-color: var(--color-bg-surface);
  border: 1px solid var(--color-border-subtle);
  border-radius: var(--radius-card);
  padding: var(--card-padding);
  box-shadow: var(--shadow-sm);
  break-inside: avoid;
}

.kpi-label {
  font-size: var(--font-size-caption);
  color: var(--color-text-secondary);
  font-weight: 600;
}

.kpi-value {
  display: block;
  margin-top: var(--space-050);
  font-size: var(--font-size-display);
  line-height: 1.25;
  font-weight: 700;
  color: var(--color-text-primary);
  text-align: right;
}

.kpi-value.ok {
  color: var(--color-success-text);
}

.kpi-value.warn {
  color: var(--color-warning-text);
}

.kpi-value.brand {
  color: var(--color-brand-primary);
}

.kpi-sub {
  display: block;
  margin-top: var(--space-050);
  font-size: var(--font-size-caption);
  color: var(--color-text-muted);
  text-align: right;
}

.progress-wrap {
  margin-top: var(--space-150);
  background-color: var(--color-bg-subtle);
  border-radius: var(--radius-pill);
  height: var(--space-100);
  overflow: hidden;
}

.progress-fill {
  height: 100%;
  width: 0%;
  background-color: var(--color-brand-primary);
  border-radius: var(--radius-pill);
}

.section-block {
  margin-top: var(--section-gap);
}

.section-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: var(--space-150);
  margin-bottom: var(--space-150);
}

.section-head h2 {
  margin: var(--space-0);
  font-size: var(--font-size-h2);
  line-height: var(--line-height-h2);
  color: var(--color-text-primary);
}

.section-desc {
  margin-top: var(--space-050);
  margin-bottom: var(--space-150);
  color: var(--color-text-secondary);
  font-size: var(--font-size-body);
}

.filter-bar {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-100);
}

.filter-btn {
  min-height: var(--control-height-sm);
  padding-inline: var(--space-150);
  border-radius: var(--radius-pill);
  border: 1px solid var(--color-border-default);
  background-color: var(--color-bg-surface);
  color: var(--color-text-secondary);
  font-family: inherit;
  font-size: var(--font-size-caption);
  font-weight: 600;
  cursor: pointer;
}

.filter-btn.active {
  background-color: var(--color-brand-subtle);
  border-color: var(--color-brand-border);
  color: var(--color-brand-primary);
}

.report-footer {
  margin-top: var(--space-300);
  padding-top: var(--space-150);
  border-top: 1px solid var(--color-border-subtle);
  font-size: var(--font-size-caption);
  color: var(--color-text-muted);
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: var(--space-100);
}

table {
  width: 100%;
  border-collapse: collapse;
  min-width: 760px;
}

thead {
  display: table-header-group;
}

th, td {
  border-bottom: 1px solid var(--color-border-subtle);
  padding-block: var(--space-150);
  padding-inline: var(--space-150);
  text-align: left;
  vertical-align: top;
}

th {
  background-color: var(--color-bg-subtle);
  color: var(--color-text-secondary);
  font-size: var(--font-size-caption);
  font-weight: 700;
  white-space: nowrap;
}

tr {
  break-inside: avoid;
}

tbody tr:hover {
  background-color: var(--color-bg-hover);
}

small {
  color: var(--color-text-muted);
  font-size: var(--font-size-caption);
}

.num-col {
  text-align: right;
  white-space: nowrap;
}

.ox {
  white-space: nowrap;
}

.task-tag {
  display: inline-block;
  padding-inline: var(--space-100);
  padding-block: var(--space-025);
  border-radius: var(--radius-sm);
  background-color: var(--color-bg-subtle);
  color: var(--color-text-primary);
  font-size: var(--font-size-caption);
  font-weight: 600;
}

.badge {
  display: inline-block;
  margin-left: var(--space-050);
  padding-inline: var(--space-100);
  padding-block: var(--space-025);
  border-radius: var(--radius-pill);
  font-size: var(--font-size-caption);
  font-weight: 600;
  white-space: nowrap;
}

.badge-warn {
  background-color: var(--color-warning-bg);
  color: var(--color-warning-text);
  border: 1px solid var(--color-warning-border);
}

.badge-brand {
  background-color: var(--color-brand-subtle);
  color: var(--color-brand-primary);
  border: 1px solid var(--color-brand-border);
}

.badge-danger {
  background-color: var(--color-danger-bg);
  color: var(--color-danger-text);
  border: 1px solid var(--color-danger-border);
}

.seg-group {
  display: inline-flex;
  gap: var(--space-075);
}

.seg-btn {
  display: inline-flex;
  align-items: center;
  gap: var(--space-050);
  min-height: var(--control-height-sm);
  padding-inline: var(--space-150);
  border-radius: var(--radius-control);
  border: 1px solid var(--color-border-default);
  background-color: var(--color-bg-surface);
  font-size: var(--font-size-caption);
  font-weight: 600;
  cursor: pointer;
}

.seg-btn input {
  margin: var(--space-0);
}

tr.O {
  background-color: var(--color-success-bg);
}

tr.X {
  background-color: var(--color-danger-bg);
}

tr.hidden-row {
  display: none;
}

@media (max-width: 839px) {
  .kpi-grid {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 599px) {
  .kpi-grid {
    grid-template-columns: 1fr;
  }
  .kpi-bar {
    position: static;
  }
  .seg-btn, .filter-btn {
    min-height: var(--control-height-lg);
  }
}

@media print {
  .newpage {
    break-before: page;
    margin-top: var(--space-0);
  }
  .kpi-bar {
    position: static;
    padding-block: var(--space-100);
  }
  .header-actions, .filter-bar, .progress-wrap {
    display: none;
  }
  .ds-container {
    max-width: none;
    padding: var(--space-0);
  }
  body {
    background-color: var(--color-bg-surface);
    font-size: var(--font-size-caption);
  }
  table {
    min-width: 0;
  }
}
"""

_JS = """
(function () {
  var rows = [].slice.call(document.querySelectorAll('tr[data-kind]'));
  var main = document.querySelector('main');
  var storeKey = 'jjokjipsa-dryrun-' + main.dataset.report;
  var currentFilter = 'all';

  function pct(n, d) { return d ? (100 * n / d).toFixed(1) + '%' : '-'; }
  function put(id, text) { document.getElementById(id).textContent = text; }
  function picked(row) {
    var el = document.querySelector('input[name="' + row.dataset.name + '"]:checked');
    return el ? el.value : '';
  }

  function applyFilter() {
    rows.forEach(function (row) {
      var v = picked(row);
      var show = currentFilter === 'all'
        || (currentFilter === 'unrated' && !v)
        || (currentFilter === 'bad' && v === 'X');
      row.classList.toggle('hidden-row', !show);
    });
  }

  function update() {
    var n = { todo: { O: 0, X: 0 }, miss: { O: 0, X: 0 } }, total = { todo: 0, miss: 0 };
    var saved = {}, byMsg = {};
    rows.forEach(function (row) {
      var v = picked(row), kind = row.dataset.kind;
      row.classList.remove('O', 'X');
      if (v) row.classList.add(v);
      total[kind]++;
      if (!v) return;
      n[kind][v]++; saved[row.dataset.name] = v;
      if (kind === 'todo') byMsg[row.dataset.msg] = byMsg[row.dataset.msg] || v === 'O';
    });
    var t = n.todo.O + n.todo.X, m = n.miss.O + n.miss.X;
    var pEl = document.getElementById('precision');
    var pVal = t ? (100 * n.todo.O / t) : -1;
    pEl.textContent = pct(n.todo.O, t);
    pEl.className = 'kpi-value ds-tabular' + (pVal >= 90 ? ' ok' : (pVal >= 0 ? ' warn' : ''));
    put('precision-n', n.todo.O + ' / 평가 ' + t + ' / 전체 ' + total.todo);

    var mEl = document.getElementById('missrate');
    var mVal = m ? (100 * n.miss.X / m) : -1;
    mEl.textContent = pct(n.miss.X, m);
    mEl.className = 'kpi-value ds-tabular' + (mVal >= 0 && mVal <= 10 ? ' ok' : (mVal > 10 ? ' warn' : ''));
    put('missrate-n', n.miss.X + ' / 평가 ' + m + ' / 표본 ' + total.miss);

    var keys = Object.keys(byMsg), good = keys.filter(function (k) { return byMsg[k]; }).length;
    var hasMisses = +main.dataset.unextracted === 0 || m > 0;
    var found = keys.length ? good / keys.length * +main.dataset.extracted : 0;
    var missed = m ? n.miss.X / m * +main.dataset.unextracted : 0;
    var rEl = document.getElementById('recall');
    rEl.textContent = keys.length && hasMisses ? pct(found, found + missed) : '-';
    rEl.className = 'kpi-value ds-tabular brand';

    var doneAll = t + m, totalAll = total.todo + total.miss;
    var bar = document.getElementById('progress-fill');
    if (bar) bar.style.width = totalAll ? (100 * doneAll / totalAll).toFixed(1) + '%' : '0%';
    applyFilter();
    try { localStorage.setItem(storeKey, JSON.stringify(saved)); } catch (e) {}
  }

  try {
    var old = JSON.parse(localStorage.getItem(storeKey) || '{}');
    Object.keys(old).forEach(function (name) {
      var el = document.querySelector('input[name="' + name + '"][value="' + old[name] + '"]');
      if (el) el.checked = true;
    });
  } catch (e) {}

  document.addEventListener('change', update);
  document.querySelectorAll('.filter-btn').forEach(function (btn) {
    btn.addEventListener('click', function () {
      currentFilter = btn.dataset.filter;
      document.querySelectorAll('.filter-btn').forEach(function (b) { b.classList.remove('active'); });
      btn.classList.add('active');
      applyFilter();
    });
  });
  document.getElementById('reset').addEventListener('click', function () {
    if (!confirm('평가를 모두 지웁니까?')) return;
    document.querySelectorAll('input:checked').forEach(function (el) { el.checked = false; });
    update();
  });
  update();
})();
"""


def render_report(messages: Sequence[RawMessage], start: date, end: date, *, seed: int) -> str:
    pairs = [(m, extract_todos(m)) for m in messages]
    todos = [(m, t) for m, ts in pairs for t in ts]
    unextracted = [m for m, ts in pairs if not ts]
    sample = random.Random(seed).sample(unextracted, min(MISS_SAMPLE_SIZE, len(unextracted)))
    sample.sort(key=lambda m: m.message_key)

    todo_rows = "\n".join(_todo_row(i, m, t) for i, (m, t) in enumerate(todos))
    miss_rows = "\n".join(_miss_row(i, m) for i, m in enumerate(sample))
    empty7 = '<tr><td colspan="7">추출된 할 일이 없습니다.</td></tr>'
    empty5 = '<tr><td colspan="5">미추출 쪽지가 없습니다.</td></tr>'
    fingerprint = random.Random(
        repr([(m.message_key, t.due_phrase) for m, t in todos] + [m.message_key for m in sample])
    ).getrandbits(64)

    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="author" content="쪽집사"><meta name="keywords" content="기한 추출, 모의고사, 정밀도, 누락률">
<title>쪽집사 모의고사 리포트 {start} ~ {end}</title><style>{_CSS}</style></head>
<body><main class="ds-container" data-report="{start}-{end}-{fingerprint:x}" data-extracted="{len(pairs) - len(unextracted)}" data-unextracted="{len(unextracted)}">
<header class="page-header">
  <div class="header-main">
    <h1>쪽집사 30일 모의고사 리포트</h1>
    <p class="meta-line ds-tabular">기간 {start} ~ {end} · 쪽지 {len(pairs)}건 · 추출된 할 일 {len(todos)}건(쪽지 {len(pairs) - len(unextracted)}건) · 미추출 {len(unextracted)}건</p>
    <p class="notice-line">이 파일은 이 PC에서 생성되었으며 외부로 전송되지 않습니다. 업무 정보가 포함되어 있으므로 외부에 공유하지 마십시오.</p>
  </div>
  <div class="header-actions">
    <button id="reset" class="btn btn-danger" type="button">평가 초기화</button>
  </div>
</header>

<section id="score" class="kpi-bar" aria-label="평가 요약">
  <div class="kpi-grid">
    <div class="kpi-card">
      <span class="kpi-label">정밀도 (목표 90% 이상)</span>
      <b id="precision" class="kpi-value ds-tabular">-</b>
      <small id="precision-n" class="kpi-sub ds-tabular"></small>
    </div>
    <div class="kpi-card">
      <span class="kpi-label">표본 누락률 (목표 10% 이하)</span>
      <b id="missrate" class="kpi-value ds-tabular">-</b>
      <small id="missrate-n" class="kpi-sub ds-tabular"></small>
    </div>
    <div class="kpi-card">
      <span class="kpi-label">추정 재현율 (목표 80% 이상)</span>
      <b id="recall" class="kpi-value ds-tabular brand">-</b>
      <small class="kpi-sub">쪽지 단위 추정 · 표본 30건 기준</small>
    </div>
  </div>
  <div class="progress-wrap" aria-hidden="true"><div id="progress-fill" class="progress-fill"></div></div>
</section>

<section class="section-block">
  <div class="section-head">
    <h2>1. 추출된 할 일</h2>
    <div class="filter-bar" role="group" aria-label="행 필터">
      <button type="button" class="filter-btn active" data-filter="all">전체 보기</button>
      <button type="button" class="filter-btn" data-filter="unrated">미평가만</button>
      <button type="button" class="filter-btn" data-filter="bad">X(오탐·누락)만</button>
    </div>
  </div>
  <p class="section-desc">할 일과 마감이 모두 맞으면 O, 하나라도 틀리면 X를 선택합니다.</p>
  <div class="ds-table-scroll">
    <table>
      <thead><tr><th>수신일</th><th>부서</th><th>제목(가림)</th><th>마감</th><th class="num-col">유형 / 신뢰도</th><th>근거 문구(가림)</th><th>평가</th></tr></thead>
      <tbody>{todo_rows or empty7}</tbody>
    </table>
  </div>
</section>

<section class="section-block">
  <h2 class="newpage">2. 미추출 쪽지 무작위 표본 {len(sample)}건</h2>
  <p class="section-desc">쿨메신저에서 원문을 확인합니다. 기한 있는 할 일이 빠져 있으면 '누락'을 선택합니다.</p>
  <div class="ds-table-scroll">
    <table>
      <thead><tr><th>수신일</th><th>부서</th><th>제목(가림)</th><th>단서 문구(가림)</th><th>평가</th></tr></thead>
      <tbody>{miss_rows or empty5}</tbody>
    </table>
  </div>
</section>
<footer class="report-footer">
  <span>{escape(APP_DISPLAY_NAME)} v{escape(__version__)} · {escape(APP_COPYRIGHT)}</span>
  <span>{escape(APP_DISCLAIMER)}</span>
</footer>
</main><script>{_JS}</script></body></html>
"""


def _default_out(start: date, end: date) -> Path:
    root = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    return root / "Jjokjipsa" / "reports" / f"dry_run_{start}_{end}.html"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.dry_run", description="쪽집사 로컬 모의고사 리포트")
    parser.add_argument("--days", type=int, default=30, help="기간 일수 (기본 30)")
    parser.add_argument("--start", type=date.fromisoformat, help="시작일 YYYY-MM-DD")
    parser.add_argument("--end", type=date.fromisoformat, help="종료일 YYYY-MM-DD (포함)")
    parser.add_argument("--out", type=Path, help="HTML 저장 경로")
    parser.add_argument("--db", type=Path, help="쿨메신저 .udb 경로 (생략하면 자동 탐색)")
    parser.add_argument("--seed", type=int, default=0, help="미추출 표본 추첨 번호 (바꾸면 다른 30건)")
    args = parser.parse_args(argv)
    try:
        start, end = resolve_range(args.days, args.start, args.end)
    except ValueError as exc:
        parser.error(str(exc))

    db_path = args.db
    if db_path is None:
        info = find_best_db()
        if info is None or not info.compatible:
            print("사용할 수 있는 쿨메신저 DB를 찾지 못했습니다. --db로 경로를 지정하십시오.", file=sys.stderr)
            return 1
        db_path = info.path
    elif not db_path.is_file():
        print(f"DB 파일이 없습니다: {db_path}", file=sys.stderr)
        return 1

    messages = fetch_messages_by_date_range(db_path, start, end)
    out = args.out or _default_out(start, end)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_report(messages, start, end, seed=args.seed), encoding="utf-8")
    print(f"쪽지 {len(messages)}건 분석. 리포트: {out.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

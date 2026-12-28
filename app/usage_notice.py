"""설정 창에서 여는 로컬 이용 안내."""

from __future__ import annotations

from html import escape
from pathlib import Path

from app import APP_COPYRIGHT, APP_DISCLAIMER, APP_DISPLAY_NAME, GITHUB_REPO
from app.state import get_default_data_dir

_AUTHOR = "blueshadow62"
_REPO_URL = f"https://github.com/{GITHUB_REPO}"

_STYLE = """
@page { size: A4; margin: 16mm; }
* { box-sizing: border-box; }
body {
  margin: 0;
  background: #F5F7FA;
  color: #111827;
  font: 1rem/1.65 "Malgun Gothic", "Segoe UI", sans-serif;
  word-break: keep-all;
  overflow-wrap: break-word;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}
main { max-width: 44rem; margin: 2rem auto; padding: 0 1rem; }
header {
  padding: 1.5rem;
  border: 0.0625rem solid #BFDBFE;
  border-radius: 0.75rem;
  background: #EFF6FF;
}
section {
  margin-top: 1rem;
  padding: 1.25rem;
  border: 0.0625rem solid #E2E8F0;
  border-radius: 0.75rem;
  background: #FFFFFF;
}
header, section, footer { break-inside: avoid; }
h1, h2 { margin: 0; line-height: 1.3; }
h1 { font-size: 1.5rem; }
h2 { font-size: 1.25rem; break-after: avoid; }
p { margin: 0.5rem 0 0; }
ul { margin: 0.5rem 0 0; padding-inline-start: 1.25rem; }
li + li { margin-top: 0.25rem; }
a { color: #1D4ED8; }
a:hover, a:focus-visible { color: #1E40AF; }
footer { margin-top: 1.5rem; color: #4B5563; font-size: 0.875rem; }
@media print {
  body { background: #FFFFFF; }
  main { max-width: none; margin: 0; padding: 0; }
}
"""


def render_usage_notice() -> str:
    app_name = escape(APP_DISPLAY_NAME)
    author = escape(_AUTHOR)
    repo_url = escape(_REPO_URL)
    return f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
  <title>{app_name} 이용 안내 · {author}</title>
  <style>{_STYLE}</style>
</head>
<body>
<main>
  <header>
    <h1>{app_name} 이용 안내</h1>
    <p>교육 나눔형 · {author}</p>
  </header>
  <section>
    <h2>이용 범위</h2>
    <ul>
      <li>{app_name}를 그대로 사용하고 소개할 수 있습니다.</li>
      <li>수정·2차 가공 또는 재배포는 먼저 허락을 받아 주세요.</li>
      <li>상업적 이용은 허용하지 않습니다.</li>
    </ul>
  </section>
  <section>
    <h2>허락 문의</h2>
    <p>허락 문의는 <a href="{repo_url}/issues" rel="noreferrer">{app_name} GitHub Issues</a>에 남겨 주세요.
    문의에 쪽지 원문이나 개인정보를 올리지 말아 주세요.</p>
  </section>
  <section>
    <h2>권장 출처 표시</h2>
    <p>소개할 때 <a href="{repo_url}" rel="noreferrer">{app_name} · {author}</a>와 저장소 링크를 붙여 주세요.</p>
  </section>
  <footer>
    <p><a href="privacy.html">개인정보처리방침</a></p>
    <p>{escape(APP_COPYRIGHT)}</p>
    <p>{escape(APP_DISCLAIMER)}</p>
  </footer>
</main>
</body>
</html>
"""


def write_usage_notice() -> Path:
    # PyInstaller도 소스와 같은 상대 경로에 방침 파일을 담는다.
    privacy_source = Path(__file__).resolve().parents[1] / "help" / "privacy.html"
    privacy_html = privacy_source.read_bytes()
    path = (get_default_data_dir() / "help" / "usage.html").resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.with_name("privacy.html").write_bytes(privacy_html)
    path.write_text(render_usage_notice(), encoding="utf-8")
    return path

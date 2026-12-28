from __future__ import annotations

import re
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path
from unittest import mock

from app import usage_notice

_ROOT = Path(__file__).resolve().parents[1]
_POLICY_HTML = _ROOT / "help" / "privacy.html"


class PolicyHTMLParser(HTMLParser):
    """Compare visible text blocks and link destinations with the Markdown policy."""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: list[str] = []
        self.headings: list[str] = []
        self.links: list[str] = []
        self._text: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"h1", "h2", "p"}:
            self._text = []
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"h1", "h2", "p"} and self._text is not None:
            block = " ".join("".join(self._text).split())
            self.blocks.append(block)
            if tag == "h2":
                self.headings.append(block)
            self._text = None

    def handle_data(self, data: str) -> None:
        if self._text is not None:
            self._text.append(data)


class PrivacyNoticeTests(unittest.TestCase):
    def test_html_and_markdown_share_nine_sections_and_identical_text(self) -> None:
        markdown = (_ROOT / "PRIVACY.md").read_text(encoding="utf-8")
        expected_headings = [
            "1. 수집 항목",
            "2. 이용 목적",
            "3. 보유 기간 및 파기 방법",
            "4. 안전성 확보 조치",
            "5. 정보주체 권리 및 행사 방법",
            "6. 만 14세 미만",
            "7. 개인정보 보호책임자 및 연락처",
            "8. 제3자 제공 및 국외 이전",
            "9. 처리 위탁",
        ]
        self.assertEqual(re.findall(r"^## (.+)$", markdown, re.MULTILINE), expected_headings)

        parser = PolicyHTMLParser()
        parser.feed(_POLICY_HTML.read_text(encoding="utf-8"))
        parser.close()
        self.assertEqual(parser.headings, expected_headings)

        links = re.findall(r"\[([^\]\n]+)\]\(([^)]+)\)", markdown)
        plain = re.sub(r"^#{1,2} ", "", markdown, flags=re.MULTILINE)
        plain = re.sub(r"\[([^\]\n]+)\]\([^)]+\)", r"\1", plain).replace("`", "")
        markdown_blocks = [" ".join(block.split()) for block in plain.strip().split("\n\n")]
        self.assertEqual(parser.blocks, markdown_blocks)
        self.assertEqual(parser.links, [url for _, url in links])

    def test_usage_notice_updates_a_local_copy_of_the_packaged_policy(self) -> None:
        with tempfile.TemporaryDirectory(prefix="쪽집사 방침 ") as directory:
            root = Path(directory)
            packaged_dir = root / "bundle" / "help"
            packaged_dir.mkdir(parents=True)
            (packaged_dir / "privacy.html").write_bytes(_POLICY_HTML.read_bytes())
            module_path = root / "bundle" / "app" / "usage_notice.py"

            data_dir = root / "data"
            local_policy = data_dir / "help" / "privacy.html"
            local_policy.parent.mkdir(parents=True)
            local_policy.write_text("오래된 방침", encoding="utf-8")

            with (
                mock.patch.object(usage_notice, "__file__", str(module_path)),
                mock.patch.object(usage_notice, "get_default_data_dir", return_value=data_dir),
            ):
                usage_page = usage_notice.write_usage_notice()

            self.assertEqual(usage_page, local_policy.with_name("usage.html"))
            self.assertIn('href="privacy.html">개인정보처리방침</a>', usage_page.read_text(encoding="utf-8"))
            self.assertEqual(local_policy.read_bytes(), _POLICY_HTML.read_bytes())

    def test_readme_links_to_the_policy(self) -> None:
        readme = (_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("[개인정보처리방침](PRIVACY.md)", readme)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import tempfile
import unittest
import webbrowser
from pathlib import Path
from unittest import mock

from app import ui, usage_notice


class UsageNoticeTests(unittest.TestCase):
    def test_settings_link_keeps_mouse_and_keyboard_activation(self) -> None:
        action = mock.Mock()
        with (
            mock.patch.object(ui.tkfont, "nametofont"),
            mock.patch.object(ui.tkfont, "Font"),
            mock.patch.object(ui.tk, "Label") as make_label,
            mock.patch.object(ui, "_open_url") as open_url,
        ):
            label = ui._link(mock.Mock(), "이용 안내", action)
            bindings = dict(call.args for call in label.bind.call_args_list)
            for event in ("<Button-1>", "<Return>", "<space>"):
                bindings[event](None)
            self.assertEqual(action.call_count, 3)

            make_label.return_value.reset_mock()
            url = "https://example.com/"
            label = ui._link(mock.Mock(), "기존 링크", url)
            bindings = dict(call.args for call in label.bind.call_args_list)
            bindings["<Return>"](None)
            open_url.assert_called_once_with(url)

    def test_page_escapes_text_and_links_to_the_approved_repository(self) -> None:
        with mock.patch.object(usage_notice, "APP_COPYRIGHT", "A & <B>"):
            page = usage_notice.render_usage_notice()

        self.assertIn("A &amp; &lt;B&gt;", page)
        self.assertNotIn("A & <B>", page)
        self.assertIn('href="https://github.com/blueshadow62/jjokjipsa/issues"', page)
        self.assertIn('href="https://github.com/blueshadow62/jjokjipsa"', page)
        self.assertIn("권장 출처 표시", page)
        self.assertIn("상업적 이용은 허용하지 않습니다.", page)
        self.assertIn("default-src 'none'", page)

    def test_settings_opens_utf8_page_in_the_local_data_folder(self) -> None:
        with tempfile.TemporaryDirectory(prefix="쪽집사 안내 ") as directory:
            root = Path(directory)
            with (
                mock.patch.object(usage_notice, "get_default_data_dir", return_value=root),
                mock.patch.object(ui.webbrowser, "open", return_value=True) as browser,
                mock.patch.object(ui.messagebox, "showwarning") as warning,
            ):
                ui.SettingsDialog._open_usage_notice(mock.Mock())

            path = (root / "help" / "usage.html").resolve()
            self.assertIn("쪽집사 이용 안내", path.read_text(encoding="utf-8"))
            browser.assert_called_once_with(path.as_uri())
            warning.assert_not_called()

    def test_settings_shows_the_file_path_when_the_browser_cannot_open(self) -> None:
        path = Path.cwd() / "usage.html"
        for browser_result in (False, webbrowser.Error("browser unavailable")):
            with (
                self.subTest(browser_result=browser_result),
                mock.patch.object(ui, "write_usage_notice", return_value=path),
                mock.patch.object(ui.webbrowser, "open") as browser,
                mock.patch.object(ui.messagebox, "showwarning") as warning,
            ):
                if isinstance(browser_result, Exception):
                    browser.side_effect = browser_result
                else:
                    browser.return_value = browser_result
                ui.SettingsDialog._open_usage_notice(mock.Mock())
                self.assertIn(str(path), warning.call_args.args[1])

    def test_settings_reports_a_write_failure_without_opening_the_browser(self) -> None:
        with (
            mock.patch.object(ui, "write_usage_notice", side_effect=PermissionError),
            mock.patch.object(ui.webbrowser, "open") as browser,
            mock.patch.object(ui.messagebox, "showwarning") as warning,
        ):
            ui.SettingsDialog._open_usage_notice(mock.Mock())

        browser.assert_not_called()
        warning.assert_called_once()


if __name__ == "__main__":
    unittest.main()

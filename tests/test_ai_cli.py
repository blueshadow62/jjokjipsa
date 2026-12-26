"""로컬 AI CLI(Claude Code · Codex · Antigravity) 연동 단위 테스트. 실제 CLI와 네트워크는 부르지 않는다."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

from app import ai_adapter, ui
from app.ai_adapter import (
    AIAdapterError,
    CloudAIAdapter,
    LocalCLIAdapter,
    create_ai_adapter,
    detect_cli_executable,
)
from app.config import AppConfig, load_config, save_config
from app.models import ExtractedTodo, PrivacyConfig, RawMessage
from app.service import JjokjipsaService

ITEMS = [{"due_date": "2026-12-26", "due_time": "15:00", "task_type": "제출", "summary": "계획 제출", "needs_check": False}]
ANSWER = json.dumps(ITEMS, ensure_ascii=False)


def _msg(title: str = "방학계획", text: str = "조속히 제출") -> RawMessage:
    return RawMessage(1, "", datetime(2026, 12, 21, 9, 0), "김(연구부)", "연구부", title, text, 5)


def _todo(**kw) -> ExtractedTodo:
    return ExtractedTodo(1, None, None, "기한미상 제출", "제출", "제출", "방학계획", 0.45, needs_check=True, **kw)


def _agy_output(response: str, status: str = "SUCCESS") -> str:
    events = [{"event": "init"}, {"event": "result", "result": {"status": status, "response": response}}]
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in events)


class _FakePopen:
    """subprocess.Popen 대역. 받은 명령과 stdin을 기록한다."""

    def __init__(self, stdout: str = ANSWER, returncode: int = 0, error: BaseException | None = None) -> None:
        self.stdout, self.returncode, self.error, self.pid = stdout, returncode, error, 4242
        self.command = self.kwargs = self.sent = None
        self.files: dict[str, str] = {}
        self.killed = False

    def __call__(self, command, **kwargs):
        self.command, self.kwargs = command, kwargs
        self.files = {p.name: p.read_text(encoding="utf-8") for p in Path(kwargs["cwd"]).iterdir()}
        return self

    def communicate(self, data=None, timeout=None):
        if data is not None:
            self.sent = data.decode("utf-8")
            if self.error:
                raise self.error
        return self.stdout.encode("utf-8"), None

    def kill(self) -> None:
        self.killed = True


class TestLocalCLIAdapter(unittest.TestCase):
    def _run(self, provider: str, fake: _FakePopen, *, exe: str = r"C:\bin\tool.exe", msg=None, **kw):
        adapter = LocalCLIAdapter(provider, **kw)
        with mock.patch.object(ai_adapter, "detect_cli_executable", return_value=exe), mock.patch.object(
            ai_adapter.subprocess, "Popen", fake
        ), mock.patch.object(ai_adapter.subprocess, "run"):
            return adapter.refine(msg or _msg(), [_todo()])

    def test_commands_are_headless_without_tools_and_prompt_goes_to_stdin(self) -> None:
        expected = {
            "claude_code": ("-p", "--tools", "--safe-mode", "--strict-mcp-config", "--no-session-persistence"),
            "codex": ("exec", "read-only", "--ephemeral", "--ignore-user-config", "shell_tool", "apps", "-"),
            "antigravity": ("--input-format", "stream-json", "--sandbox", "--settings", "--no-server"),
        }
        for provider, flags in expected.items():
            with self.subTest(provider):
                fake = _FakePopen(_agy_output(ANSWER) if provider == "antigravity" else ANSWER)
                out = self._run(provider, fake, model="my-model")
                self.assertEqual((out[0].due_date, out[0].due_time), (date(2026, 12, 26), "15:00"))
                for flag in flags:
                    self.assertIn(flag, fake.command)
                self.assertEqual(fake.command[fake.command.index("--model") + 1], "my-model")
                self.assertNotIn("조속히", " ".join(fake.command))
                self.assertIn("조속히 제출", fake.sent)
                self.assertEqual(fake.kwargs["creationflags"], subprocess.CREATE_NO_WINDOW)

    def test_blank_model_omits_flag_and_unsafe_model_is_rejected(self) -> None:
        fake = _FakePopen()
        self._run("claude_code", fake)
        self.assertNotIn("--model", fake.command)
        for bad in ("a & calc", "--help", "x%PATH%", 'a"b'):
            with self.subTest(bad), self.assertRaisesRegex(AIAdapterError, "모델"):
                self._run("codex", _FakePopen(), model=bad)

    def test_antigravity_denies_tools_and_reports_error_status(self) -> None:
        fake = _FakePopen(_agy_output(ANSWER))
        self._run("antigravity", fake)
        self.assertEqual(json.loads(fake.sent)["event"], "user")
        self.assertIn("read_file(*)", json.loads(fake.files["settings.json"])["permissions"]["deny"])
        for bad in (_agy_output("", "ERROR"), "알 수 없는 출력"):
            with self.subTest(bad), self.assertRaises(AIAdapterError):
                self._run("antigravity", _FakePopen(bad))

    def test_parses_codeblock_and_surrounding_text(self) -> None:
        for raw in (f"```json\n{ANSWER}\n```", f"[안내] 결과입니다.\n{ANSWER}\n[끝]"):
            with self.subTest(raw):
                self.assertEqual(self._run("claude_code", _FakePopen(raw))[0].due_time, "15:00")
        self.assertEqual(self._run("claude_code", _FakePopen("```json\n[]\n```")), [])

    def test_bad_json_error_does_not_expose_response(self) -> None:
        for raw in ("비밀내용입니다", '[{"summary": "비밀내용'):
            with self.subTest(raw), self.assertRaises(AIAdapterError) as ctx:
                self._run("claude_code", _FakePopen(raw))
            self.assertNotIn("비밀내용", str(ctx.exception))

    def test_missing_timeout_exit_code_and_launch_errors(self) -> None:
        with self.assertRaisesRegex(AIAdapterError, "찾지 못했습니다"):
            self._run("codex", _FakePopen(), exe=None)
        fake = _FakePopen(error=subprocess.TimeoutExpired("x", 1))
        with self.assertRaisesRegex(AIAdapterError, "응답하지 않아"):
            self._run("codex", fake)
        self.assertTrue(fake.killed)
        with self.assertRaisesRegex(AIAdapterError, "종료 코드 1") as ctx:
            self._run("codex", _FakePopen("비밀내용", returncode=1))
        self.assertNotIn("비밀내용", str(ctx.exception))
        with mock.patch.object(ai_adapter, "detect_cli_executable", return_value="x.exe"), mock.patch.object(
            ai_adapter.subprocess, "Popen", side_effect=PermissionError
        ), self.assertRaisesRegex(AIAdapterError, "실행하지 못했습니다"):
            LocalCLIAdapter("codex").test_connection()

    def test_personal_info_is_masked_but_title_key_is_kept(self) -> None:
        fake = _FakePopen()
        # 1500자 경계에 걸친 전화번호도 잘리기 전에 가려야 한다.
        text = "3-2 홍길동 010-1234-5678 a@b.kr 990101-1234567 " + "가" * 1445 + " 010-9876-5432"
        out = self._run("claude_code", fake, msg=_msg("홍길동 학생 서류", text))
        for secret in ("홍길동", "010-1234", "a@b.kr", "990101", "010-98"):
            self.assertNotIn(secret, fake.sent)
        self.assertEqual(out[0].normalized_title, "홍길동 학생 서류")

    def test_sensitive_message_never_reaches_cli(self) -> None:
        fake = _FakePopen()
        out = self._run("codex", fake, msg=_msg("학교폭력 사안 보고"), mode="all", privacy_config=PrivacyConfig())
        self.assertIsNone(fake.command)
        self.assertEqual(out, [_todo()])


class TestRealProcess(unittest.TestCase):
    """Windows 배치 파일의 따옴표·stdin·시간 제한은 대역으로 확인할 수 없어 가짜 배치 파일을 실행한다."""

    def _adapter(self, tmp: str, code: str, **kw) -> LocalCLIAdapter:
        folder = Path(tmp) / "A&B 도구"
        folder.mkdir()
        (folder / "fake.py").write_text(code, encoding="utf-8")
        cmd = folder / "codex.cmd"
        cmd.write_text(f'@"{sys.executable}" "%~dp0fake.py" %*\n', encoding="mbcs")
        return LocalCLIAdapter("codex", str(cmd), **kw)

    def test_cmd_shim_receives_args_and_utf8_stdin(self) -> None:
        code = (
            "import sys, json\n"
            "text = sys.stdin.buffer.read().decode('utf-8')\n"
            "ok = '한글 & %PATH%' in text and sys.argv[-1] == '-' and 'My Model (High)' in sys.argv\n"
            "sys.stdout.buffer.write(json.dumps([{'summary': '정상' if ok else '이상'}]).encode())\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            adapter = self._adapter(tmp, code, model="My Model (High)")
            self.assertEqual(adapter.refine(_msg(text="한글 & %PATH%"), [_todo()])[0].summary_line, "정상")

    def test_timeout_kills_child_of_cmd_shim(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            adapter = self._adapter(tmp, "import time; time.sleep(30)", timeout=1.0)
            start = time.monotonic()
            with self.assertRaisesRegex(AIAdapterError, "응답하지 않아"):
                adapter.test_connection()
            self.assertLess(time.monotonic() - start, 15)


class TestDetect(unittest.TestCase):
    def test_path_then_standard_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = {"USERPROFILE": tmp, "APPDATA": str(root / "roaming"), "LOCALAPPDATA": str(root / "local"), "PATH": ""}
            files = {
                "claude_code": root / ".local/bin/claude.exe",
                "codex": root / "roaming/npm/codex.cmd",
                "antigravity": root / "local/Microsoft/WinGet/Packages/Google.AntigravityCLI_x/agy.exe",
            }
            with mock.patch.dict(os.environ, env), mock.patch.object(ai_adapter.shutil, "which", return_value=None):
                for provider, path in files.items():
                    with self.subTest(provider):
                        self.assertIsNone(detect_cli_executable(provider))
                        path.parent.mkdir(parents=True)
                        path.touch()
                        self.assertEqual(Path(detect_cli_executable(provider)), path)
            with mock.patch.object(ai_adapter.shutil, "which", return_value=str(files["codex"])):
                self.assertEqual(Path(detect_cli_executable("codex")), files["codex"])

    def test_custom_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cmd, ps1, only = (Path(tmp) / n for n in ("codex.cmd", "codex.ps1", "only.ps1"))
            for p in (cmd, ps1, only, cmd.with_suffix("")):
                p.touch()
            self.assertEqual(detect_cli_executable("codex", f'"{cmd}"'), str(cmd))
            # npm의 .ps1과 확장자 없는 셸 스크립트는 같은 폴더의 .cmd로 바꾼다.
            self.assertEqual(detect_cli_executable("codex", str(ps1)), str(cmd))
            self.assertEqual(detect_cli_executable("codex", str(cmd.with_suffix(""))).lower(), str(cmd).lower())
            self.assertEqual(detect_cli_executable("codex", str(only)), str(only))
            self.assertIsNone(detect_cli_executable("codex", str(Path(tmp) / "none.exe")))
        self.assertIsNone(detect_cli_executable("unknown"))


class TestConfigAndFactory(unittest.TestCase):
    def test_legacy_ai_mode_moves_to_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            for old in ("all", "ambiguous_only"):
                path.write_text(json.dumps({"enable_ai": True, "ai_api_key": "k", "ai_mode": old}), encoding="utf-8")
                cfg = load_config(path)
                self.assertEqual((cfg.ai_mode, cfg.ai_scope, cfg.ai_api_key), ("api", old, "k"))
            cfg = AppConfig(ai_mode="cli", ai_scope="all", ai_cli_provider="codex", ai_cli_path="p", ai_cli_model="m")
            save_config(cfg, path)
            self.assertEqual(load_config(path), cfg)

    def test_factory_and_service(self) -> None:
        cli = create_ai_adapter(AppConfig(ai_mode="cli", ai_scope="all", ai_cli_provider="antigravity"))
        self.assertIsInstance(cli, LocalCLIAdapter)
        self.assertEqual((cli.provider, cli.mode), ("antigravity", "all"))
        self.assertIsInstance(create_ai_adapter(AppConfig(ai_api_key="k")), CloudAIAdapter)

        default = JjokjipsaService._default_ai
        self.assertIsNone(default(AppConfig(ai_mode="cli")))
        self.assertIsInstance(default(AppConfig(enable_ai=True, ai_mode="cli")), LocalCLIAdapter)
        self.assertIsNone(default(AppConfig(enable_ai=True)))
        self.assertIsInstance(default(AppConfig(enable_ai=True, ai_api_key="k")), CloudAIAdapter)


def _run_now(_widget, work, on_done) -> None:
    try:
        value, error = work(), None
    except Exception as exc:
        value, error = None, exc
    on_done(value, error)


class TestAiPanel(unittest.TestCase):
    def setUp(self) -> None:
        self.found: str | None = r"C:\bin\claude.exe"
        for target, name, value in (
            (ui, "run_in_background", _run_now),
            (ui, "detect_cli_executable", lambda _provider, _path="": self.found),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.root = ui.create_root()
        self.addCleanup(self.root.destroy)

    def _panel(self, **kw) -> ui.AiPanel:
        return ui.AiPanel(self.root, AppConfig(enable_ai=True, **kw))

    def test_switching_shows_one_form(self) -> None:
        panel = self._panel()
        self.assertEqual((panel._api_form.winfo_manager(), panel._cli_form.winfo_manager()), ("grid", ""))
        panel._cli_radio.invoke()
        self.assertEqual((panel._api_form.winfo_manager(), panel._cli_form.winfo_manager()), ("", "grid"))
        self.assertIn(self.found, panel.cli_status.cget("text"))

    def test_validate_each_mode(self) -> None:
        self.assertIn("API 키", self._panel().validate())
        self.assertIsNone(self._panel(ai_api_key="key").validate())
        self.assertIsNone(self._panel(ai_mode="cli").validate())
        self.assertIn("모델", self._panel(ai_mode="cli", ai_cli_model="a&b").validate())
        self.found = None
        self.assertIn("찾지 못했습니다", self._panel(ai_mode="cli").validate())
        self.assertIsNone(ui.AiPanel(self.root, AppConfig(ai_mode="cli")).validate())

    def test_apply_saves_cli_and_keeps_api_values(self) -> None:
        panel = self._panel(ai_api_key="key", ai_provider="gemini", ai_scope="all")
        panel._cli_radio.invoke()
        panel.cli_provider.set("Codex CLI (codex)")
        panel.cli_path.set(r' "C:\bin\codex.cmd" ')
        panel.cli_model.set(" m1 ")
        cfg = AppConfig()
        panel.apply(cfg)
        self.assertEqual(
            (cfg.ai_mode, cfg.ai_cli_provider, cfg.ai_cli_path, cfg.ai_cli_model),
            ("cli", "codex", r"C:\bin\codex.cmd", "m1"),
        )
        self.assertEqual((cfg.ai_provider, cfg.ai_api_key, cfg.ai_scope), ("gemini", "key", "all"))

    def test_auto_find_and_connection_test(self) -> None:
        panel = self._panel(ai_mode="cli")
        panel.find_cli()
        self.assertEqual(panel.cli_path.get(), self.found)
        with mock.patch.object(LocalCLIAdapter, "test_connection", return_value="ok"):
            panel._cli_test_btn.invoke()
        self.assertIn("정상", panel.status.cget("text"))
        with mock.patch.object(LocalCLIAdapter, "test_connection", side_effect=AIAdapterError("CLI가 멈췄습니다.")):
            panel._cli_test_btn.invoke()
        self.assertIn("CLI가 멈췄습니다.", panel.status.cget("text"))
        self.assertEqual(str(panel._cli_test_btn.cget("state")), "normal")


if __name__ == "__main__":
    unittest.main()

"""GitHub Releases 자동 업데이트(app.updater) 단위 테스트."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import updater


class _FakeResponse:
    def __init__(self, data: bytes, url: str) -> None:
        self._bio = io.BytesIO(data)
        self._url = url
        self.headers = {"Content-Length": str(len(data))}

    def read(self, n: int = -1) -> bytes:
        return self._bio.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None


class UpdaterTests(unittest.TestCase):
    def test_version_comparison(self) -> None:
        self.assertTrue(updater.is_newer_version("v1.0.1", "1.0.0"))
        self.assertTrue(updater.is_newer_version("1.1.0", "1.0.9"))
        self.assertTrue(updater.is_newer_version("v2.0", "1.9.9"))
        self.assertFalse(updater.is_newer_version("v1.0.0", "1.0.0"))
        self.assertFalse(updater.is_newer_version("v0.9.9", "1.0.0"))

    def test_parse_sha256sums(self) -> None:
        digest = "a" * 64
        text = f"{digest}  Jjokjipsa.exe\n" + ("b" * 64) + " *other.zip\n"
        self.assertEqual(updater.parse_sha256sums(text, "Jjokjipsa.exe"), digest)
        self.assertIsNone(updater.parse_sha256sums(text, "missing.exe"))

    def test_check_for_update_parses_latest_release(self) -> None:
        payload = {
            "tag_name": "v1.1.0",
            "html_url": "https://github.com/blueshadow62/jjokjipsa/releases/tag/v1.1.0",
            "body": "드래그앤드랍 및 자동 업데이트 추가",
            "draft": False,
            "prerelease": False,
            "assets": [
                {
                    "name": "Jjokjipsa.exe",
                    "browser_download_url": "https://github.com/blueshadow62/jjokjipsa/releases/download/v1.1.0/Jjokjipsa.exe",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/blueshadow62/jjokjipsa/releases/download/v1.1.0/SHA256SUMS.txt",
                },
            ],
        }
        raw = json.dumps(payload).encode("utf-8")
        api_url = "https://api.github.com/repos/blueshadow62/jjokjipsa/releases/latest"
        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(raw, api_url)):
            info = updater.check_for_update(current_version="1.0.0", repo="blueshadow62/jjokjipsa")
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.version, "1.1.0")
        self.assertTrue(info.checksum_url.endswith("SHA256SUMS.txt"))

        with mock.patch("urllib.request.urlopen", return_value=_FakeResponse(raw, api_url)):
            none_info = updater.check_for_update(current_version="1.1.0", repo="blueshadow62/jjokjipsa")
        self.assertIsNone(none_info)

    def test_download_and_verify_success_and_mismatch(self) -> None:
        exe_bytes = b"MZ_FAKE_JJOKJIPSA_BINARY_12345"
        good_hash = hashlib.sha256(exe_bytes).hexdigest()
        sums_bytes = f"{good_hash}  Jjokjipsa.exe\n".encode("utf-8")

        rel = updater.ReleaseInfo(
            version="1.1.0",
            tag_name="v1.1.0",
            html_url="https://github.com/blueshadow62/jjokjipsa/releases/tag/v1.1.0",
            body="",
            asset_url="https://github.com/blueshadow62/jjokjipsa/releases/download/v1.1.0/Jjokjipsa.exe",
            checksum_url="https://github.com/blueshadow62/jjokjipsa/releases/download/v1.1.0/SHA256SUMS.txt",
        )

        def fake_open(req: object, timeout: float = 15.0) -> _FakeResponse:
            url = req.full_url  # type: ignore[attr-defined]
            if url.endswith("SHA256SUMS.txt"):
                return _FakeResponse(sums_bytes, url)
            return _FakeResponse(exe_bytes, url)

        with tempfile.TemporaryDirectory() as td:
            dest = Path(td)
            with mock.patch("urllib.request.urlopen", side_effect=fake_open):
                out = updater.download_and_verify(rel, dest_dir=dest)
            self.assertEqual(out.read_bytes(), exe_bytes)

            # Corrupt checksum -> must reject and remove .part file
            bad_sums = (("0" * 64) + "  Jjokjipsa.exe\n").encode("utf-8")

            def fake_open_bad(req: object, timeout: float = 15.0) -> _FakeResponse:
                url = req.full_url  # type: ignore[attr-defined]
                if url.endswith("SHA256SUMS.txt"):
                    return _FakeResponse(bad_sums, url)
                return _FakeResponse(exe_bytes, url)

            with mock.patch("urllib.request.urlopen", side_effect=fake_open_bad):
                with self.assertRaises(updater.UpdateError):
                    updater.download_and_verify(rel, dest_dir=dest)
            self.assertFalse((dest / "Jjokjipsa_1.1.0.exe.part").exists())

    def test_rejects_untrusted_host(self) -> None:
        rel = updater.ReleaseInfo(
            version="1.1.0",
            tag_name="v1.1.0",
            html_url="https://evil.example/rel",
            body="",
            asset_url="https://evil.example/Jjokjipsa.exe",
            checksum_url="https://evil.example/SHA256SUMS.txt",
        )
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(updater.UpdateError):
                updater.download_and_verify(rel, dest_dir=Path(td))

    def test_build_replace_script_contains_pid_and_paths(self) -> None:
        script = updater.build_replace_script(Path(r"C:\Temp\new.exe"), Path(r"C:\Apps\Jjokjipsa.exe"), 4321)
        self.assertIn("set PID=4321", script)
        self.assertIn("copy /Y", script)
        self.assertIn("Jjokjipsa.exe", script)


if __name__ == "__main__":
    unittest.main()

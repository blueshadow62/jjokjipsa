"""GitHub Releases 기반 1클릭 자동 업데이트 (SHA-256 무결성 검증 포함, 표준 라이브러리만 사용)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urlparse

from app import GITHUB_REPO, __version__

logger = logging.getLogger(__name__)

ASSET_NAME = "Jjokjipsa.exe"
CHECKSUM_ASSET_NAME = "SHA256SUMS.txt"

_ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_VERSION_PART_RE = re.compile(r"\d+")


class UpdateError(RuntimeError):
    """업데이트 확인·다운로드·검증 실패."""


@dataclass(frozen=True)
class ReleaseInfo:
    version: str
    tag_name: str
    html_url: str
    body: str
    asset_url: str
    checksum_url: str = ""


def parse_version(version_str: str) -> tuple[int, ...]:
    """'v1.2.3' 또는 '1.2.3' 문자열을 비교 가능한 숫자 튜플로 바꾼다."""
    cleaned = version_str.strip().lstrip("vV")
    parts = [int(m) for m in _VERSION_PART_RE.findall(cleaned)]
    return tuple(parts) if parts else (0,)


def is_newer_version(latest: str, current: str) -> bool:
    """latest가 current보다 높은 버전이면 True."""
    a = parse_version(latest)
    b = parse_version(current)
    width = max(len(a), len(b))
    a_pad = a + (0,) * (width - len(a))
    b_pad = b + (0,) * (width - len(b))
    return a_pad > b_pad


def _validate_https_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _ALLOWED_DOWNLOAD_HOSTS:
        raise UpdateError(f"허용되지 않은 다운로드 주소입니다: {host or '(없음)'}")
    return url


def _http_get_bytes(url: str, *, accept: str = "*/*", timeout: float = 15.0) -> bytes:
    _validate_https_url(url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"Jjokjipsa/{__version__}",
            "Accept": accept,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url:
                _validate_https_url(final_url)
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise UpdateError("게시된 릴리스가 아직 없습니다.") from None
        raise UpdateError(f"GitHub 서버 응답 오류 (HTTP {exc.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise UpdateError("업데이트 서버에 연결할 수 없습니다. 인터넷 연결이나 학교 방화벽을 확인하십시오.") from None


def check_for_update(
    *,
    current_version: str = __version__,
    repo: str = GITHUB_REPO,
    timeout: float = 8.0,
) -> Optional[ReleaseInfo]:
    """GitHub 최신 릴리스를 조회해 새 버전이 있으면 ReleaseInfo를 반환한다."""
    api_url = f"https://api.github.com/repos/{repo}/releases/latest"
    raw = _http_get_bytes(api_url, accept="application/vnd.github+json", timeout=timeout)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UpdateError("GitHub 릴리스 응답 형식이 올바르지 않습니다.") from None

    if not isinstance(data, dict) or data.get("draft") or data.get("prerelease"):
        return None

    tag_name = str(data.get("tag_name") or "").strip()
    if not tag_name or not is_newer_version(tag_name, current_version):
        return None

    assets = data.get("assets") or []
    asset_url = ""
    checksum_url = ""
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl = str(asset.get("browser_download_url") or "").strip()
        if not dl:
            continue
        if name.lower() == ASSET_NAME.lower():
            asset_url = _validate_https_url(dl)
        elif name.lower() == CHECKSUM_ASSET_NAME.lower():
            checksum_url = _validate_https_url(dl)

    if not asset_url:
        return None

    html_url = str(data.get("html_url") or f"https://github.com/{repo}/releases/latest").strip()
    body = str(data.get("body") or "").strip()
    return ReleaseInfo(
        version=tag_name.lstrip("vV"),
        tag_name=tag_name,
        html_url=html_url,
        body=body,
        asset_url=asset_url,
        checksum_url=checksum_url,
    )


def parse_sha256sums(text: str, filename: str = ASSET_NAME) -> Optional[str]:
    """SHA256SUMS.txt 내용에서 대상 파일명의 64자리 SHA-256 해시를 찾는다."""
    target = filename.lower()
    for line in text.splitlines():
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest, name = match.group(1).lower(), Path(match.group(2).strip()).name.lower()
        if name == target:
            return digest
    return None


def download_and_verify(
    release: ReleaseInfo,
    dest_dir: Optional[Path] = None,
    *,
    timeout: float = 60.0,
    progress_cb: Optional[Callable[[int, int], None]] = None,
) -> Path:
    """새 실행 파일을 내려받고 SHA256SUMS.txt로 무결성을 검증한 뒤 경로를 반환한다."""
    if not release.checksum_url:
        raise UpdateError(
            "릴리스에 SHA256SUMS.txt 검증 파일이 없어 자동 교체를 중단했습니다. 브라우저에서 직접 내려받으십시오."
        )

    checksum_text = _http_get_bytes(release.checksum_url, timeout=15.0).decode("utf-8", errors="replace")
    expected_hash = parse_sha256sums(checksum_text, ASSET_NAME)
    if not expected_hash:
        raise UpdateError("SHA256SUMS.txt에서 Jjokjipsa.exe 해시를 찾지 못했습니다.")

    work_dir = dest_dir or (Path(tempfile.gettempdir()) / "jjokjipsa_update")
    work_dir.mkdir(parents=True, exist_ok=True)
    part_path = work_dir / f"Jjokjipsa_{release.version}.exe.part"
    final_path = work_dir / f"Jjokjipsa_{release.version}.exe"

    _validate_https_url(release.asset_url)
    req = urllib.request.Request(
        release.asset_url,
        headers={"User-Agent": f"Jjokjipsa/{__version__}"},
    )
    hasher = hashlib.sha256()
    downloaded = 0
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if final_url:
                _validate_https_url(final_url)
            total = int(resp.headers.get("Content-Length") or 0)
            with open(part_path, "wb") as out:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress_cb:
                        progress_cb(downloaded, total)
    except (urllib.error.URLError, TimeoutError, OSError):
        part_path.unlink(missing_ok=True)
        raise UpdateError("업데이트 파일 다운로드에 실패했습니다.") from None

    actual_hash = hasher.hexdigest().lower()
    if actual_hash != expected_hash:
        part_path.unlink(missing_ok=True)
        raise UpdateError("다운로드한 파일의 SHA-256 무결성 검증에 실패했습니다.")

    part_path.replace(final_path)
    return final_path


def build_replace_script(new_exe: Path, current_exe: Path, pid: int) -> str:
    """현재 프로세스 종료를 기다린 뒤 exe를 교체하고 재실행하는 Windows 배치 스크립트."""
    src = str(new_exe.resolve())
    dst = str(current_exe.resolve())
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        f"set PID={int(pid)}\r\n"
        f'set "SRC={src}"\r\n'
        f'set "DST={dst}"\r\n'
        "for /L %%i in (1,1,20) do (\r\n"
        '  tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul\r\n'
        "  if errorlevel 1 goto copy_exe\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        ")\r\n"
        ":copy_exe\r\n"
        "for /L %%i in (1,1,10) do (\r\n"
        '  copy /Y "%SRC%" "%DST%" >nul 2>&1\r\n'
        "  if not errorlevel 1 goto launch\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        ")\r\n"
        "exit /b 1\r\n"
        ":launch\r\n"
        'del /F /Q "%SRC%" >nul 2>&1\r\n'
        'start "" "%DST%"\r\n'
        'del /F /Q "%~f0" >nul 2>&1\r\n'
    )


def launch_self_replace(
    new_exe: Path,
    *,
    current_exe: Optional[Path] = None,
    pid: Optional[int] = None,
) -> Path:
    """보조 배치 스크립트를 백그라운드로 실행해 exe 교체 후 재실행을 예약한다."""
    if current_exe is None:
        if not getattr(sys, "frozen", False):
            raise UpdateError("실행 파일(.exe) 모드에서만 자동 교체를 지원합니다.")
        current_exe = Path(sys.executable)
    target_pid = pid if pid is not None else os.getpid()
    script_path = new_exe.parent / "apply_update.cmd"
    script_path.write_text(build_replace_script(new_exe, current_exe, target_pid), encoding="utf-8")

    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(
        ["cmd.exe", "/c", str(script_path)],
        cwd=str(new_exe.parent),
        creationflags=creationflags,
        close_fds=True,
    )
    return script_path

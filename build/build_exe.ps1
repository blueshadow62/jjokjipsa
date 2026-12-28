# 쪽집사 (Jjokjipsa) Windows 배포용 .exe 빌드 스크립트
# 사용: PowerShell에서 coolmsg-todo 폴더로 이동 후 .\build\build_exe.ps1 실행

$ErrorActionPreference = "Continue"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host "[1/3] 빌드 도구 확인..." -ForegroundColor Cyan
python -c "import PIL, pystray, PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "필수 패키지(Pillow, pystray, pyinstaller) 설치를 진행합니다..." -ForegroundColor Yellow
    python -m pip install -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "패키지 설치 실패 (exit $LASTEXITCODE)" }
}

Write-Host "[2/4] 아이콘(.ico) 및 버전 정보 생성..." -ForegroundColor Cyan
New-Item -ItemType Directory -Force -Path "$ProjectRoot\build\assets" | Out-Null
python -c "from app.main import save_app_icon; save_app_icon(r'$ProjectRoot\build\assets\jjokjipsa.ico')"
if ($LASTEXITCODE -ne 0) { throw "아이콘 생성 실패 (exit $LASTEXITCODE)" }

@'
import os
from pathlib import Path
from app import APP_COPYRIGHT, APP_DISPLAY_NAME, APP_NAME, __version__
parts = [int(x) for x in __version__.split(".") if x.isdigit()]
while len(parts) < 4:
    parts.append(0)
v = tuple(parts[:4])
content = f"""VSVersionInfo(
  ffi=FixedFileInfo(
    filevers={v},
    prodvers={v},
    mask=0x3f,
    flags=0x0,
    OS=0x40004,
    fileType=0x1,
    subtype=0x0,
    date=(0, 0)
  ),
  kids=[
    StringFileInfo([
      StringTable(
        '041204b0',
        [
          StringStruct('CompanyName', 'blueshadow62'),
          StringStruct('FileDescription', '{APP_DISPLAY_NAME} ({APP_NAME})'),
          StringStruct('FileVersion', '{__version__}'),
          StringStruct('InternalName', '{APP_NAME}'),
          StringStruct('LegalCopyright', '{APP_COPYRIGHT}'),
          StringStruct('OriginalFilename', '{APP_NAME}.exe'),
          StringStruct('ProductName', '{APP_DISPLAY_NAME}'),
          StringStruct('ProductVersion', '{__version__}'),
        ]
      )
    ]),
    VarFileInfo([VarStruct('Translation', [1042, 1200])])
  ]
)
"""
Path("build/assets/version_info.txt").write_text(content, encoding="utf-8")
'@ | python -
if ($LASTEXITCODE -ne 0) { throw "버전 정보 생성 실패 (exit $LASTEXITCODE)" }

Write-Host "[3/4] PyInstaller 빌드 (dist\Jjokjipsa.exe)..." -ForegroundColor Cyan
python -m PyInstaller `
    --noconfirm `
    --clean `
    --windowed `
    --onefile `
    --name "Jjokjipsa" `
    --icon "$ProjectRoot\build\assets\jjokjipsa.ico" `
    --version-file "$ProjectRoot\build\assets\version_info.txt" `
    --add-data "$ProjectRoot\help\privacy.html:help" `
    --hidden-import "pystray._win32" `
    --hidden-import "PIL._tkinter_finder" `
    "$ProjectRoot\app\main.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller 빌드 실패 (exit $LASTEXITCODE)" }

Write-Host "[4/4] SHA256SUMS.txt 생성..." -ForegroundColor Cyan
$ExePath = "$ProjectRoot\dist\Jjokjipsa.exe"
$Hash = (Get-FileHash -Path $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
[System.IO.File]::WriteAllText("$ProjectRoot\dist\SHA256SUMS.txt", "$Hash  Jjokjipsa.exe`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host "`n빌드 완료! 실행 파일: $ExePath" -ForegroundColor Green
Write-Host "무결성 해시: $Hash (dist\SHA256SUMS.txt)" -ForegroundColor Green

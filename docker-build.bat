@echo off
chcp 65001 >nul
cd /d "%~dp0"
rem 版本号只认 app\config.py，和 GitHub Actions 保持同一来源（不 import，避免依赖问题）。
set VERSION=dev
for /f "usebackq delims=" %%v in (`python -c "import re;print(re.search(r'VERSION = \"([^\"]+)\"', open(r'app\config.py', encoding='utf-8').read()).group(1))"`) do set VERSION=%%v
set IMAGE=jokermelove/huangguo-collector:%VERSION%
set TAR=huangguo-collector-%VERSION%.tar

echo Building %IMAGE% ...
docker build --platform linux/amd64 --build-arg VERSION=%VERSION% -t %IMAGE% .
if errorlevel 1 (
  echo Build failed.
  pause
  exit /b 1
)

echo Saving image to %TAR% ...
docker save %IMAGE% -o %TAR%
echo Done.
echo Import on NAS: docker load -i %TAR%
pause













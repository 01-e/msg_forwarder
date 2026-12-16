@echo off
setlocal
chcp 65001 >nul
pushd "%~dp0" || exit /b 1
where uv >nul 2>&1
if errorlevel 1 (
    echo 未找到 uv。请先安装 uv，重新打开启动脚本。
    goto failed
)
call docker compose version >nul 2>&1
if errorlevel 1 echo 未找到 Docker Compose。请打开 Docker Desktop 后刷新页面。
echo 正在启动客户实例管理总控台，请保留此窗口。按 Ctrl+C 可退出总控台。
echo http://127.0.0.1:8700/
set "PYTHONUTF8=1"
call uv run --locked python -m fwd.cli.fleet_admin --open-browser
if errorlevel 1 goto failed
popd
exit /b 0
:failed
echo 启动失败。请检查上方提示，如已启动请直接打开 http://127.0.0.1:8700/
popd
pause
exit /b 1

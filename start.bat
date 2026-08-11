@echo off
REM ============================================================
REM  B站直播自托管中继 - Windows 一键启动
REM  用法：双击本文件即可；需本机已装 Python 3（装的时候勾选 "Add Python to PATH"）
REM  启动后浏览器打开 http://localhost:8000/bili.m3u 拿到订阅源
REM  弹幕网页： http://localhost:8000/danmu.html?room=房间号
REM ============================================================
setlocal
set PY=
where python >nul 2>nul && set PY=python
if not defined PY ( where py >nul 2>nul && set PY=py )
if not defined PY (
  echo.
  echo [错误] 未检测到 Python。请先安装： https://www.python.org/downloads/
  echo          安装时务必勾选 "Add Python to PATH" 这一项。
  echo.
  pause
  exit /b 1
)

echo [bili_relay] 使用 %PY% 启动服务，端口 8000 ...
echo [bili_relay] 订阅源: http://localhost:8000/bili.m3u
echo [bili_relay] 弹幕页: http://localhost:8000/danmu.html?room=房间号
echo [bili_relay] 关闭窗口即停止服务。
echo.
%PY% "%~dp0bili_relay.py"
pause

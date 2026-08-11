#!/usr/bin/env bash
# B站直播中继启动脚本（CloudStudio / Linux）
# 用法： bash start.sh   （默认端口 8000，可用 PORT=8080 bash start.sh 改端口）
cd "$(dirname "$0")"
PORT="${PORT:-8000}"
echo "启动 B站直播中继，端口 $PORT ..."
python3 bili_relay.py

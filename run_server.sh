#!/bin/bash
# 啟動擴充功能用的本機伺服器，例如：./run_server.sh --lang ja
cd "$(dirname "$0")"
exec .venv/bin/python -m subtitler.server "$@"

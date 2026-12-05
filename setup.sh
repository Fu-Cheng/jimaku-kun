#!/bin/bash
# 一次性安裝：建立 Python 環境 + 編譯系統聲音擷取程式
set -euo pipefail
cd "$(dirname "$0")"
PY=${PYTHON:-/opt/homebrew/bin/python3.12}
[ -d .venv ] || "$PY" -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
./audiotap/build.sh
echo "完成。執行：./run.sh"

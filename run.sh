#!/bin/bash
# 啟動字幕君，參數會原封不動傳下去，例如：./run.sh --lang ja --mode zh
cd "$(dirname "$0")"
exec .venv/bin/python -m subtitler "$@"

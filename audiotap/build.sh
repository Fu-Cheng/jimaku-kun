#!/bin/bash
# 編譯 SystemAudioTap（把 Info.plist 嵌入執行檔，macOS 才會跳出「系統音訊錄製」權限詢問）
set -euo pipefail
cd "$(dirname "$0")"
swiftc -O SystemAudioTap.swift -o SystemAudioTap \
  -target arm64-apple-macosx14.2 \
  -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker Info.plist
codesign --force --sign - --identifier local.jimakukun.audiotap SystemAudioTap
echo "built: $(pwd)/SystemAudioTap"

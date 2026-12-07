#!/bin/bash
# 一鍵安裝：本地 Whisper (mlx-whisper) + 資料夾監看 + 開機自動啟動
set -e
ROOT="$(cd "$(dirname "$0")" && pwd)"
MODEL="mlx-community/whisper-large-v3-turbo"

echo "==> 工作資料夾 $ROOT"
mkdir -p "$ROOT"/{inbox,transcripts,logs}

echo "==> 檢查 ffmpeg"
if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then brew install ffmpeg
  else echo "請先安裝 Homebrew (https://brew.sh) 後重跑本腳本"; exit 1; fi
fi

echo "==> 建立 Python venv 並安裝 mlx-whisper"
PY=$(command -v python3.12 || command -v python3.11 || command -v python3)
"$PY" -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -q --upgrade pip
"$ROOT/.venv/bin/pip" install -q -r "$ROOT/requirements.txt"

echo "==> 下載模型 $MODEL (約 1.6GB，只需一次)"
"$ROOT/.venv/bin/python" -c "from huggingface_hub import snapshot_download; snapshot_download('$MODEL')"

echo "==> 設定 launchd：inbox 有檔案變動時才執行，轉完即結束"
PLIST="$HOME/Library/LaunchAgents/com.stt.watch.plist"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.stt.watch</string>
  <key>ProgramArguments</key><array>
    <string>$ROOT/.venv/bin/python</string><string>$ROOT/scripts/stt_watch.py</string><string>--once</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>WatchPaths</key><array><string>$ROOT/inbox</string></array>
  <key>StandardOutPath</key><string>$ROOT/logs/stt.log</string>
  <key>StandardErrorPath</key><string>$ROOT/logs/stt.err.log</string>
</dict></plist>
PL
launchctl unload "$PLIST" 2>/dev/null || true
launchctl load "$PLIST"

echo
echo "✅ 完成！把 mp4/m4a 丟進:  $ROOT/inbox"
echo "   逐字稿會出現在:        $ROOT/transcripts  (.md + .txt)"
echo "   看進度:             tail -f $ROOT/logs/stt.log"

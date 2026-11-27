#!/bin/bash
# GjdEtf 看板一键安装/启动。幂等，可重复执行。
set -e
cd "$(dirname "$0")"
ROOT="$(pwd)"
PY="$ROOT/.venv/bin/python"
PORT=$("$PY" -c "import json;print(json.load(open('config.json'))['port'])")

# 1. 依赖
[ -x "$PY" ] || { python3 -m venv .venv; "$PY" -m pip install -q flask requests; }

# 2. 初始化数据库（仅首次：导入种子数据）
if [ ! -f data/gjdetf.db ]; then
  echo "初始化数据库 + 导入种子数据…"
  node pipeline/js2json.js data/seed/legacy_data.js > data/seed/legacy_islands.json
  "$PY" pipeline/seed_legacy.py
fi

# 3. launchd：服务常驻 + 每日 15:35 / 20:05 日更管线（含主动 ETF 日度）
PLIST_SRV="$HOME/Library/LaunchAgents/com.gjdetf.server.plist"
PLIST_JOB="$HOME/Library/LaunchAgents/com.gjdetf.daily.plist"
PLIST_AETF="$HOME/Library/LaunchAgents/com.gjdetf.aetf.plist"
PLIST_RPT="$HOME/Library/LaunchAgents/com.gjdetf.report.plist"
PLIST_RVW="$HOME/Library/LaunchAgents/com.gjdetf.review.plist"

cat > "$PLIST_SRV" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gjdetf.server</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$ROOT/server.py</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$ROOT/data/server.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/server.log</string>
</dict></plist>
EOF

cat > "$PLIST_JOB" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gjdetf.daily</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>-c</string>
    <string>"$PY" "$ROOT/pipeline/daily_update.py" &amp;&amp; "$PY" "$ROOT/pipeline/aetf_update.py" --daily --profiles</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StartCalendarInterval</key><array>
    <dict><key>Hour</key><integer>15</integer><key>Minute</key><integer>35</integer></dict>
    <dict><key>Hour</key><integer>20</integer><key>Minute</key><integer>5</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$ROOT/data/daily_update.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/daily_update.log</string>
</dict></plist>
EOF

# 主动 ETF PCF 盘前抓取（清单 8:30 发布；非交易日脚本内自动跳过）
cat > "$PLIST_AETF" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gjdetf.aetf</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$ROOT/pipeline/aetf_update.py</string><string>--pcf</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StartCalendarInterval</key><array>
    <dict><key>Hour</key><integer>8</integer><key>Minute</key><integer>45</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$ROOT/data/aetf_update.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/aetf_update.log</string>
</dict></plist>
EOF

# 主动 ETF 每日研判（周一~周五 20:22，日更链 20:05 跑完后；kimi 无头模式写报告入库）
cat > "$PLIST_RPT" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gjdetf.report</string>
  <key>ProgramArguments</key><array><string>$ROOT/pipeline/run_daily_report.sh</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StartCalendarInterval</key><array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>22</integer></dict>
    <dict><key>Weekday</key><integer>2</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>22</integer></dict>
    <dict><key>Weekday</key><integer>3</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>22</integer></dict>
    <dict><key>Weekday</key><integer>4</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>22</integer></dict>
    <dict><key>Weekday</key><integer>5</integer><key>Hour</key><integer>20</integer><key>Minute</key><integer>22</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$ROOT/data/report.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/report.log</string>
</dict></plist>
EOF

# 周末复盘（周六 10:07：对照本周预测命中率，更新 data/aetf_strategy.md）
cat > "$PLIST_RVW" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.gjdetf.review</string>
  <key>ProgramArguments</key><array><string>$ROOT/pipeline/run_weekly_review.sh</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>StartCalendarInterval</key><array>
    <dict><key>Weekday</key><integer>6</integer><key>Hour</key><integer>10</integer><key>Minute</key><integer>7</integer></dict>
  </array>
  <key>StandardOutPath</key><string>$ROOT/data/report.log</string>
  <key>StandardErrorPath</key><string>$ROOT/data/report.log</string>
</dict></plist>
EOF

launchctl unload "$PLIST_SRV" 2>/dev/null || true
launchctl unload "$PLIST_JOB" 2>/dev/null || true
launchctl unload "$PLIST_AETF" 2>/dev/null || true
launchctl unload "$PLIST_RPT" 2>/dev/null || true
launchctl unload "$PLIST_RVW" 2>/dev/null || true
launchctl load "$PLIST_SRV"
launchctl load "$PLIST_JOB"
launchctl load "$PLIST_AETF"
launchctl load "$PLIST_RPT"
launchctl load "$PLIST_RVW"

sleep 1
echo ""
echo "安装完成："
echo "  看板地址   http://127.0.0.1:$PORT （主动 ETF 看板 http://127.0.0.1:$PORT/active）"
echo "  服务常驻   com.gjdetf.server（崩溃自动重启，开机自启）"
echo "  日更任务   com.gjdetf.daily（每天 15:35 / 20:05，非交易日自动跳过）"
echo "  PCF 抓取   com.gjdetf.aetf（每天 08:45 主动 ETF 申赎清单，非交易日自动跳过）"
echo "  每日研判   com.gjdetf.report（周一~周五 20:22，kimi 无头写研判入库）"
echo "  周末复盘   com.gjdetf.review（周六 10:07，命中率检验 + 更新策略）"
echo "  日志       data/server.log / data/daily_update.log / data/aetf_update.log / data/report.log"
echo "  卸载       ./uninstall.sh"

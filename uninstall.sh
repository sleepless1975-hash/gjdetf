#!/bin/bash
# 卸载 launchd 任务并停止看板服务（不动代码和数据）
PLIST_SRV="$HOME/Library/LaunchAgents/com.gjdetf.server.plist"
PLIST_JOB="$HOME/Library/LaunchAgents/com.gjdetf.daily.plist"
PLIST_AETF="$HOME/Library/LaunchAgents/com.gjdetf.aetf.plist"
PLIST_RPT="$HOME/Library/LaunchAgents/com.gjdetf.report.plist"
PLIST_RVW="$HOME/Library/LaunchAgents/com.gjdetf.review.plist"
launchctl unload "$PLIST_SRV" 2>/dev/null && rm -f "$PLIST_SRV" && echo "已卸载 com.gjdetf.server"
launchctl unload "$PLIST_JOB" 2>/dev/null && rm -f "$PLIST_JOB" && echo "已卸载 com.gjdetf.daily"
launchctl unload "$PLIST_AETF" 2>/dev/null && rm -f "$PLIST_AETF" && echo "已卸载 com.gjdetf.aetf"
launchctl unload "$PLIST_RPT" 2>/dev/null && rm -f "$PLIST_RPT" && echo "已卸载 com.gjdetf.report"
launchctl unload "$PLIST_RVW" 2>/dev/null && rm -f "$PLIST_RVW" && echo "已卸载 com.gjdetf.review"

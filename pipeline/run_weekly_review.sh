#!/bin/bash
# 主动 ETF 周末复盘：本周无日报则静默退出，否则 kimi 无头复盘 + 更新策略。
cd "$(dirname "$0")/.."
PY="$(pwd)/.venv/bin/python"
OUT="$("$PY" pipeline/aetf_report.py --week 2>/dev/null)" || exit 0
echo "$OUT" | grep -q "本周无每日报告" && exit 0
KIMI="$(command -v kimi || echo "$HOME/.kimi-code/bin/kimi")"
exec "$KIMI" -p "$(cat pipeline/prompts/weekly_review.md)"

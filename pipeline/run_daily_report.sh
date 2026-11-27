#!/bin/bash
# 主动 ETF 每日研判：先探测是否交易日（非交易日静默退出），再 kimi 无头写报告。
cd "$(dirname "$0")/.."
PY="$(pwd)/.venv/bin/python"
"$PY" pipeline/aetf_report.py --digest >/dev/null 2>&1 || exit 0
KIMI="$(command -v kimi || echo "$HOME/.kimi-code/bin/kimi")"
exec "$KIMI" -p "$(cat pipeline/prompts/daily_report.md)"

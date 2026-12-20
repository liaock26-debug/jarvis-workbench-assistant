#!/usr/bin/env bash
# 場地檢查（約 1 分鐘，只讀，不改任何狀態）：WSL/ROS、三個服務、初始擺放、網路、Gemini 金鑰、Discord、
# 麥克風、聲紋、TTS、手臂、相機、CPU、磁碟、時鐘。每項 PASS / WARN / FAIL + 修正方法，最後一行是結論。
#   bash scripts/preflight.sh            # 文字輸出
#   bash scripts/preflight.sh --json     # JSON
#   bash scripts/preflight.sh --quick    # Gemini 只驗證金鑰，不用生成額度
#   Windows：scripts\run_demo.cmd check
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$ROOT/scripts/dev_env.sh" >/dev/null 2>&1
exec timeout 90 python3 -u "$ROOT/scripts/preflight.py" "$@"

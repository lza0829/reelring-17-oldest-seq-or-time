#!/usr/bin/env bash
# 环录匣「最旧覆盖」比较脚本入口：准备一个装好后端依赖的 venv，然后跑比较脚本。
# 也可以直接用任意已装好 fastapi/uvicorn 的解释器：
#   python3 scripts/compare_cover.py
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${REELRING_VENV:-/tmp/reelring-venv}"
PY="$VENV/bin/python"

if [ ! -x "$PY" ]; then
  echo "[run_compare] 创建虚拟环境 $VENV"
  python3 -m venv "$VENV"
  "$PY" -m pip install -q --upgrade pip
  "$PY" -m pip install -q -r "$ROOT/backend/requirements.txt"
fi

exec "$PY" "$ROOT/scripts/compare_cover.py" "$@"

#!/usr/bin/env bash
# 本机定时 / 手动推送入口：读取 .env 后执行 auto_get_and_push.py
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

if [[ -f "$ROOT/.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  source "$ROOT/.env"
  set +a
fi

if [[ -z "${BARK_KEY:-}" ]]; then
  echo "缺少 BARK_KEY：请在 $ROOT/.env 里写 BARK_KEY=你的key" >&2
  exit 1
fi

PYTHON="$ROOT/myenv/bin/python"
if [[ ! -x "$PYTHON" ]]; then
  PYTHON="$(command -v python3)"
fi

exec "$PYTHON" "$ROOT/auto_get_and_push.py"

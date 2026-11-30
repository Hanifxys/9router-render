#!/bin/sh
set -e

mkdir -p "${DATA_DIR}"

# 1. Restore persistent DB/OAuth state from Private HF Dataset
python3 /app/sync_state.py restore || true

# 2. Start background state sync watcher
python3 /app/sync_state.py watch &
WATCH_PID=$!

# 3. Start lightweight 24/7 Telegram Bot bridge (if TELEGRAM_BOT_TOKEN is set)
python3 /app/telegram_bot.py &
TG_PID=$!

# 4. Graceful shutdown hook to flush final state backup before Render spins down container
cleanup() {
  echo "[entrypoint] Caught termination signal, flushing final state backup..."
  python3 /app/sync_state.py backup || true
  kill "${TG_PID}" 2>/dev/null || true
  kill "${WATCH_PID}" 2>/dev/null || true
  exit 0
}
trap cleanup TERM INT

# 5. Start 9Router on Render's dynamic $PORT (default 10000)
exec 9router -H 0.0.0.0 -p "${PORT:-10000}" -n -l --skip-update

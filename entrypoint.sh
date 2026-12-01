#!/bin/sh
set -e

mkdir -p "${DATA_DIR}" /home/node/.tailscale

# 1. Restore persistent DB/OAuth state from Private HF Dataset
python3 /app/sync_state.py restore || true

# 2. Start Tailscale in a NON-BLOCKING background subshell AFTER 9Router binds $PORT
# Prevents Render port scanner from probing tailscaled PeerAPI or blocking 9Router boot
if [ -n "${TAILSCALE_AUTHKEY}" ]; then
  (
    sleep 6
    echo "[tailscale] Starting tailscaled in userspace-networking mode..."
    tailscaled \
      --tun=userspace-networking \
      --state=/home/node/.tailscale/tailscaled.state \
      --socket=/tmp/tailscaled.sock \
      --socks5-server=127.0.0.1:1055 \
      --outbound-http-proxy-listen=127.0.0.1:1055 >/tmp/tailscaled.log 2>&1 &
    sleep 3
    tailscale --socket=/tmp/tailscaled.sock up \
      --timeout=20s \
      --authkey="${TAILSCALE_AUTHKEY}" \
      --hostname="${TAILSCALE_HOSTNAME:-9router-render}" \
      --accept-routes || echo "[tailscale] up warning (check TAILSCALE_AUTHKEY)"
    tailscale --socket=/tmp/tailscaled.sock serve --bg "${PORT:-10000}" >/dev/null 2>&1 || true
    echo "[tailscale] Connected IP: $(tailscale --socket=/tmp/tailscaled.sock ip -4 2>/dev/null || echo pending)"
  ) &
fi

# 3. Start Cloudflare Tunnel in background (Named or Quick Tunnel)
if [ -n "${CLOUDFLARE_TUNNEL_TOKEN}" ]; then
  echo "[cloudflared] Starting Named Cloudflare Tunnel..."
  cloudflared tunnel --no-autoupdate run --token "${CLOUDFLARE_TUNNEL_TOKEN}" &
  CF_PID=$!
elif [ "${ENABLE_QUICK_TUNNEL}" = "true" ]; then
  echo "[cloudflared] Starting Quick Cloudflare Tunnel -> http://127.0.0.1:${PORT:-10000}..."
  cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:${PORT:-10000}" &
  CF_PID=$!
fi

# 4. Start background state sync watcher with auto-restart watchdog
(
  STOP_WATCH=0
  trap 'STOP_WATCH=1; [ -n "${WATCH_CHILD}" ] && kill "${WATCH_CHILD}" 2>/dev/null || true; exit 0' TERM INT
  while [ "${STOP_WATCH}" -eq 0 ]; do
    python3 /app/sync_state.py watch &
    WATCH_CHILD=$!
    wait "${WATCH_CHILD}" 2>/dev/null || true
    [ "${STOP_WATCH}" -eq 1 ] && break
    echo "[watchdog] sync_state watch exited, restarting in 5s..."
    sleep 5
  done
) &
WATCH_PID=$!

# 5. Start lightweight 24/7 Telegram Bot bridge AFTER 9Router binds $PORT, with crash-loop alert watchdog
(
  STOP_BOT=0
  CRASH_COUNT=0
  trap 'STOP_BOT=1; [ -n "${BOT_CHILD}" ] && kill "${BOT_CHILD}" 2>/dev/null || true; exit 0' TERM INT

  # Wait for local 9Router HTTP server to be ready (prevents Errno 111 Connection refused on queued Telegram messages)
  READY=0
  i=0
  while [ "$i" -lt 30 ] && [ "${STOP_BOT}" -eq 0 ]; do
    if curl -fsS --max-time 2 "http://127.0.0.1:${PORT:-10000}/login" >/dev/null 2>&1; then
      READY=1
      break
    fi
    i=$((i + 1))
    sleep 2
  done
  echo "[watchdog] 9Router local port ${PORT:-10000} ready=${READY} (waited $((i * 2))s), starting telegram_bot.py..."

  while [ "${STOP_BOT}" -eq 0 ]; do
    START_TS=$(date +%s)
    python3 /app/telegram_bot.py >/tmp/tg_bot.log 2>&1 &
    BOT_CHILD=$!
    wait "${BOT_CHILD}" 2>/dev/null || true
    [ "${STOP_BOT}" -eq 1 ] && break
    cat /tmp/tg_bot.log | tail -n 20 || true
    RUN_SECS=$(($(date +%s) - START_TS))
    if [ "${RUN_SECS}" -lt 30 ]; then
      CRASH_COUNT=$((CRASH_COUNT + 1))
    else
      CRASH_COUNT=1
    fi
    echo "[watchdog] telegram_bot.py exited after ${RUN_SECS}s (consecutive_crashes=${CRASH_COUNT}), restarting in 5s..."
    if [ "${CRASH_COUNT}" -eq 3 ] && [ -n "${TELEGRAM_BOT_TOKEN}" ] && [ -n "${TELEGRAM_ALLOWED_USER_IDS}" ]; then
      ADMIN_ID=$(echo "${TELEGRAM_ALLOWED_USER_IDS}" | cut -d',' -f1 | tr -d ' ')
      ERR_TAIL=$(tail -n 8 /tmp/tg_bot.log 2>/dev/null | tr '\n' ' ' | cut -c1-350)
      curl -fsS --max-time 10 -X POST "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -d "chat_id=${ADMIN_ID}" \
        --data-urlencode "text=[ALERT] yuuhu telegram_bot.py crash loop (3x). Last log: ${ERR_TAIL}" >/dev/null 2>&1 || true
    fi
    sleep 5
  done
) &
TG_PID=$!

# 5b. Built-in 24/7 Public Edge Keep-Alive (prevents Render 15m idle spin-down even if GitHub Actions cron is off)
(
  sleep 25
  KA_BASE="${KEEP_ALIVE_URL:-${RENDER_EXTERNAL_URL:-https://ninerouter-private-gateway.onrender.com}}"
  KA_BASE="${KA_BASE%/}"
  case "${KA_BASE}" in
    */login) KA_TARGET="${KA_BASE}" ;;
    *) KA_TARGET="${KA_BASE}/login" ;;
  esac
  echo "[keepalive] Public edge self-ping active -> ${KA_TARGET} (every 240s)"
  while true; do
    curl -fsS -A "Mozilla/5.0 (9Router-KeepAlive)" -H "Cache-Control: no-cache, no-store" --max-time 20 "${KA_TARGET}?_shka=$(date +%s)" >/dev/null 2>&1 || true
    sleep 240
  done
) &
KA_PID=$!

# 6. Graceful shutdown hook to flush final state backup before Render spins down container
cleanup() {
  echo "[entrypoint] Caught termination signal, flushing final state backup..."
  python3 /app/sync_state.py backup || true
  [ -n "${KA_PID}" ] && kill "${KA_PID}" 2>/dev/null || true
  [ -n "${TG_PID}" ] && kill "${TG_PID}" 2>/dev/null || true
  [ -n "${WATCH_PID}" ] && kill "${WATCH_PID}" 2>/dev/null || true
  [ -n "${CF_PID}" ] && kill "${CF_PID}" 2>/dev/null || true
  exit 0
}
trap cleanup TERM INT

# 7. Start 9Router IMMEDIATELY on Render's dynamic $PORT (default 10000)
exec 9router -H 0.0.0.0 -p "${PORT:-10000}" -n -l --skip-update

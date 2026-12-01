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

# 5. Start lightweight 24/7 Telegram Bot bridge with auto-restart watchdog
(
  STOP_BOT=0
  trap 'STOP_BOT=1; [ -n "${BOT_CHILD}" ] && kill "${BOT_CHILD}" 2>/dev/null || true; exit 0' TERM INT
  while [ "${STOP_BOT}" -eq 0 ]; do
    python3 /app/telegram_bot.py &
    BOT_CHILD=$!
    wait "${BOT_CHILD}" 2>/dev/null || true
    [ "${STOP_BOT}" -eq 1 ] && break
    echo "[watchdog] telegram_bot.py exited, restarting in 3s..."
    sleep 3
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

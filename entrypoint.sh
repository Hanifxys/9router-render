#!/bin/sh
set -e

mkdir -p "${DATA_DIR}" /home/node/.tailscale

# 1. Restore persistent DB/OAuth state from Private HF Dataset
python3 /app/sync_state.py restore || true

# 2. Start Tailscale in unprivileged userspace-networking mode (if TAILSCALE_AUTHKEY is set)
if [ -n "${TAILSCALE_AUTHKEY}" ]; then
  echo "[tailscale] Starting tailscaled in userspace-networking mode..."
  tailscaled \
    --tun=userspace-networking \
    --state=/home/node/.tailscale/tailscaled.state \
    --socket=/tmp/tailscaled.sock \
    --socks5-server=127.0.0.1:1055 \
    --outbound-http-proxy-listen=127.0.0.1:1055 &
  TS_PID=$!
  sleep 2
  tailscale --socket=/tmp/tailscaled.sock up \
    --authkey="${TAILSCALE_AUTHKEY}" \
    --hostname="${TAILSCALE_HOSTNAME:-9router-render}" \
    --accept-routes || echo "[tailscale] up warning (check authkey)"
  # Expose local 9router port over private Tailscale Serve if enabled
  tailscale --socket=/tmp/tailscaled.sock serve --bg "${PORT:-10000}" 2>/dev/null || true
  echo "[tailscale] IP: $(tailscale --socket=/tmp/tailscaled.sock ip -4 2>/dev/null || echo pending)"
fi

# 3. Start Cloudflare Tunnel (Named Tunnel via CLOUDFLARE_TUNNEL_TOKEN or Quick Tunnel via ENABLE_QUICK_TUNNEL=true)
if [ -n "${CLOUDFLARE_TUNNEL_TOKEN}" ]; then
  echo "[cloudflared] Starting Named Cloudflare Tunnel..."
  cloudflared tunnel --no-autoupdate run --token "${CLOUDFLARE_TUNNEL_TOKEN}" &
  CF_PID=$!
elif [ "${ENABLE_QUICK_TUNNEL}" = "true" ]; then
  echo "[cloudflared] Starting Quick Cloudflare Tunnel -> http://127.0.0.1:${PORT:-10000}..."
  cloudflared tunnel --no-autoupdate --url "http://127.0.0.1:${PORT:-10000}" &
  CF_PID=$!
fi

# 4. Start background state sync watcher
python3 /app/sync_state.py watch &
WATCH_PID=$!

# 5. Start lightweight 24/7 Telegram Bot bridge (if TELEGRAM_BOT_TOKEN is set)
python3 /app/telegram_bot.py &
TG_PID=$!

# 6. Graceful shutdown hook to flush final state backup before Render spins down container
cleanup() {
  echo "[entrypoint] Caught termination signal, flushing final state backup..."
  python3 /app/sync_state.py backup || true
  [ -n "${TG_PID}" ] && kill "${TG_PID}" 2>/dev/null || true
  [ -n "${WATCH_PID}" ] && kill "${WATCH_PID}" 2>/dev/null || true
  [ -n "${CF_PID}" ] && kill "${CF_PID}" 2>/dev/null || true
  [ -n "${TS_PID}" ] && kill "${TS_PID}" 2>/dev/null || true
  exit 0
}
trap cleanup TERM INT

# 7. Start 9Router on Render's dynamic $PORT (default 10000)
exec 9router -H 0.0.0.0 -p "${PORT:-10000}" -n -l --skip-update

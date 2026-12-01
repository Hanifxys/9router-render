FROM node:22-slim

# Lean cached base layer for Render Free Tier (512 MB RAM):
# Python3 + git + ripgrep + ffmpeg (video/audio multimodal) + Tailscale + cloudflared
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    python3-venv \
    git \
    ripgrep \
    ffmpeg \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Tailscale static binaries (supports unprivileged userspace-networking mode on Render)
RUN curl -fsSL https://pkgs.tailscale.com/stable/tailscale_latest_amd64.tgz -o /tmp/tailscale.tgz && \
    tar -xzf /tmp/tailscale.tgz -C /tmp && \
    cp /tmp/tailscale_*_amd64/tailscale /tmp/tailscale_*_amd64/tailscaled /usr/local/bin/ && \
    chmod +x /usr/local/bin/tailscale /usr/local/bin/tailscaled && \
    rm -rf /tmp/tailscale.tgz /tmp/tailscale_*_amd64

# Install cloudflared static binary (Cloudflare Named & Quick Tunnels)
RUN curl -fsSL https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -o /usr/local/bin/cloudflared && \
    chmod +x /usr/local/bin/cloudflared

# Use built-in non-root user `node` (UID 1000 already exists in node:22-slim)
ENV HOME=/home/node \
    PATH=/home/node/.local/bin:/opt/venv/bin:$PATH \
    DATA_DIR=/home/node/.9router \
    WORKSPACE_DIR=/home/node/workspace \
    AGENT_BUNDLE_DIR=/home/node/agent_bundle \
    SANDBOX_DIR=/home/node/sandbox \
    PORT=10000 \
    HOSTNAME=0.0.0.0 \
    NODE_OPTIONS="--max-old-space-size=280"

# Lightweight venv (huggingface_hub + pure-Python pypdf + YouTube/social media extractors)
RUN python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir huggingface_hub pypdf youtube-transcript-api yt-dlp

# Install 9router globally
RUN npm install -g 9router --no-audit --no-fund && npm cache clean --force

WORKDIR /app
COPY --chown=node:node brain_db.py sync_state.py telegram_bot.py entrypoint.sh /app/
COPY --chown=node:node knowledge/ /app/knowledge/
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/brain_db.py /app/sync_state.py /app/telegram_bot.py && \
    chmod +x /app/entrypoint.sh && \
    mkdir -p /home/node/.9router /home/node/.tailscale /home/node/workspace /home/node/agent_bundle /home/node/sandbox && \
    chown -R node:node /home/node /app

USER node
EXPOSE 10000

ENTRYPOINT ["/app/entrypoint.sh"]

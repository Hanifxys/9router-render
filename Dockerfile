FROM node:22-slim

# Lean image for Render Free Tier (512 MB RAM): Python3 + huggingface_hub for state sync + stdlib Telegram bot
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    python3-venv \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Use built-in non-root user `node` (UID 1000 already exists in node:22-slim)
ENV HOME=/home/node \
    PATH=/home/node/.local/bin:/opt/venv/bin:$PATH \
    DATA_DIR=/home/node/.9router \
    PORT=10000 \
    HOSTNAME=0.0.0.0 \
    NODE_OPTIONS="--max-old-space-size=320"

# Lightweight venv (only huggingface_hub, avoids OOM on 512MB RAM free tier)
RUN python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir huggingface_hub

# Install 9router globally
RUN npm install -g 9router --no-audit --no-fund && npm cache clean --force

WORKDIR /app
COPY --chown=node:node sync_state.py telegram_bot.py entrypoint.sh /app/
RUN sed -i 's/\r$//' /app/entrypoint.sh /app/sync_state.py /app/telegram_bot.py && \
    chmod +x /app/entrypoint.sh && \
    mkdir -p /home/node/.9router && \
    chown -R node:node /home/node /app

USER node
EXPOSE 10000

ENTRYPOINT ["/app/entrypoint.sh"]

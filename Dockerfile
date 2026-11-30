FROM node:22-slim

# Lean image for Render Free Tier (512 MB RAM): only Python3 + huggingface_hub for state sync
RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    python3-pip \
    python3-venv \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:/opt/venv/bin:$PATH \
    DATA_DIR=/home/user/data/9router \
    XDG_CONFIG_HOME=/home/user/data \
    PORT=10000 \
    HOSTNAME=0.0.0.0 \
    NODE_OPTIONS="--max-old-space-size=320"

# Lightweight venv (only huggingface_hub, avoids OOM on 512MB RAM free tier)
RUN python3 -m venv /opt/venv && \
    /opt/venv/bin/pip install --no-cache-dir huggingface_hub

# Install 9router globally
RUN npm install -g 9router --no-audit --no-fund && npm cache clean --force

WORKDIR /app
COPY --chown=1000:1000 sync_state.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh && \
    mkdir -p /home/user/data/9router && \
    chown -R 1000:1000 /home/user /app

USER 1000
EXPOSE 10000

ENTRYPOINT ["/app/entrypoint.sh"]

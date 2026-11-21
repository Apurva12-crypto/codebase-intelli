#!/usr/bin/env bash
# Builds ./hf-space/ for a free Hugging Face Space (Docker SDK): exactly three flat files,
# so it uploads through the web UI too (which flattens folders):  README.md, Dockerfile, app.tgz
#   1. Create a Space: https://huggingface.co/new-space  (SDK: Docker, hardware: CPU basic - free, public)
#   2. ./deploy/make_hf_space.sh
#   3. Upload the three files in hf-space/ (Files -> Add file -> Upload files), or git push them.
set -euo pipefail
OUT=hf-space; rm -rf "$OUT"; mkdir "$OUT"
git ls-files | grep -vE '^(tests|docs|deploy|\.github)/|^Dockerfile$|^\.dockerignore$|^render\.yaml$' | tar czf "$OUT/app.tgz" -T -
cat > "$OUT/README.md" <<'YAML'
---
title: Codebase Intelli
colorFrom: green
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Ask any Python repo how it works. Cited answers.
---
Ask a codebase how it works and get answers with file and line citations. Bring your own Anthropic API key
(it stays in your browser). Source: https://github.com/Apurva12-crypto/codebase-intelli
YAML
cat > "$OUT/Dockerfile" <<'DOCKER'
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* && useradd -m -u 1000 app
WORKDIR /app
COPY app.tgz /tmp/app.tgz
RUN tar xzf /tmp/app.tgz -C /app && rm /tmp/app.tgz && pip install --no-cache-dir -r requirements.txt && chown -R app:app /app
USER app
ENV TRUST_PROXY=1 ALLOW_SERVER_KEY=0 MAX_REPOS=3 MAX_REPO_MB=40 PYTHONUNBUFFERED=1 \
    FRAME_ANCESTORS="https://huggingface.co https://*.hf.space" \
    PRELOAD_REPO_URL=https://github.com/pallets/flask
EXPOSE 7860
CMD ["sh", "-c", "uvicorn server:app --host 0.0.0.0 --port ${PORT:-7860} --proxy-headers --forwarded-allow-ips='*'"]
DOCKER
ls -la "$OUT"

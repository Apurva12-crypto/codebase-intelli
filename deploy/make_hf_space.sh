#!/usr/bin/env bash
# Builds ./hf-space/ ready to push to a free Hugging Face Space (Docker SDK).
#   1. Create a Space at https://huggingface.co/new-space  (SDK: Docker, hardware: CPU basic, free)
#   2. ./deploy/make_hf_space.sh
#   3. cd hf-space && git init && git remote add space https://huggingface.co/spaces/<you>/codebase-intelli \
#        && git add -A && git commit -m "deploy" && git push space HEAD:main
set -euo pipefail
OUT=hf-space; rm -rf "$OUT"; mkdir "$OUT"
git ls-files -z | grep -zv '^\(tests\|docs\|deploy\|\.github\)/' | xargs -0 -I{} cp --parents {} "$OUT"/
cat > "$OUT/README.md" <<'YAML'
---
title: Codebase Intelli
emoji: 🔎
colorFrom: green
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
license: mit
short_description: Ask any Python repo how it works. Cited answers.
---
Ask a codebase how it works and get answers with file and line citations. Bring your own Anthropic API key.
Source: https://github.com/Apurva12-crypto/codebase-intelli
YAML
echo "Built $OUT/. Add env PRELOAD_REPO_URL=https://github.com/pallets/flask as a Space variable if you want a demo repo."

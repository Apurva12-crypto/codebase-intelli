# Codebase Intelli

Ask a codebase how it works and get an answer you can check. An agent parses a repo with
tree-sitter, searches it, follows the call graph, reads the real code with tool calls, and
cites **file and line for every claim**. Click a citation in the web UI to read that code.

## Try it in 60 seconds

```bash
docker run -p 7860:7860 $(docker build -q .)        # or: pip install -r requirements.txt && uvicorn server:app --port 7860
```

Open http://localhost:7860, click **Add API key**, paste your Anthropic key, and ask a question. The demo repo
(Flask) is indexed for you; paste any public Python repo (`owner/repo`) to index another one.

The key is **bring-your-own**: it lives in your browser and is sent with each question, never stored or logged by
the server. Running locally with `ALLOW_SERVER_KEY=1` and `ANTHROPIC_API_KEY` in `.env` skips the dialog.

## Deploy it free

| Service | Cost | How |
|---|---|---|
| **Render** (recommended) | free web service, sleeps after 15 min idle | push this repo to GitHub, then open `https://render.com/deploy?repo=<your repo url>`. `render.yaml` does the rest |
| **Hugging Face Spaces** | free CPU Space, no card | create a *Docker* Space, run `deploy/make_hf_space.sh`, push the `hf-space/` folder |
| Anything with Docker | varies | `docker build -t codebase-intelli . && docker run -p 7860:7860 codebase-intelli` |

Free tiers sleep when idle, so the first request after a break takes about 30 seconds (the demo repo is re-indexed).
The app uses roughly 240 MB of RAM with four repos indexed, which fits a 512 MB instance.

**Safe to expose publicly:** repos are cloned with symlinks off, size-capped, rate-limited per IP, and every visitor
gets a private session. See [docs/security-audit.md](docs/security-audit.md) for the audit, reproductions and tests.
Set `CORS_ORIGINS` only if another site must call the API.

## Run from source / CLI

```bash
pip install -r requirements.txt
cp .env.example .env                              # optional: server key for local use
uvicorn server:app --port 7860                    # http://localhost:7860

python indexer.py /path/to/repo                   # CLI
REPO_PATH=/path/to/repo python main.py "how does authentication work?"
```

## How it works

| Step | File | What it does |
|---|---|---|
| Parse | `chunker.py` | tree-sitter splits Python into functions, classes and methods (repo-relative paths, docstrings, calls) |
| Index | `indexer.py` | identifier-aware TF-IDF (`dispatch_request` also matches "dispatch request"), plus a bidirectional call graph |
| Retrieve | `query.py` | cosine score + name-match boost, tests down-ranked; callers/callees with tolerant name resolution; regex grep |
| Reason | `agent.py` | Claude tool-use loop; streams events; the last turn disables tools so it always returns an answer |
| Serve | `server.py` | FastAPI: SSE streaming for indexing and questions, source viewer (path-safe), call-graph endpoint, rate limits |
| UI | `static/` | single-page app, no build step. marked, DOMPurify, highlight.js, Cytoscape.js are vendored |

## API

- `POST /api/index/stream` `{github_url}` (SSE) clone, parse, index; returns your private session
- `POST /api/ask/stream` `{session_id, question}` (SSE, header `X-Anthropic-Key`) agent events: `text`, `tool_call`, `tool_result`, `done`
- `GET /api/sessions/{id}/source?file=&start=&end=` code viewer
- `GET /api/sessions/{id}/graph?name=&depth=` call-graph neighbourhood
- `GET /api/sessions/{id}/overview` stats; `GET /api/config`

## Config (environment)

`ALLOW_SERVER_KEY` (0), `ANTHROPIC_API_KEY` (only used if the previous is 1), `SERVER_KEY_DAILY_LIMIT` (10/IP),
`ANTHROPIC_MODEL`, `MAX_TURNS` (14), `PRELOAD_REPO_URL`, `MAX_REPOS` (6), `MAX_REPO_MB` (60), `MAX_SESSIONS`,
`MAX_QUESTIONS_PER_SESSION`, `ASK_PER_MINUTE`, `INDEX_PER_MINUTE`, `SESSION_TTL_SECONDS`, `TRUST_PROXY` (1 behind
Render/HF/nginx), `CORS_ORIGINS`.

## Tests

```bash
pip install pytest && pytest -q
```

## Limits

Python only. The call graph links by short name, so very common names (`get`, `items`, ...) are
skipped rather than guessed. Retrieval is lexical (TF-IDF), which is why the agent runs several
searches; swapping in embeddings would slot into `semantic_search` without touching the rest.

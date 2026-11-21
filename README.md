# Codebase Intelli

Ask a codebase how it works and get an answer you can check. An agent parses a repo with
tree-sitter, searches it, follows the call graph, reads the real code with tool calls, and
cites **file and line for every claim**. Click a citation in the web UI to read that code.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env            # add your ANTHROPIC_API_KEY
uvicorn server:app --port 8000  # open http://localhost:8000
```

Set `PRELOAD_REPO_URL=https://github.com/pallets/flask` in `.env` and the UI opens with that repo
already indexed. Or paste any public Python repo (`owner/repo`) into the sidebar.

CLI:

```bash
python indexer.py /path/to/repo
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

- `POST /api/index/stream` `{github_url}` (SSE) clone, parse, index
- `POST /api/ask/stream` `{session_id, question}` (SSE) agent events: `text`, `tool_call`, `tool_result`, `done`
- `GET /api/sessions/{id}/source?file=&start=&end=` code viewer
- `GET /api/sessions/{id}/graph?name=&depth=` call-graph neighbourhood
- `GET /api/sessions/{id}/overview` stats; `GET /api/config`; the original `POST /index` and `POST /ask` still work

## Config

`ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` (default `claude-sonnet-4-6`), `MAX_TURNS` (14),
`PRELOAD_REPO_URL`, `MAX_SESSIONS`, `MAX_QUESTIONS_PER_SESSION`, `RATE_LIMIT_MAX_REQUESTS`,
`MAX_REPO_MB`, `CORS_ORIGINS` (set this before exposing publicly; it defaults to `*`).

## Tests

```bash
pip install pytest && pytest -q
```

## Limits

Python only. The call graph links by short name, so very common names (`get`, `items`, ...) are
skipped rather than guessed. Retrieval is lexical (TF-IDF), which is why the agent runs several
searches; swapping in embeddings would slot into `semantic_search` without touching the rest.

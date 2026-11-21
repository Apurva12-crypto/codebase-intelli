"""
server.py: hosted codebase-intelli. API + the web UI (static/).

  GET  /                          the web app
  GET  /api/config                model, preload info, key present?
  POST /api/index/stream   (SSE)  {"github_url"} clone -> chunk -> index -> ready
  GET  /api/sessions              indexed repos
  GET  /api/sessions/{id}/overview  stats for the sidebar
  POST /api/ask/stream     (SSE)  {"session_id","question"} streams the agent run
  GET  /api/sessions/{id}/source?file=&start=&end=   code viewer (path-safe)
  GET  /api/sessions/{id}/graph?name=&depth=         call-graph neighbourhood
  POST /index, POST /ask          original non-streaming endpoints (kept)

Run:  uvicorn server:app --port 8000      Needs ANTHROPIC_API_KEY in .env
"""

import os
import re
import json
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from collections import Counter

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import agent
import indexer
import query

from contextlib import asynccontextmanager


@asynccontextmanager
async def lifespan(_app):
    preload()
    yield


app = FastAPI(title="codebase-intelli", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=os.environ.get("CORS_ORIGINS", "*").split(","),
                   allow_methods=["*"], allow_headers=["*"])

# ---- cost / abuse controls (this calls the Anthropic API on your key and clones repos) ----
MAX_SESSIONS = int(os.environ.get("MAX_SESSIONS", "30"))
MAX_QUESTIONS_PER_SESSION = int(os.environ.get("MAX_QUESTIONS_PER_SESSION", "40"))
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_REQUESTS = int(os.environ.get("RATE_LIMIT_MAX_REQUESTS", "20"))
MAX_REPO_MB = int(os.environ.get("MAX_REPO_MB", "200"))
PRELOAD_ID = "preload"

WORKDIR = os.path.join(tempfile.gettempdir(), "codebase_intelli_sessions")
os.makedirs(WORKDIR, exist_ok=True)
SESSIONS = {}
PRELOAD_ERROR = {"message": None}
_lock = threading.Lock()
_rate_log = {}
GITHUB_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


def _client_ip(request: Request):
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


def _check_rate_limit(request: Request):
    ip, now = _client_ip(request), time.time()
    hits = _rate_log.setdefault(ip, [])
    hits[:] = [t for t in hits if now - t < RATE_LIMIT_WINDOW_SECONDS]
    if len(hits) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(429, "Rate limit exceeded. Please wait a minute and try again.")
    hits.append(now)


def _normalize_url(text):
    m = GITHUB_RE.match(text.strip())
    if not m:
        raise HTTPException(400, "Enter a public GitHub repo like https://github.com/owner/repo or owner/repo")
    return f"https://github.com/{m.group(1)}/{m.group(2)}"


def _evict_if_needed():
    with _lock:
        if len(SESSIONS) < MAX_SESSIONS:
            return
        victims = [k for k in SESSIONS if k != PRELOAD_ID]
        if not victims:
            return
        oldest = min(victims, key=lambda k: SESSIONS[k]["created_at"])
        s = SESSIONS.pop(oldest)
    shutil.rmtree(os.path.dirname(s["repo_path"]), ignore_errors=True)


def _dir_mb(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total / 1e6


def _clone(url, dest):
    r = subprocess.run(["git", "clone", "--depth", "1", "--quiet", url, dest],
                       capture_output=True, text=True, timeout=180,
                       env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if r.returncode != 0:
        raise RuntimeError(f"Could not clone: {r.stderr.strip()[:300] or 'repository not found or private'}")
    if _dir_mb(dest) > MAX_REPO_MB:
        raise RuntimeError(f"Repository is larger than {MAX_REPO_MB} MB.")


def _index_events(url, session_id=None):
    """Generator of progress events; registers the session when done."""
    for s in list(SESSIONS.values()):      # reuse an existing index of the same repo
        if s["repo_url"] == url:
            yield {"type": "ready", "session": _public(s)}
            return
    _evict_if_needed()
    sid = session_id or uuid.uuid4().hex[:12]
    base = os.path.join(WORKDIR, sid)
    repo_path = os.path.join(base, "repo")
    index_file, cg_file = os.path.join(base, "index.pkl"), os.path.join(base, "call_graph.json")
    shutil.rmtree(base, ignore_errors=True)   # stale dir from a previous run
    os.makedirs(base, exist_ok=True)
    try:
        yield {"type": "stage", "stage": "clone", "message": f"Cloning {url.split('github.com/')[1]}"}
        _clone(url, repo_path)
        yield {"type": "stage", "stage": "index", "message": "Parsing with tree-sitter, building call graph and index"}
        n = indexer.index_repo(repo_path, index_file=index_file, call_graph_file=cg_file)
        if not n:
            raise RuntimeError("No Python files found to index in this repo.")
    except Exception as e:
        shutil.rmtree(base, ignore_errors=True)
        yield {"type": "error", "message": str(e)}
        return
    s = {"id": sid, "repo_path": repo_path, "index_file": index_file, "call_graph_file": cg_file,
         "num_chunks": n, "created_at": time.time(), "repo_url": url, "question_count": 0, "history": []}
    with _lock:
        SESSIONS[sid] = s
    yield {"type": "ready", "session": _public(s)}


def _public(s):
    return {"id": s["id"], "repo": s["repo_url"].split("github.com/")[1], "url": s["repo_url"],
            "num_chunks": s["num_chunks"], "questions": s["question_count"]}


def _sse(events):
    for ev in events:
        yield f"data: {json.dumps(ev)}\n\n"
    yield "data: {\"type\":\"close\"}\n\n"


def _sse_response(gen):
    return StreamingResponse(_sse(gen), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _session(sid):
    s = SESSIONS.get(sid)
    if not s:
        raise HTTPException(404, "Unknown session. Index a repository first.")
    return s


# ---------- models ----------
class IndexRequest(BaseModel):
    github_url: str


class AskRequest(BaseModel):
    session_id: str
    question: str


# ---------- routes ----------
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")


@app.get("/api/config")
def config():
    return {"model": agent.MODEL, "has_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "preload": _public(SESSIONS[PRELOAD_ID]) if PRELOAD_ID in SESSIONS else None,
            "preloading": bool(os.environ.get("PRELOAD_REPO_URL")) and PRELOAD_ID not in SESSIONS and not PRELOAD_ERROR["message"],
            "preload_error": PRELOAD_ERROR["message"],
            "max_questions": MAX_QUESTIONS_PER_SESSION}


@app.get("/api/health")
def health():
    return {"status": "ok", "active_sessions": len(SESSIONS)}


@app.post("/api/index/stream")
def index_stream(req: IndexRequest, request: Request):
    _check_rate_limit(request)
    return _sse_response(_index_events(_normalize_url(req.github_url)))


@app.get("/api/sessions")
def sessions():
    return [_public(s) for s in sorted(SESSIONS.values(), key=lambda s: s["created_at"])]


@app.get("/api/sessions/{sid}/overview")
def overview(sid: str):
    s = _session(sid)
    chunks = query._load_index(s["index_file"])["chunks"]
    src_chunks = [c for c in chunks if not query._is_test(c["file"])]
    files = Counter(c["file"] for c in src_chunks)
    file_of = {c["name"]: c["file"] for c in chunks}
    kinds = Counter(c["type"] for c in chunks)
    cg = query._load_call_graph(s["call_graph_file"])
    counts = {n: len([x for x in cs if not query._is_test(file_of.get(x, ""))]) for n, cs in cg["called_by"].items()
              if not query._is_test(file_of.get(n, "")) and not n.split(".")[-1].startswith("__")}
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:6]
    return {**_public(s), "files": len(files), "kinds": dict(kinds),
            "top_files": [{"file": f, "chunks": n} for f, n in files.most_common(6)],
            "most_called": [{"name": n, "callers": c} for n, c in top]}


@app.post("/api/ask/stream")
def ask_stream(req: AskRequest, request: Request):
    _check_rate_limit(request)
    s = _session(req.session_id)
    q = req.question.strip()
    if not q:
        raise HTTPException(400, "Ask a question.")
    if len(q) > 1500:
        raise HTTPException(400, "Question is too long (max 1500 characters).")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise HTTPException(500, "Server has no ANTHROPIC_API_KEY configured.")
    s["question_count"] += 1
    if s["question_count"] > MAX_QUESTIONS_PER_SESSION:
        raise HTTPException(429, f"This session reached its {MAX_QUESTIONS_PER_SESSION}-question limit.")

    def gen():
        t0 = time.time()
        for ev in agent.run_agent_stream(q, s, history=s["history"][-6:]):
            if ev["type"] == "done":
                s["history"] += [{"role": "user", "content": q}, {"role": "assistant", "content": ev["answer"]}]
                ev = {**ev, "seconds": round(time.time() - t0, 1)}
            yield ev
    return _sse_response(gen())


@app.get("/api/sessions/{sid}/source")
def source(sid: str, file: str, start: int = 1, end: int = 0, context: int = 12):
    s = _session(sid)
    root = os.path.realpath(s["repo_path"])
    full = os.path.realpath(os.path.join(root, file))
    if not full.startswith(root + os.sep) or not os.path.isfile(full):
        raise HTTPException(404, "File not found in this repo.")
    with open(full, "r", errors="replace") as f:
        lines = f.read().split("\n")
    end = end or start
    lo, hi = max(1, start - context), min(len(lines), end + context)
    return {"file": file, "start": start, "end": end, "first_line": lo, "total_lines": len(lines),
            "code": "\n".join(lines[lo - 1:hi])}


@app.get("/api/sessions/{sid}/graph")
def graph(sid: str, name: str, depth: int = 1):
    s = _session(sid)
    g = query.graph_around(name, s["call_graph_file"], s["index_file"], depth=max(1, min(depth, 2)))
    if not g["nodes"]:
        raise HTTPException(404, f"No function named '{name}' in the index.")
    return g


# ---------- original endpoints (kept for compatibility) ----------
@app.post("/index")
def index_legacy(req: IndexRequest, request: Request):
    _check_rate_limit(request)
    last = None
    for ev in _index_events(_normalize_url(req.github_url)):
        last = ev
    if last["type"] == "error":
        raise HTTPException(400, last["message"])
    s = last["session"]
    return {"session_id": s["id"], "num_chunks": s["num_chunks"], "repo": s["url"]}


@app.post("/ask")
def ask_legacy(req: AskRequest, request: Request):
    _check_rate_limit(request)
    s = _session(req.session_id)
    try:
        answer, calls = agent.run_agent(req.question, s)
    except RuntimeError as e:
        raise HTTPException(502, str(e))
    return {"answer": answer, "tool_calls": calls}


@app.delete("/session/{sid}")
def delete_session(sid: str):
    s = SESSIONS.pop(sid, None)
    if s:
        shutil.rmtree(os.path.dirname(s["repo_path"]), ignore_errors=True)
    return {"deleted": bool(s)}


# ---------- preload + static ----------
def preload():
    url = os.environ.get("PRELOAD_REPO_URL")
    if not url:
        return
    def work():
        for ev in _index_events(_normalize_url(url), session_id=PRELOAD_ID):
            if ev["type"] == "error":
                PRELOAD_ERROR["message"] = ev["message"]
                print("preload failed:", ev["message"], flush=True)
    threading.Thread(target=work, daemon=True).start()


@app.get("/")
def home():
    return FileResponse(os.path.join(STATIC, "index.html"))


app.mount("/static", StaticFiles(directory=STATIC), name="static")

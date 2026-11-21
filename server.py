"""
server.py: hosted codebase-intelli. API + the web UI (static/).

Security model (see docs/security-audit.md):
  * Bring-your-own-key: the user's Anthropic key arrives per request in X-Anthropic-Key, is used for that
    request only, and is never stored or logged. A server key is used only if ALLOW_SERVER_KEY=1, with a
    small per-IP daily cap.
  * Repos are cloned with symlinks disabled and indexed without following links.
  * Index data is shared per repo URL, but every user gets a private session (private chat history).

  GET  /                              the web app
  GET  /api/config                    model, demo repo, key policy
  POST /api/index/stream       (SSE)  {"github_url"} clone -> chunk -> index -> {"ready": session}
  GET  /api/sessions?ids=a,b          which of YOUR session ids still exist
  GET  /api/sessions/{id}/overview | /source?file=&start=&end= | /graph?name=&depth=
  POST /api/ask/stream         (SSE)  {"session_id","question"}  header X-Anthropic-Key
  DELETE /api/sessions/{id}
  GET  /api/health

Run:  uvicorn server:app --port 8000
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
import urllib.request
from collections import Counter
from contextlib import asynccontextmanager

from dotenv import load_dotenv
load_dotenv()

import anthropic
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import agent
import indexer
import query

# ---------------- config (all overridable by env) ----------------
def _int(name, default):
    return int(os.environ.get(name, default))

MAX_REPOS = _int("MAX_REPOS", 6)
MAX_SESSIONS = _int("MAX_SESSIONS", 200)
MAX_QUESTIONS_PER_SESSION = _int("MAX_QUESTIONS_PER_SESSION", 40)
MAX_REPO_MB = _int("MAX_REPO_MB", 60)
SESSION_TTL = _int("SESSION_TTL_SECONDS", 2 * 3600)
REPO_TTL = _int("REPO_TTL_SECONDS", 30 * 60)
ASK_PER_MIN = _int("ASK_PER_MINUTE", 10)
INDEX_PER_MIN = _int("INDEX_PER_MINUTE", 6)
MAX_CONCURRENT_ASKS_PER_IP = _int("MAX_CONCURRENT_ASKS_PER_IP", 2)
ALLOW_SERVER_KEY = os.environ.get("ALLOW_SERVER_KEY", "0") == "1"
SERVER_KEY_DAILY_LIMIT = _int("SERVER_KEY_DAILY_LIMIT", 10)
TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"   # set to 1 behind Render / HF / nginx
PRELOAD_URL = os.environ.get("PRELOAD_REPO_URL", "").strip()
FRAME_ANCESTORS = os.environ.get("FRAME_ANCESTORS", "").strip()   # e.g. "https://huggingface.co https://*.hf.space"
CORS_ORIGINS = [o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()]

WORKDIR = os.path.join(tempfile.gettempdir(), "codebase_intelli_sessions")
os.makedirs(WORKDIR, mode=0o700, exist_ok=True)
GITHUB_RE = re.compile(r"^(?:https?://github\.com/)?([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")
KEY_RE = re.compile(r"^sk-ant-[\w-]{20,300}$")

REPOS = {}       # url -> {url, dir, repo_path, index_file, call_graph_file, num_chunks, created_at, last_used}
SESSIONS = {}    # sid -> {id, repo_url, created_at, last_used, question_count, history}
PRELOAD = {"error": None}
_lock = threading.RLock()
_hits = {}       # (bucket, ip) -> [timestamps]
_active = Counter()
_server_key_use = {}   # ip -> (day, count)


@asynccontextmanager
async def lifespan(_app):
    preload()
    threading.Thread(target=_janitor, daemon=True).start()
    yield


app = FastAPI(title="codebase-intelli", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
if CORS_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST", "DELETE"],
                       allow_headers=["Content-Type", "X-Anthropic-Key"])

CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       f"connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors {FRAME_ANCESTORS or chr(39) + 'none' + chr(39)}; form-action 'self'")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    if not FRAME_ANCESTORS:
        resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ---------------- abuse controls ----------------
def _client_ip(request: Request):
    if TRUST_PROXY:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:  # the proxy appends the real client last; anything before it is client-controlled
            return fwd.split(",")[-1].strip()
    return request.client.host if request.client else "?"


def _rate_limit(bucket, limit, request):
    ip, now = _client_ip(request), time.time()
    with _lock:
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 120]:
                _hits.pop(k, None)
        hits = _hits.setdefault((bucket, ip), [])
        hits[:] = [t for t in hits if now - t < 60]
        if len(hits) >= limit:
            raise HTTPException(429, "Rate limit exceeded. Please wait a minute and try again.")
        hits.append(now)
    return ip


def _api_key(request: Request, ip: str):
    k = request.headers.get("x-anthropic-key", "").strip()
    if k:
        if not KEY_RE.match(k):
            raise HTTPException(400, "That doesn't look like an Anthropic API key (it should start with sk-ant-).")
        return k
    server_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if ALLOW_SERVER_KEY and server_key:
        day = time.strftime("%Y-%m-%d")
        with _lock:
            d, n = _server_key_use.get(ip, (day, 0))
            n = 0 if d != day else n
            if n >= SERVER_KEY_DAILY_LIMIT:
                raise HTTPException(429, f"Free demo limit reached ({SERVER_KEY_DAILY_LIMIT} questions/day). Add your own Anthropic key to continue.")
            _server_key_use[ip] = (day, n + 1)
        return server_key
    raise HTTPException(401, "Add your Anthropic API key to ask questions. It stays in your browser.")


# ---------------- repos & sessions ----------------
def _normalize_url(text):
    m = GITHUB_RE.match((text or "").strip())
    if not m:
        raise HTTPException(400, "Enter a public GitHub repo like https://github.com/owner/repo or owner/repo")
    return f"https://github.com/{m.group(1)}/{m.group(2)}"


def _github_size_mb(url):
    """Ask GitHub how big the repo is BEFORE cloning. Best effort: None if the API is unavailable."""
    try:
        owner_repo = url.split("github.com/")[1]
        req = urllib.request.Request(f"https://api.github.com/repos/{owner_repo}", headers={"User-Agent": "codebase-intelli"})
        with urllib.request.urlopen(req, timeout=6) as r:
            return json.load(r).get("size", 0) / 1024
    except Exception:
        return None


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
    mb = _github_size_mb(url)
    if mb is not None and mb > MAX_REPO_MB * 3:       # GitHub's number is the packed size, so allow headroom
        raise RuntimeError(f"Repository is about {mb:.0f} MB; this instance indexes repos up to {MAX_REPO_MB} MB of source.")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": tempfile.gettempdir(), "GIT_TERMINAL_PROMPT": "0",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "https"}
    r = subprocess.run(["git", "-c", "core.symlinks=false", "-c", "core.hooksPath=/dev/null", "clone", "--depth", "1",
                        "--no-tags", "--single-branch", "--no-recurse-submodules", "--quiet", url, dest],
                       capture_output=True, text=True, timeout=150, env=env)
    if r.returncode != 0:
        raise RuntimeError(f"Could not clone: {r.stderr.strip()[:300] or 'repository not found or private'}")
    if _dir_mb(dest) > MAX_REPO_MB:
        raise RuntimeError(f"Repository is larger than {MAX_REPO_MB} MB.")
    for cur, dirs, files in os.walk(dest):          # belt and braces: remove any symlink that slipped through
        for n in dirs + files:
            p = os.path.join(cur, n)
            if os.path.islink(p):
                os.unlink(p)


def _rm_repo(repo):
    shutil.rmtree(repo["dir"], ignore_errors=True)


def _evict_repos_if_needed():
    with _lock:
        while len(REPOS) >= MAX_REPOS:
            victims = [u for u in REPOS if u != PRELOAD_URL] or list(REPOS)
            oldest = min(victims, key=lambda u: REPOS[u]["last_used"])
            repo = REPOS.pop(oldest)
            for sid in [s for s, v in SESSIONS.items() if v["repo_url"] == oldest]:
                SESSIONS.pop(sid, None)
            _rm_repo(repo)


def _janitor():
    while True:
        time.sleep(300)
        now = time.time()
        with _lock:
            for sid in [s for s, v in SESSIONS.items() if now - v["last_used"] > SESSION_TTL]:
                SESSIONS.pop(sid, None)
            in_use = {v["repo_url"] for v in SESSIONS.values()}
            for url in [u for u, r in REPOS.items() if u != PRELOAD_URL and u not in in_use and now - r["last_used"] > REPO_TTL]:
                _rm_repo(REPOS.pop(url))


def _new_session(url):
    now = time.time()
    with _lock:
        if len(SESSIONS) >= MAX_SESSIONS:
            oldest = min(SESSIONS, key=lambda k: SESSIONS[k]["last_used"])
            SESSIONS.pop(oldest, None)
        sid = uuid.uuid4().hex
        SESSIONS[sid] = {"id": sid, "repo_url": url, "created_at": now, "last_used": now, "question_count": 0, "history": []}
        REPOS[url]["last_used"] = now
        return SESSIONS[sid]


def _public(s):
    r = REPOS[s["repo_url"]]
    return {"id": s["id"], "repo": s["repo_url"].split("github.com/")[1], "url": s["repo_url"],
            "num_chunks": r["num_chunks"], "questions": s["question_count"]}


def _index_events(url):
    with _lock:
        cached = REPOS.get(url)
    if cached:
        yield {"type": "ready", "session": _public(_new_session(url))}
        return
    base = os.path.join(WORKDIR, uuid.uuid4().hex)
    repo_path, index_file, cg_file = os.path.join(base, "repo"), os.path.join(base, "index.pkl"), os.path.join(base, "call_graph.json")
    os.makedirs(base, mode=0o700, exist_ok=True)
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
    _evict_repos_if_needed()
    with _lock:
        if url in REPOS:                            # another request finished first
            shutil.rmtree(base, ignore_errors=True)
        else:
            REPOS[url] = {"url": url, "dir": base, "repo_path": repo_path, "index_file": index_file,
                          "call_graph_file": cg_file, "num_chunks": n, "created_at": time.time(), "last_used": time.time()}
    yield {"type": "ready", "session": _public(_new_session(url))}


def _sse(events):
    try:
        for ev in events:
            yield f"data: {json.dumps(ev)}\n\n"
    finally:
        yield 'data: {"type":"close"}\n\n'


def _sse_response(gen):
    return StreamingResponse(_sse(gen), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _session(sid):
    with _lock:
        s = SESSIONS.get(sid)
        if not s or s["repo_url"] not in REPOS:
            raise HTTPException(404, "Unknown session. Index a repository first.")
        s["last_used"] = REPOS[s["repo_url"]]["last_used"] = time.time()
        return s


def _repo(sid):
    return REPOS[_session(sid)["repo_url"]]


# ---------------- models ----------------
class IndexRequest(BaseModel):
    github_url: str


class AskRequest(BaseModel):
    session_id: str
    question: str


# ---------------- routes ----------------
HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "static")


@app.get("/api/config")
def config():
    demo = None
    if PRELOAD_URL:
        r = REPOS.get(PRELOAD_URL)
        demo = {"url": PRELOAD_URL, "repo": PRELOAD_URL.split("github.com/")[1], "ready": bool(r), "num_chunks": r["num_chunks"] if r else None,
                "error": PRELOAD["error"]}
    return {"model": agent.MODEL, "demo": demo, "server_key": ALLOW_SERVER_KEY and bool(os.environ.get("ANTHROPIC_API_KEY")),
            "server_key_daily_limit": SERVER_KEY_DAILY_LIMIT, "max_questions": MAX_QUESTIONS_PER_SESSION, "max_repo_mb": MAX_REPO_MB}


@app.get("/api/health")
def health():
    return {"status": "ok", "repos": len(REPOS), "sessions": len(SESSIONS)}


@app.post("/api/index/stream")
def index_stream(req: IndexRequest, request: Request):
    _rate_limit("index", INDEX_PER_MIN, request)
    return _sse_response(_index_events(_normalize_url(req.github_url)))


@app.get("/api/sessions")
def sessions(ids: str = ""):
    out = []
    for sid in [i for i in ids.split(",") if i][:20]:
        s = SESSIONS.get(sid)
        if s and s["repo_url"] in REPOS:
            out.append(_public(s))
    return out


@app.get("/api/sessions/{sid}/overview")
def overview(sid: str):
    s, r = _session(sid), _repo(sid)
    chunks = query._load_index(r["index_file"])["chunks"]
    src = [c for c in chunks if not query._is_test(c["file"])]
    files = Counter(c["file"] for c in src)
    kinds = Counter(c["type"] for c in chunks)
    cg = query._load_call_graph(r["call_graph_file"])
    file_of = {c["name"]: c["file"] for c in chunks}
    counts = {n: len([x for x in cs if not query._is_test(file_of.get(x, ""))]) for n, cs in cg["called_by"].items()
              if not query._is_test(file_of.get(n, "")) and not n.split(".")[-1].startswith("__")}
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:6]
    return {**_public(s), "files": len(files), "kinds": dict(kinds),
            "top_files": [{"file": f, "chunks": n} for f, n in files.most_common(6)],
            "most_called": [{"name": n, "callers": c} for n, c in top]}


@app.post("/api/ask/stream")
def ask_stream(req: AskRequest, request: Request):
    ip = _rate_limit("ask", ASK_PER_MIN, request)
    s = _session(req.session_id)
    q = req.question.strip()
    if not q:
        raise HTTPException(400, "Ask a question.")
    if len(q) > 1500:
        raise HTTPException(400, "Question is too long (max 1500 characters).")
    key = _api_key(request, ip)
    with _lock:
        if _active[ip] >= MAX_CONCURRENT_ASKS_PER_IP:
            raise HTTPException(429, "Too many questions running at once. Wait for one to finish.")
        if s["question_count"] >= MAX_QUESTIONS_PER_SESSION:
            raise HTTPException(429, f"This session reached its {MAX_QUESTIONS_PER_SESSION}-question limit. Re-index to start a new one.")
        s["question_count"] += 1
        _active[ip] += 1
    repo = REPOS[s["repo_url"]]

    def gen():
        t0 = time.time()
        try:
            for ev in agent.run_agent_stream(q, repo, history=s["history"][-6:], api_key=key):
                if ev["type"] == "done":
                    s["history"] += [{"role": "user", "content": q}, {"role": "assistant", "content": ev["answer"]}]
                    ev = {**ev, "seconds": round(time.time() - t0, 1)}
                yield ev
        except Exception:                           # never leak internals (or the key) to the client
            yield {"type": "error", "message": "Something went wrong while answering. Please try again."}
        finally:
            with _lock:
                _active[ip] -= 1
    return _sse_response(gen())


@app.get("/api/sessions/{sid}/source")
def source(sid: str, file: str, start: int = 1, end: int = 0, context: int = 12):
    r = _repo(sid)
    root = os.path.realpath(r["repo_path"])
    full = os.path.realpath(os.path.join(root, file))
    if not full.startswith(root + os.sep) or not os.path.isfile(full) or os.path.islink(os.path.join(root, file)):
        raise HTTPException(404, "File not found in this repo.")
    with open(full, "r", errors="replace") as f:
        lines = f.read().split("\n")
    start = max(1, start); end = max(start, end or start); context = max(0, min(context, 60))
    lo, hi = max(1, start - context), min(len(lines), end + context)
    return {"file": file, "start": start, "end": end, "first_line": lo, "total_lines": len(lines), "code": "\n".join(lines[lo - 1:hi][:800])}


@app.get("/api/sessions/{sid}/graph")
def graph(sid: str, name: str, depth: int = 1):
    r = _repo(sid)
    g = query.graph_around(name, r["call_graph_file"], r["index_file"], depth=max(1, min(depth, 2)))
    if not g["nodes"]:
        raise HTTPException(404, f"No function named '{name}' in the index.")
    return g


@app.delete("/api/sessions/{sid}")
def delete_session(sid: str):
    with _lock:
        return {"deleted": bool(SESSIONS.pop(sid, None))}


# ---------------- preload + static ----------------
def preload():
    if not PRELOAD_URL:
        return
    def work():
        for ev in _index_events(_normalize_url(PRELOAD_URL)):
            if ev["type"] == "error":
                PRELOAD["error"] = ev["message"]
                print("preload failed:", ev["message"], flush=True)
    threading.Thread(target=work, daemon=True).start()


@app.get("/")
def home():
    return FileResponse(os.path.join(STATIC, "index.html"), headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")

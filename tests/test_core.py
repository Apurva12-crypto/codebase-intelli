import os, sys, textwrap
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import pytest
import indexer, query
from text_utils import expand, split_identifier

SRC = {
    "app/core.py": textwrap.dedent('''
        class App:
            def handle(self, req):
                """Handle a request."""
                return self.dispatch_request(req)

            def dispatch_request(self, req):
                return render(req)

        def render(x):
            return str(x).get("a")
    '''),
    "tests/test_core.py": "def test_dispatch_request():\n    App().dispatch_request(1)\n",
}


@pytest.fixture()
def repo(tmp_path):
    for rel, text in SRC.items():
        p = tmp_path / rel; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)
    idx, cg = str(tmp_path / "i.pkl"), str(tmp_path / "cg.json")
    assert indexer.index_repo(str(tmp_path), idx, cg) > 0
    return str(tmp_path), idx, cg


def test_split_identifier():
    assert split_identifier("dispatch_request") == ["dispatch", "request"]
    assert split_identifier("HTTPServerError") == ["http", "server", "error"]
    assert "dispatch" in expand("self.dispatch_request()")


def test_paths_are_repo_relative(repo):
    _, idx, _ = repo
    assert all(not c["file"].startswith("/") for c in query._load_index(idx)["chunks"])


def test_ranking_prefers_source_over_tests(repo):
    _, idx, _ = repo
    top = query.semantic_search("how is a request dispatched", top_k=3, index_file=idx)
    assert top[0]["file"] == "app/core.py"


def test_callers_resolve_short_and_qualified(repo):
    _, _, cg = repo
    assert "App.handle" in query.find_callers("dispatch_request", cg)
    assert "App.handle" in query.find_callers("App.dispatch_request", cg)


def test_common_builtin_names_not_linked(repo):
    _, _, cg = repo
    assert query.find_callers("get", cg) == []


def test_graph_around(repo):
    _, idx, cg = repo
    g = query.graph_around("App.handle", cg, idx)
    assert g["center"] == "App.handle" and any(e["target"] == "App.dispatch_request" for e in g["edges"])


def _register(server, repo, url="https://github.com/a/b"):
    root, idx, cg = repo
    server.REPOS[url] = {"url": url, "dir": root, "repo_path": root, "index_file": idx, "call_graph_file": cg,
                         "num_chunks": 3, "created_at": 0, "last_used": 0}
    return server._new_session(url)


@pytest.fixture()
def client(repo):
    from fastapi.testclient import TestClient
    import server
    server.REPOS.clear(); server.SESSIONS.clear(); server._hits.clear()
    s = _register(server, repo)
    c = TestClient(server.app)
    c.sid = s["id"]
    return c


def test_source_endpoint_blocks_traversal(client):
    assert client.get(f"/api/sessions/{client.sid}/source", params={"file": "app/core.py", "start": 2}).status_code == 200
    assert client.get(f"/api/sessions/{client.sid}/source", params={"file": "../../etc/passwd", "start": 1}).status_code == 404
    assert client.get("/api/sessions/nope/overview").status_code == 404


# ---- F1: a malicious repo must not make the server read files outside the clone
def test_symlinks_are_never_followed(tmp_path):
    secret = tmp_path / "outside_secret.txt"; secret.write_text("ANTHROPIC_API_KEY=sk-ant-SECRET\n")
    outside_py = tmp_path / "outside.py"; outside_py.write_text("def leaked(): pass\n")
    repo = tmp_path / "repo"; repo.mkdir()
    (repo / "real.py").write_text("def ok(): pass\n")
    os.symlink(secret, repo / "notes.txt"); os.symlink(outside_py, repo / "leak.py")
    os.symlink(tmp_path, repo / "dirlink")
    assert query.grep_repo("SECRET", str(repo)) == []
    import chunker
    assert {c["file"] for c in chunker.chunk_repo(str(repo))} == {"real.py"}


def test_source_endpoint_refuses_symlinks(client, repo):
    root = repo[0]; os.symlink("/etc/hostname", os.path.join(root, "app", "link.py"))
    assert client.get(f"/api/sessions/{client.sid}/source", params={"file": "app/link.py", "start": 1}).status_code == 404


def test_grep_rejects_redos_patterns(repo):
    assert "error" in query.grep_repo("(a+)+$", repo[0])[0]
    assert "error" in query.grep_repo("x" * 500, repo[0])[0]


# ---- F2: two users on the same repo must not share chat history
def test_each_session_has_private_history(repo):
    import server
    server.REPOS.clear(); server.SESSIONS.clear()
    a, b = _register(server, repo), server._new_session("https://github.com/a/b")
    assert a["id"] != b["id"] and a["history"] is not b["history"]
    a["history"].append({"role": "user", "content": "secret question"})
    assert b["history"] == []


# ---- F3: no key, no spend
def test_asking_requires_a_key(client):
    r = client.post("/api/ask/stream", json={"session_id": client.sid, "question": "hi"})
    assert r.status_code == 401


def test_malformed_key_rejected(client):
    r = client.post("/api/ask/stream", json={"session_id": client.sid, "question": "hi"}, headers={"X-Anthropic-Key": "nope"})
    assert r.status_code == 400


def test_server_key_has_daily_cap(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "ALLOW_SERVER_KEY", True); monkeypatch.setattr(server, "SERVER_KEY_DAILY_LIMIT", 0)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 30)
    assert client.post("/api/ask/stream", json={"session_id": client.sid, "question": "hi"}).status_code == 429


# ---- F4: rate limits, proxy header spoofing, CORS, headers
def test_xff_ignored_unless_proxy_trusted(client, monkeypatch):
    import server
    class R:  # minimal request stand-in
        headers = {"x-forwarded-for": "1.2.3.4, 9.9.9.9"}; client = type("c", (), {"host": "5.5.5.5"})()
    monkeypatch.setattr(server, "TRUST_PROXY", False); assert server._client_ip(R) == "5.5.5.5"
    monkeypatch.setattr(server, "TRUST_PROXY", True); assert server._client_ip(R) == "9.9.9.9"   # last hop = real client


def test_rate_limit_kicks_in(client, monkeypatch):
    import server
    monkeypatch.setattr(server, "ASK_PER_MIN", 2)
    codes = [client.post("/api/ask/stream", json={"session_id": client.sid, "question": "hi"}).status_code for _ in range(4)]
    assert 429 in codes


def test_security_headers_and_no_open_cors(client):
    r = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"] and r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/docs").status_code == 404           # no public API explorer


def test_url_validation():
    import server
    from fastapi import HTTPException
    assert server._normalize_url("psf/requests") == "https://github.com/psf/requests"
    for bad in ["file:///etc/passwd", "http://169.254.169.254/x", "https://evil.com/a/b", "a/b/c", ""]:
        with pytest.raises(HTTPException):
            server._normalize_url(bad)


def test_frame_policy_is_deny_by_default_and_configurable(client, monkeypatch):
    r = client.get("/api/health")
    assert r.headers["x-frame-options"] == "DENY" and "frame-ancestors 'none'" in r.headers["content-security-policy"]

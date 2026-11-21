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


def test_server_source_endpoint_blocks_traversal(repo, monkeypatch):
    from fastapi.testclient import TestClient
    import server
    root, idx, cg = repo
    server.SESSIONS["t"] = {"id": "t", "repo_path": root, "index_file": idx, "call_graph_file": cg,
                            "num_chunks": 1, "created_at": 0, "repo_url": "https://github.com/a/b", "question_count": 0, "history": []}
    c = TestClient(server.app)
    assert c.get("/api/sessions/t/source", params={"file": "app/core.py", "start": 2}).status_code == 200
    assert c.get("/api/sessions/t/source", params={"file": "../../etc/passwd", "start": 1}).status_code == 404
    assert c.get("/api/sessions/nope/overview").status_code == 404

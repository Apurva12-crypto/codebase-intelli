"""
query.py: hybrid retrieval over an indexed repo.
  semantic_search  TF-IDF cosine + name-match boost (identifier-aware), tests down-ranked
  get_chunk_by_name / find_callers / find_callees  tolerant name resolution
  grep_repo        regex fallback, repo-relative paths
  graph_around     neighbourhood of the call graph, for the UI
Index files are cached in memory (reloaded only if the file changes).
"""

import os
import re
import json
import pickle
from sklearn.metrics.pairwise import cosine_similarity
from text_utils import expand, split_identifier

INDEX_FILE = "index.pkl"
CALL_GRAPH_FILE = "call_graph.json"
_cache = {}
from indexer import COMMON_NAMES as COMMON


def _cached(path, loader):
    mtime = os.path.getmtime(path)
    hit = _cache.get(path)
    if hit and hit[0] == mtime:
        return hit[1]
    with open(path, "rb" if path.endswith(".pkl") else "r") as f:
        obj = loader(f)
    _cache[path] = (mtime, obj)
    return obj


def _load_index(index_file=None):
    # index.pkl is written only by indexer.py into a private (0700) directory and holds plain strings,
    # a vectorizer and a sparse matrix. Never load an index file you did not generate yourself.
    return _cached(index_file or INDEX_FILE, pickle.load)


def _load_call_graph(call_graph_file=None):
    return _cached(call_graph_file or CALL_GRAPH_FILE, json.load)


def _is_test(path):
    p = path.lower()
    return "/tests/" in p or p.startswith("tests/") or "/test_" in p or p.startswith("test_") or p.endswith("_test.py") or "conftest" in p


def semantic_search(query, top_k=5, index_file=None, include_source=True, max_source_chars=1800):
    idx = _load_index(index_file)
    chunks = idx["chunks"]
    top_k = max(1, min(int(top_k or 5), 15))

    qvec = idx["vectorizer"].transform([expand(query)])
    sims = cosine_similarity(qvec, idx["matrix"])[0].copy()

    q_words = set(re.findall(r"[a-z0-9]+", expand(query).lower())) - {"the", "a", "an", "of", "to", "in", "is", "how", "does", "do", "what"}
    for i, c in enumerate(chunks):
        if sims[i] <= 0:
            continue
        name_words = set(split_identifier(c["name"].replace(".", "_")))
        overlap = len(q_words & name_words)
        sims[i] += min(0.06 * overlap, 0.24)          # boost when the NAME matches the question
        if _is_test(c["file"]):
            sims[i] *= 0.5                            # tests rarely answer "how does X work"
        if c["type"] == "class" and len(c["source"]) > 6000:
            sims[i] *= 0.8                            # giant classes match everything

    results = []
    for i in sims.argsort()[::-1][:top_k]:
        if sims[i] <= 0:
            continue
        c = chunks[i]
        r = {k: c[k] for k in ("name", "file", "type", "start_line", "end_line")}
        r["score"] = round(float(sims[i]), 4)
        if include_source:
            r["source"] = c["source"][:max_source_chars]
            r["truncated"] = len(c["source"]) > max_source_chars
        results.append(r)
    return results


def get_chunk_by_name(name, index_file=None):
    idx = _load_index(index_file)
    exact = [c for c in idx["chunks"] if c["name"] == name]
    if exact:
        return exact
    suffix = [c for c in idx["chunks"] if c["name"].endswith("." + name)]
    if suffix:
        return suffix
    lower = name.lower()
    return [c for c in idx["chunks"] if c["name"].lower() == lower or c["name"].lower().endswith("." + lower)]


def _resolve_graph_key(name, table):
    """Accept 'dispatch_request' for 'Flask.dispatch_request' and vice versa."""
    if name in table:
        return [name]
    short = name.split(".")[-1]
    return [k for k in table if k == short or k.endswith("." + short)]


def find_callers(name, call_graph_file=None):
    table = _load_call_graph(call_graph_file)["called_by"]
    out = []
    for k in _resolve_graph_key(name, table):
        for caller in table[k]:
            if caller not in out:
                out.append(caller)
    return out


def find_callees(name, call_graph_file=None):
    table = _load_call_graph(call_graph_file)["calls"]
    out = []
    for k in _resolve_graph_key(name, table):
        for callee in table[k]:
            if callee not in out:
                out.append(callee)
    return out


_NESTED_QUANT = re.compile(r"(\([^)]*[+*][^)]*\)|\[[^\]]*\])[+*{]")


def grep_repo(pattern, repo_path, max_results=20, time_budget=3.0):
    """Regex search over repo files. Never follows symlinks out of the repo; bounded in time and size."""
    import time
    if len(pattern) > 120 or _NESTED_QUANT.search(pattern):
        return [{"error": "pattern too long or too complex; use a simpler regex"}]
    try:
        regex = re.compile(pattern)
    except re.error as e:
        return [{"error": f"invalid regex: {e}"}]
    root = os.path.realpath(repo_path)
    skip = {".git", "venv", "env", "__pycache__", "node_modules", ".venv", "chroma_db"}
    results, deadline = [], time.time() + time_budget
    for cur, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".") and not os.path.islink(os.path.join(cur, d))]
        for fname in sorted(files):
            if time.time() > deadline:
                return results
            fpath = os.path.join(cur, fname)
            try:
                if os.path.islink(fpath) or not os.path.realpath(fpath).startswith(root + os.sep):
                    continue
                if os.path.getsize(fpath) > 1_000_000:
                    continue
                with open(fpath, "r", errors="ignore") as f:
                    for lineno, line in enumerate(f, start=1):
                        if regex.search(line[:2000]):
                            results.append({"file": os.path.relpath(fpath, repo_path).replace(os.sep, "/"),
                                            "line": lineno, "text": line.strip()[:200]})
                            if len(results) >= max_results:
                                return results
            except Exception:
                continue
    return results


def graph_around(name, call_graph_file, index_file, depth=1, max_nodes=28):
    """Nodes/edges within `depth` hops of `name` (callers and callees), for the UI."""
    cg = _load_call_graph(call_graph_file)
    chunks = _load_index(index_file)["chunks"]
    by_name = {c["name"]: c for c in chunks}
    short_to_full = {}
    for c in chunks:
        short_to_full.setdefault(c["name"].split(".")[-1], []).append(c["name"])

    def callees(n):
        out = []
        for s in cg["calls"].get(n, []):
            t = short_to_full.get(s, []) if s not in COMMON else []
            if 0 < len(t) <= 5:
                out.extend(x for x in t if x != n)
        return out

    seeds = [name] if name in by_name else [c["name"] for c in get_chunk_by_name(name, index_file)][:1]
    if not seeds:
        return {"nodes": [], "edges": [], "center": None}
    center = seeds[0]
    nodes, edges, frontier = {center: 0}, set(), [center]
    for d in range(1, depth + 1):
        nxt = []
        for n in frontier:
            for t in callees(n):
                edges.add((n, t))
                if t not in nodes and len(nodes) < max_nodes:
                    nodes[t] = d; nxt.append(t)
            for s in cg["called_by"].get(n, []):
                edges.add((s, n))
                if s not in nodes and len(nodes) < max_nodes:
                    nodes[s] = d; nxt.append(s)
        frontier = nxt
    edges = [(a, b) for a, b in edges if a in nodes and b in nodes]
    return {
        "center": center,
        "nodes": [{"id": n, "dist": d, "file": by_name[n]["file"] if n in by_name else None,
                   "start": by_name[n]["start_line"] if n in by_name else None,
                   "end": by_name[n]["end_line"] if n in by_name else None} for n, d in nodes.items()],
        "edges": [{"source": a, "target": b} for a, b in edges],
    }


if __name__ == "__main__":
    import sys
    q = sys.argv[1] if len(sys.argv) > 1 else "how does a request get dispatched"
    for r in semantic_search(q, top_k=6, include_source=False):
        print(f"[{r['score']:.3f}] {r['type']:8} {r['name']}  {r['file']}:{r['start_line']}")

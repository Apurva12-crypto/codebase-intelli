"""
indexer.py
Chunks a repo, builds a bidirectional call graph and a TF-IDF index.
Fully local: no network calls, no model downloads.
Writes index.pkl (vectorizer + matrix + chunks) and call_graph.json.
"""

import json
import pickle
from sklearn.feature_extraction.text import TfidfVectorizer
from chunker import chunk_repo
from text_utils import expand, split_identifier

INDEX_FILE = "index.pkl"
CALL_GRAPH_FILE = "call_graph.json"
MAX_FANOUT = 5  # a short name matching >5 definitions is too ambiguous to link
# Names that are almost always dict/list/str/stdlib calls, not the repo's own methods:
COMMON_NAMES = {"get", "set", "pop", "items", "keys", "values", "update", "append", "extend", "add", "remove",
                "join", "split", "format", "strip", "replace", "read", "write", "close", "open", "copy", "clear",
                "index", "count", "sort", "insert", "lower", "upper", "encode", "decode", "startswith", "endswith",
                "isinstance", "len", "str", "int", "list", "dict", "tuple", "type", "super", "print", "next",
                "setdefault", "popitem", "fromkeys", "discard", "find", "iter", "getattr", "setattr", "hasattr", "run", "call", "send", "push", "wraps"}


def build_call_graph(chunks):
    """calls[name] = short names it calls; called_by[name] = full names that call it.
    Linking is by short name, so very ambiguous names are skipped to avoid noise."""
    short_to_full = {}
    for c in chunks:
        short_to_full.setdefault(c["name"].split(".")[-1], []).append(c["name"])

    calls_map, called_by = {}, {}
    for c in chunks:
        calls_map.setdefault(c["name"], [])
        for s in c["calls"]:
            if s not in calls_map[c["name"]]:
                calls_map[c["name"]].append(s)
            if s in COMMON_NAMES:
                continue
            targets = short_to_full.get(s, [])
            if 0 < len(targets) <= MAX_FANOUT:
                for t in targets:
                    lst = called_by.setdefault(t, [])
                    if c["name"] not in lst and c["name"] != t:
                        lst.append(c["name"])
    return {"calls": calls_map, "called_by": called_by}


def _document(c):
    name_words = " ".join(split_identifier(c["name"].replace(".", "_")))
    # the name (and its words) appear several times: names are the strongest signal in code
    head = f"{c['name']} {name_words} " * 3
    return expand(f"{head}\n{c['type']} in {c['file']}\n{c.get('doc', '')}\n{c['source']}")


def index_repo(repo_path, index_file=INDEX_FILE, call_graph_file=CALL_GRAPH_FILE):
    chunks = chunk_repo(repo_path)
    if not chunks:
        return 0
    with open(call_graph_file, "w") as f:
        json.dump(build_call_graph(chunks), f)

    vectorizer = TfidfVectorizer(
        max_features=60000, stop_words="english", sublinear_tf=True,
        ngram_range=(1, 2), min_df=1, token_pattern=r"(?u)\b[a-zA-Z_]\w+\b",
    )
    matrix = vectorizer.fit_transform([_document(c) for c in chunks])
    with open(index_file, "wb") as f:
        pickle.dump({"vectorizer": vectorizer, "matrix": matrix, "chunks": chunks}, f)
    return len(chunks)


if __name__ == "__main__":
    import sys
    repo = sys.argv[1] if len(sys.argv) > 1 else "."
    n = index_repo(repo)
    print(f"Indexed {n} chunks from {repo} -> {INDEX_FILE}, {CALL_GRAPH_FILE}")

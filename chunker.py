"""
chunker.py
Walks a Python repo, parses each file with tree-sitter, and extracts
function/class/method-level chunks (not arbitrary text splits).

Each chunk has: file (path RELATIVE to the repo root, so citations are clean),
name, type, start_line, end_line, source, calls (short names called inside).
"""

import os
from tree_sitter import Language, Parser
import tree_sitter_python as tspython

PY_LANGUAGE = Language(tspython.language())
parser = Parser(PY_LANGUAGE)

IGNORE_DIRS = {".git", "venv", "env", "__pycache__", "node_modules", ".venv",
               "chroma_db", ".idea", ".pytest_cache", "site-packages", "build", "dist", ".tox"}
MAX_FILE_BYTES = 400_000   # skip generated / vendored monsters
MAX_FILES = 4000
MAX_CHUNKS = 25000


def _inside(root, path):
    """True only for a regular file that really lives under root (no symlink escapes)."""
    try:
        return (not os.path.islink(path)) and os.path.realpath(path).startswith(os.path.realpath(root) + os.sep)
    except OSError:
        return False


def find_python_files(repo_path):
    py_files = []
    for root, dirs, files in os.walk(repo_path):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith(".")]
        for f in files:
            if f.endswith(".py"):
                p = os.path.join(root, f)
                try:
                    if _inside(repo_path, p) and os.path.getsize(p) <= MAX_FILE_BYTES:
                        py_files.append(p)
                except OSError:
                    pass
            if len(py_files) >= MAX_FILES:
                return py_files
    return py_files


def _text(source_bytes, node):
    return source_bytes[node.start_byte:node.end_byte].decode("utf8", errors="replace")


def _extract_calls(node, source_bytes):
    """Collect names of functions called inside a node (iterative: no recursion limit)."""
    calls = set()
    stack = [node]
    while stack:
        n = stack.pop()
        if n.type == "call":
            fn = n.child_by_field_name("function")
            if fn is not None:
                if fn.type == "identifier":
                    calls.add(_text(source_bytes, fn))
                elif fn.type == "attribute":
                    attr = fn.child_by_field_name("attribute")
                    if attr is not None:
                        calls.add(_text(source_bytes, attr))
        stack.extend(n.children)
    return sorted(calls)


def _docstring(node, source_bytes):
    body = node.child_by_field_name("body")
    if body is not None and body.children:
        first = body.children[0]
        if first.type == "expression_statement" and first.children and first.children[0].type == "string":
            return _text(source_bytes, first.children[0]).strip("\"' \n")[:400]
    return ""


def chunk_file(file_path, rel_path=None):
    """Top-level functions, classes and methods of one file."""
    with open(file_path, "rb") as f:
        source_bytes = f.read()
    rel = rel_path or file_path
    root = parser.parse(source_bytes).root_node
    chunks = []

    def handle(node, parent_class=None):
        if node.type in ("function_definition", "class_definition"):
            name_node = node.child_by_field_name("name")
            name = _text(source_bytes, name_node) if name_node else "anonymous"
            is_func = node.type == "function_definition"
            chunks.append({
                "file": rel,
                "name": f"{parent_class}.{name}" if parent_class else name,
                "type": ("method" if parent_class else "function") if is_func else "class",
                "start_line": node.start_point[0] + 1,
                "end_line": node.end_point[0] + 1,
                "source": _text(source_bytes, node),
                "doc": _docstring(node, source_bytes),
                "calls": _extract_calls(node, source_bytes),
            })
            if not is_func:  # recurse into class bodies for methods
                body = node.child_by_field_name("body")
                if body is not None:
                    for child in body.children:
                        handle(child, parent_class=name)
        else:
            for child in node.children:
                handle(child, parent_class=parent_class)

    handle(root)
    return chunks


def chunk_repo(repo_path):
    all_chunks = []
    for fp in find_python_files(repo_path):
        try:
            all_chunks.extend(chunk_file(fp, os.path.relpath(fp, repo_path).replace(os.sep, "/")))
        except Exception as e:  # keep going on unparsable files
            print(f"  [skip] {fp}: {e}")
        if len(all_chunks) >= MAX_CHUNKS:
            break
    return all_chunks


if __name__ == "__main__":
    import sys
    repo = sys.argv[1] if len(sys.argv) > 1 else "."
    chunks = chunk_repo(repo)
    print(f"Extracted {len(chunks)} chunks from {repo}")
    for c in chunks[:5]:
        print(f"- {c['type']:8} {c['name']}  {c['file']}:{c['start_line']}-{c['end_line']}")

"""Shared identifier-aware text expansion, used at index time AND query time so
`dispatch_request` / `DispatchRequest` / "dispatch request" all match each other."""
import re

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def split_identifier(ident):
    parts = []
    for chunk in ident.split("_"):
        parts.extend(m.group(0).lower() for m in _CAMEL.finditer(chunk))
    return parts


def expand(text):
    """Original text + the sub-words of every identifier in it."""
    extra = []
    for ident in set(_IDENT.findall(text)):
        if "_" in ident or any(c.isupper() for c in ident[1:]):
            extra.extend(split_identifier(ident))
    return text + "\n" + " ".join(extra)

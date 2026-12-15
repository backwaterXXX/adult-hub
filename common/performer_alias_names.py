"""Which spelling a name has now, after the merges that renamed it.

Merging two performers rewrites the cast and registers ``alias -> canonical`` in
``performer_aliases``, but it cannot rewrite the catalogue: the identity keeps the
name the provider gave it. So after a merge two vocabularies exist - the cast says
"Adam Caste", the catalogue still says "Adam Cast" - and code that writes a name
back into a film has to know which one the project settled on.

This module answers that question in one place: follow the alias chain from a name
to the spelling the merges chose. Callers keep their own logic, they only ask for
the current spelling first.
"""

from __future__ import annotations

MAX_CHAIN = 8


def alias_map(conn) -> dict[str, str]:
    """Every stored alias, lowercased, mapped to its canonical spelling."""
    tables = conn.execute(
        "SELECT to_regclass('public.performer_aliases')").fetchone()
    if not tables or tables[0] is None:
        return {}
    mapping: dict[str, str] = {}
    for alias, canonical in conn.execute(
            "SELECT alias, canonical FROM performer_aliases").fetchall():
        key = str(alias or "").strip().lower()
        target = str(canonical or "").strip()
        if key and target:
            mapping[key] = target
    return mapping


def canonical_name(name: str, mapping: dict[str, str]) -> str:
    """Follow the alias chain from ``name``; a loop or a deep chain stops safely."""
    current = str(name or "").strip()
    if not current or not mapping:
        return current
    seen: set[str] = set()
    for _ in range(MAX_CHAIN):
        key = current.lower()
        if key in seen:
            return current
        seen.add(key)
        target = mapping.get(key)
        if not target or target.lower() == key:
            return current
        current = target
    return current


def canonical_names(names, mapping: dict[str, str]) -> list[str]:
    """Resolve several names and keep one spelling of each, preserving order."""
    resolved: list[str] = []
    seen: set[str] = set()
    for name in names:
        value = canonical_name(name, mapping)
        key = value.lower()
        if value and key not in seen:
            seen.add(key)
            resolved.append(value)
    return resolved


def current_name(conn, name: str) -> str:
    """The spelling this name has after the merges; unchanged when it has none."""
    return canonical_name(name, alias_map(conn))

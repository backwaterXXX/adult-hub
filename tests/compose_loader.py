"""YAML loading for Compose documents that use extension tags.

``docker-compose.yml`` relies on Compose-specific YAML tags such as
``!override`` (replace instead of merging when extending a service).
Plain ``yaml.safe_load`` rejects those tags, so tests parsing Compose
documents must go through :func:`load_compose`.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


class ComposeLoader(yaml.SafeLoader):
    """A safe loader that resolves Compose extension tags to their payload."""


def _construct_extension_tag(loader: ComposeLoader, tag_suffix: str, node: yaml.Node) -> Any:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    value = loader.construct_scalar(node)
    return None if value == "" else value


# Every unresolved local tag ("!override", "!reset", ...) resolves to its
# payload; standard YAML tags keep their built-in constructors.
ComposeLoader.add_multi_constructor("!", _construct_extension_tag)


def load_compose(source: Path | str) -> Any:
    """Parse a Compose YAML document from a file path or raw text."""
    text = source.read_text(encoding="utf-8") if isinstance(source, Path) else source
    return yaml.load(text, Loader=ComposeLoader)

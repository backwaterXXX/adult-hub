"""Safe media paths and artwork naming."""

import hashlib
import re
from pathlib import Path


def resolve_media_path(stored_path: str, media_dir: Path) -> Path:
    """Resolve a recorded media path without allowing it outside the library."""
    p = Path(stored_path)
    if stored_path.startswith("/media/adult/"):
        p = Path(stored_path[len("/media/adult/"):])
    elif p.is_absolute():
        p = Path(p.name)
    root = media_dir.resolve()
    lexical = root / p
    if not lexical.is_relative_to(root):
        raise ValueError(f"Unsafe media path: {stored_path}")
    # Check unresolved components first: resolve() dereferences symlinks.
    cursor = root
    for part in lexical.relative_to(root).parts:
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"Symlink media path is not safe: {stored_path}")
    result = lexical.resolve()
    if not result.is_relative_to(root) or result.suffix.lower() != ".jpg":
        raise ValueError(f"Unsafe media path: {stored_path}")
    return result


def stable_media_basename(video_id: str) -> str:
    """A provider-qualified filename independent of mutable video titles."""
    provider, _, raw_id = video_id.partition(":")
    if not provider or not raw_id:
        raise ValueError(f"Invalid video ID: {video_id}")
    readable_id = re.sub(r"[^a-zA-Z0-9_-]", "_", raw_id)[:40]
    digest = hashlib.sha256(video_id.encode("utf-8")).hexdigest()[:12]
    return f"{provider} [{readable_id}-{digest}]"

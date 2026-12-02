"""Persist the catalog audit report the sync worker produces on schedule."""

from __future__ import annotations

import json
import os
from pathlib import Path

from common import db
from common.catalog_audit import build_report

DEFAULT_REPORT_FILE = "/data/cache/catalog-audit.json"


def report_path() -> Path:
    return Path(os.getenv("CATALOG_AUDIT_REPORT_FILE", DEFAULT_REPORT_FILE))


def run_catalog_audit(db_url, *, limit: int = 10, path: Path | None = None) -> dict:
    """Build the report, replace the stored JSON, and return the report.

    The file is written through a temporary sibling so a reader never sees a
    half-written report while the next run is in progress.
    """
    conn = db.connect(db_url)
    try:
        report = build_report(conn, limit)
    finally:
        conn.close()
    target = Path(path) if path is not None else report_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)
    return report

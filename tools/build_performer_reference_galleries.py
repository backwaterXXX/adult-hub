#!/usr/bin/env python3
"""Build bounded SFace galleries from registered StashDB and ThePornDB images.

Usage:
    python3 tools/build_performer_reference_galleries.py --limit 3
    python3 tools/build_performer_reference_galleries.py --limit 3 --apply
    python3 tools/build_performer_reference_galleries.py --limit 50 --order library --apply

--order library leads with the performers credited in the most library videos
and uses the image count only as a tie-break, so a rollout can start with the
best-known casts instead of the best-documented profiles.

Without ``--apply`` the tool downloads and analyzes images but writes nothing to
PostgreSQL. Image bytes stay in memory; logs and JSON output contain no URLs or
embeddings. The migration must already be present in the selected database.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from common import db
from common.performer_reference_images import rank_performer_reference_candidates
from resolver.biometric_faces import BiometricDisabled, FaceExtractor
from sync.performer_reference_gallery import build_performer_reference_gallery


def _load_local_environment() -> None:
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        return
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#") or "=" not in cleaned:
            continue
        key, _, value = cleaned.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=5, help="Maximum profiles per run (1-50)")
    parser.add_argument("--minimum-library-videos", type=int, default=10)
    parser.add_argument("--performer-id", help="Process one eligible StashDB catalog ID")
    parser.add_argument("--refresh", action="store_true", help="Rebuild galleries even when current")
    parser.add_argument("--apply", action="store_true", help="Persist hashes, embeddings, and galleries")
    parser.add_argument("--pause-seconds", type=float, default=0.25)
    parser.add_argument(
        "--order", choices=("images", "library"), default="images",
        help="Queue order: most usable images first, or most library videos first",
    )
    args = parser.parse_args(argv)

    _load_local_environment()
    if os.getenv("ADULT_HUB_BIOMETRIC_ENABLED", "false").strip().lower() != "true":
        print(json.dumps({"ok": False, "error_type": "BiometricDisabled"}, sort_keys=True))
        return 2
    db_url = (os.environ.get("DATABASE_URL") or os.environ.get("HUB_DB_URL") or "dbname=adulthub").strip()
    limit = max(1, min(int(args.limit), 50))
    minimum_videos = max(1, int(args.minimum_library_videos))
    pause_seconds = max(0.0, min(float(args.pause_seconds), 5.0))

    try:
        extractor = FaceExtractor()
        extractor._cv2.setNumThreads(2)
        model_version = str(extractor.model_version)
        conn = db.connect(db_url)
        try:
            tables = conn.execute(
                "SELECT to_regclass('public.performer_reference_images'), "
                "to_regclass('public.performer_reference_galleries'), "
                "to_regclass('public.performer_reference_embeddings')"
            ).fetchone()
            conn.commit()
            if not tables or any(value is None for value in tables):
                raise RuntimeError("reference_gallery_migration_missing")

            pending_model = None if args.refresh else model_version
            candidates = rank_performer_reference_candidates(
                conn,
                minimum_library_videos=minimum_videos,
                limit=10_000 if args.performer_id else limit,
                image_count_mode="source",
                pending_model_version=pending_model,
                order=args.order,
            )
            conn.commit()
            if args.performer_id:
                requested_id = str(args.performer_id).strip()
                candidates = [candidate for candidate in candidates
                              if candidate.performer_id == requested_id]
                candidates = candidates[:1]

            results = []
            with httpx.Client(
                timeout=httpx.Timeout(connect=5.0, read=20.0, write=5.0, pool=5.0),
                follow_redirects=False,
                trust_env=False,
                headers={"User-Agent": "AdultHub-Local-Reference-Builder/1.0"},
            ) as client:
                for candidate in candidates[:limit]:
                    try:
                        result = build_performer_reference_gallery(
                            conn,
                            candidate.performer_id,
                            extractor,
                            client,
                            apply=bool(args.apply),
                            pause_seconds=pause_seconds,
                        )
                    except Exception as exc:  # one unusable profile must not empty the batch
                        conn.rollback()
                        results.append({
                            "performer_id": candidate.performer_id,
                            "state": "failed",
                            "failure_reason": type(exc).__name__,
                        })
                        continue
                    results.append({
                        "performer_id": result.performer_id,
                        "state": result.state,
                        "reference_images": result.reference_images,
                        "unique_images": result.unique_images,
                        "single_face_images": result.single_face_images,
                        "accepted_references": result.accepted_references,
                        "excluded_references": result.excluded_references,
                        "downloaded_bytes": result.downloaded_bytes,
                        "failure_reason": result.failure_reason,
                    })
        finally:
            conn.close()

        print(json.dumps({
            "ok": True,
            "mode": "apply" if args.apply else "dry_run",
            "model_version": model_version,
            "minimum_library_videos": minimum_videos,
            "profiles_considered": len(candidates),
            "results": results,
            "scope": "profile reference gallery only; no scene cast changes",
        }, sort_keys=True))
        return 0
    except BiometricDisabled:
        error_type = "BiometricDisabled"
    except Exception as exc:
        error_type = str(exc) if str(exc).startswith("reference_gallery_") else type(exc).__name__
    print(json.dumps({"ok": False, "error_type": error_type}, sort_keys=True))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

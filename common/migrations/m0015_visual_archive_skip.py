"""Migration 0014: avoid archiving contact-sheet-only maintenance updates."""

from __future__ import annotations

from typing import Any

from common.migrations.base import Migration

FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION public.archive_video_visual_row() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
    BEGIN
      IF TG_OP = 'UPDATE' AND TG_TABLE_NAME = 'video_visual_signatures' THEN
        IF NEW.contact_sheet IS NULL AND OLD.contact_sheet IS NOT NULL
           AND NEW.signature IS NOT DISTINCT FROM OLD.signature
           AND NEW.source_key IS NOT DISTINCT FROM OLD.source_key
           AND NEW.algorithm_version IS NOT DISTINCT FROM OLD.algorithm_version
           AND current_setting('adult_hub.suppress_visual_archive', true) = 'on' THEN
          RETURN NEW;
        END IF;
      END IF;
      IF TG_TABLE_NAME = 'video_visual_signatures' THEN
        INSERT INTO video_visual_history(kind,record,image)
          VALUES ('signature', to_jsonb(OLD) - 'contact_sheet', OLD.contact_sheet);
      ELSE
        INSERT INTO video_visual_history(kind,record,image)
          VALUES ('comparison', to_jsonb(OLD) - 'frame_sheet', OLD.frame_sheet);
      END IF;
      IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
      RETURN NEW;
    END; $$;
"""


def apply(conn: Any, **_kwargs) -> None:
    conn.execute(FUNCTION_SQL)


migration = Migration(
    version=15,
    name="0015_visual_archive_skip",
    description="Skip archive copies for contact-sheet retention updates",
    apply_fn=apply,
)

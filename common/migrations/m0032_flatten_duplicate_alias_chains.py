"""Repoint duplicate alias decisions whose keeper was itself merged away."""

from common.migrations.base import Migration


def apply(conn, **_kwargs):
    # A decision whose keeper later became a loser of another merge keeps
    # pointing at a retired video, and the alias resolution follows a single
    # hop. Walk the chains level by level until every active decision points
    # at a keeper that no other active decision retires. Cycle guards at
    # hide time prevent loops; the bound is belt-and-braces.
    conn.execute("""
        DO $$
        DECLARE
            changed integer;
            rounds integer := 0;
        BEGIN
            LOOP
                rounds := rounds + 1;
                WITH moved AS (
                    UPDATE video_duplicate_decisions d
                    SET keeper_id = d2.keeper_id
                    FROM video_duplicate_decisions d2
                    WHERE d2.loser_id = d.keeper_id
                      AND d2.state = 'active'
                      AND d.state = 'active'
                      AND d.keeper_id <> d2.keeper_id
                    RETURNING 1
                )
                SELECT count(*) INTO changed FROM moved;
                EXIT WHEN changed = 0 OR rounds > 10;
            END LOOP;
        END $$;
    """)


migration = Migration(
    version=32,
    name="0032_flatten_duplicate_alias_chains",
    description="Repoint duplicate decisions away from retired keepers",
    apply_fn=apply,
)

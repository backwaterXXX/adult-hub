"""Read-only PostgreSQL performance snapshot for operator reports."""

from __future__ import annotations

from common import db


def read_db_performance(db_url: str | None, *, limit: int = 20) -> dict:
    """Return connection counts, top statements, and table scan pressure."""
    safe_limit = max(1, min(int(limit), 50))
    if not db_url:
        return {"available": False}
    try:
        conn = db.connect(db_url)
    except Exception:
        return {"available": False}
    try:
        database_bytes = int(conn.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchone()[0] or 0)
        connections = conn.execute("""
            SELECT count(*) FILTER (WHERE state = 'active'),
                   count(*) FILTER (WHERE state IS NOT NULL),
                   count(*)
            FROM pg_stat_activity
            WHERE datname = current_database()
        """).fetchone()
        statements_available = True
        try:
            statement_rows = conn.execute("""
                SELECT queryid,
                       calls,
                       round(total_exec_time::numeric, 2) AS total_ms,
                       round(mean_exec_time::numeric, 2) AS mean_ms,
                       rows,
                       left(regexp_replace(query, '\\s+', ' ', 'g'), 300) AS query
                FROM pg_stat_statements
                WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
                ORDER BY total_exec_time DESC
                LIMIT %s
            """, (safe_limit,)).fetchall()
        except Exception:
            statements_available = False
            statement_rows = []
            try:
                conn.rollback()
            except Exception:
                pass
        table_rows = conn.execute("""
            SELECT t.relname, t.seq_scan, t.idx_scan, t.n_live_tup, t.n_dead_tup,
                   pg_total_relation_size(t.relid) AS total_bytes
            FROM pg_stat_user_tables t
            ORDER BY t.seq_scan DESC, pg_total_relation_size(t.relid) DESC, t.relname
            LIMIT %s
        """, (safe_limit,)).fetchall()
    except Exception:
        return {"available": False}
    finally:
        conn.close()
    return {
        "available": True,
        "database_bytes": database_bytes,
        "connections": {
            "active": int(connections[0] or 0),
            "known": int(connections[1] or 0),
            "total": int(connections[2] or 0),
        },
        "statements_available": statements_available,
        "statements": [
            {
                "queryid": str(row[0] or ""),
                "calls": int(row[1] or 0),
                "total_ms": float(row[2] or 0),
                "mean_ms": float(row[3] or 0),
                "rows": int(row[4] or 0),
                "query": str(row[5] or ""),
            }
            for row in statement_rows
        ],
        "tables": [
            {
                "name": str(row[0]),
                "seq_scan": int(row[1] or 0),
                "idx_scan": int(row[2] or 0),
                "live_rows": int(row[3] or 0),
                "dead_rows": int(row[4] or 0),
                "total_bytes": int(row[5] or 0),
            }
            for row in table_rows
        ],
    }

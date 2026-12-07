"""PostgreSQL backup and restore operations."""

from __future__ import annotations

import os
import re

import psycopg

from typing import Any, NamedTuple

from common.db import _postgres_database_identity, database_url


def _password_from_conninfo(conninfo: str) -> str:
    from urllib.parse import unquote, urlsplit
    try:
        return unquote(urlsplit(conninfo).password or "")
    except Exception:
        return ""


def _conninfo_without_password(conninfo: str) -> str:
    """Strip the password from a URI before it becomes a process argument.

    ``pg_dump --dbname <uri>`` exposes every argv element through /proc, so the
    secret must travel in ``PGPASSWORD`` instead (or a .pgpass file).
    """
    from urllib.parse import quote, unquote, urlsplit, urlunsplit
    try:
        parts = urlsplit(conninfo)
        if parts.password is None:
            return conninfo
        user = quote(unquote(parts.username or ""), safe="")
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = (f"{user}@" if user else "") + host
        if parts.port:
            netloc += f":{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return conninfo


def _archive_is_valid(pg_restore: str, path, dest_dir, dest_name: str) -> bool:
    """Check a compressed custom-format dump without buffering it in RAM."""
    import gzip
    import shutil
    import subprocess
    import uuid
    verify_tmp = dest_dir / f".{dest_name}.{uuid.uuid4().hex}.verify.dump"
    try:
        with gzip.open(path, "rb") as compressed, verify_tmp.open("wb") as raw:
            shutil.copyfileobj(compressed, raw, length=1024 * 1024)
        verification = subprocess.run(
            [pg_restore, "--list", str(verify_tmp)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False,
        )
        return verification.returncode == 0
    except (OSError, EOFError, subprocess.TimeoutExpired):
        return False
    finally:
        verify_tmp.unlink(missing_ok=True)


def _existing_job_backup_is_valid(dest, dest_dir, pg_restore: str) -> bool:
    import hashlib
    sidecar = dest.with_name(dest.name + ".sha256")
    try:
        expected = sidecar.read_text(encoding="ascii").split()[0]
        digest = hashlib.sha256()
        with dest.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return bool(len(expected) == 64 and digest.hexdigest() == expected
                    and _archive_is_valid(pg_restore, dest, dest_dir, dest.name))
    except (OSError, ValueError, IndexError):
        return False


def _dump_verified_archive(conninfo: str, pg_dump: str, pg_restore: str, env: dict,
                           raw_tmp, gzip_tmp, dest) -> None:
    import gzip
    import shutil
    import signal
    import subprocess
    try:
        proc = subprocess.run(
            [pg_dump, "--dbname", _conninfo_without_password(conninfo), "--format", "custom",
             "--no-owner", "--no-privileges", "--file", str(raw_tmp)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, check=False,
            timeout=_subprocess_timeout("PG_DUMP_TIMEOUT_SECONDS", DEFAULT_DUMP_TIMEOUT_SECONDS),
            killsignal=signal.SIGKILL,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("pg_dump timed out; the backup job failed instead of hanging") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"pg_dump failed: {proc.stderr.decode()[:300]}")
    try:
        verification = subprocess.run(
            [pg_restore, "--list", str(raw_tmp)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("pg_restore archive verification timed out") from exc
    if verification.returncode != 0:
        raise RuntimeError(f"pg_restore archive verification failed: {verification.stderr.decode()[:300]}")
    with raw_tmp.open("rb") as src, gzip.open(gzip_tmp, "wb") as compressed:
        shutil.copyfileobj(src, compressed, length=1024 * 1024)
    os.replace(gzip_tmp, dest)


def _write_checksum_sidecar(dest) -> None:
    import hashlib
    import uuid
    digest = hashlib.sha256()
    with dest.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum = dest.with_name(dest.name + ".sha256")
    temporary = checksum.with_name(f".{checksum.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(f"{digest.hexdigest()}  {dest.name}\n", encoding="ascii")
        os.replace(temporary, checksum)
    finally:
        temporary.unlink(missing_ok=True)


def backup_directory(backup_dir=None):
    """Return the directory backups are written to.

    ``BACKUP_DIR`` points at persistent storage in the containers; the relative
    default only exists for tests and local runs.
    """
    from pathlib import Path as _Path

    return _Path(backup_dir) if backup_dir else _Path(
        os.getenv("BACKUP_DIR", "./data/backups"))


def _env_int(value, name: str, default: int) -> int:
    """Return ``value`` or the integer environment override ``name``."""
    if value is not None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return default
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


DEFAULT_DUMP_TIMEOUT_SECONDS = 4 * 60 * 60
DEFAULT_RESTORE_TIMEOUT_SECONDS = 4 * 60 * 60


def _subprocess_timeout(name: str, default: int) -> int:
    """Positive subprocess timeout from ``name``; ``0`` or less means the default."""
    seconds = _env_int(None, name, default)
    return seconds if seconds > 0 else default


_JOB_BACKUP_RE = r"-job-[a-f0-9]{32}[.]dump[.]gz$"


def _backup_prefix(name: str) -> str:
    """Return the archive family of a dump name (``adulthub``, ``adulthub-pre-...``)."""
    import re as _re

    match = _re.match(r"^(?P<prefix>.+?)-(?:job-[a-f0-9]{32}|[0-9]{8}-[0-9]{6})[.]dump[.]gz$", name)
    return match.group("prefix") if match else ""


def _is_operator_backup(name: str) -> bool:
    """Return True for an archive an operator asked for (``backup_create`` jobs).

    Those are listed in the admin backup view and belong to a person, so shrinking
    a family to its newest members must not touch them - they age out with
    ``BACKUP_KEEP_DAYS`` like before.
    """
    import re as _re

    return bool(_re.search(_JOB_BACKUP_RE, name))


def _drop_backup(path, logger) -> bool:
    """Delete one archive with its checksum sidecar; log instead of raising."""
    try:
        path.unlink()
        path.with_name(path.name + ".sha256").unlink(missing_ok=True)
        return True
    except OSError as exc:
        logger.warning("Prune warning for %s: %s", path.name, exc)
        return False


def _expired_and_families(dest_path, cutoff, cur_resolved, logger):
    """Split archives into expired files and per-family candidates to keep one of."""
    expired = []
    families: dict[str, list] = {}
    for old in dest_path.glob("adulthub-*.dump.gz"):
        try:
            if cur_resolved and old.resolve() == cur_resolved:
                continue
            info = old.stat()
        except OSError as exc:
            logger.warning("Prune warning for %s: %s", old.name, exc)
            continue
        if info.st_mtime < cutoff:
            expired.append(old)
            continue
        if _is_operator_backup(old.name):
            continue
        family = _backup_prefix(old.name)
        if family:
            families.setdefault(family, []).append((info.st_mtime, old))
    return expired, families


def prune_old_backups(dest_dir, current_dest=None, keep_days: int | None = None,
                      keep_count: int | None = None) -> int:
    """Retain BACKUP_KEEP_DAYS archives and BACKUP_KEEP_COUNT newest per family.

    Removes companion .sha256 sidecars together with expired archives. Age alone
    is not enough: a workflow that dumps before every batch writes hundreds of
    hundreds-of-megabytes archives inside the retention window, so each archive
    family also keeps only its newest ``keep_count`` members.
    Per-file prune errors are logged as warnings so the backup remains successful.
    """
    import logging
    import time as _time
    from pathlib import Path as _Path

    logger = logging.getLogger("common.backup")
    keep_days = _env_int(keep_days, "BACKUP_KEEP_DAYS", 7)
    keep_count = max(_env_int(keep_count, "BACKUP_KEEP_COUNT", 5), 1)
    # 0 (or negative) disables age-based retention; it must not silently mean
    # "prune everything older than one day".
    cutoff = (_time.time() - keep_days * 86400) if keep_days > 0 else -1.0
    dest_path = _Path(dest_dir)
    cur_resolved = _Path(current_dest).resolve() if current_dest else None
    expired, families = _expired_and_families(dest_path, cutoff, cur_resolved, logger)
    pruned = sum(1 for path in expired if _drop_backup(path, logger))
    for entries in families.values():
        entries.sort(key=lambda item: item[0], reverse=True)
        for _mtime, old in entries[keep_count:]:
            pruned += 1 if _drop_backup(old, logger) else 0
    return pruned


def pg_backup(db_url: str | None = None, backup_dir=None, prefix: str = "adulthub", *, job_id: str | None = None) -> "object":
    """Create a compressed pg_dump backup and validate its custom archive."""
    import shutil
    import uuid
    import time as _time

    dest_dir = backup_directory(backup_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    if job_id is not None and not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Invalid backup job identifier.")
    stamp = _time.strftime("%Y%m%d-%H%M%S")
    dest = dest_dir / (f"{prefix}-job-{job_id}.dump.gz" if job_id else f"{prefix}-{stamp}.dump.gz")
    pg_restore = shutil.which("pg_restore")
    if not pg_restore:
        raise RuntimeError("pg_restore not found on PATH")

    if job_id and dest.is_file() and _existing_job_backup_is_valid(dest, dest_dir, pg_restore):
        prune_old_backups(dest_dir, dest)
        return dest
    conninfo = (db_url or "").strip() or database_url()
    pg_dump = shutil.which("pg_dump")
    if not pg_dump:
        raise RuntimeError("pg_dump not found on PATH")
    env = dict(os.environ, PGPASSWORD=_password_from_conninfo(conninfo))
    raw_tmp = dest_dir / f".{dest.name}.{uuid.uuid4().hex}.dump"
    gzip_tmp = dest_dir / f".{dest.name}.{uuid.uuid4().hex}.tmp"
    try:
        _dump_verified_archive(conninfo, pg_dump, pg_restore, env, raw_tmp, gzip_tmp, dest)
    finally:
        raw_tmp.unlink(missing_ok=True)
        gzip_tmp.unlink(missing_ok=True)
    _write_checksum_sidecar(dest)
    prune_old_backups(dest_dir, dest)
    return dest


def pg_restore(dump_path: "object", db_url: str | None = None, *,
               clean: bool = True, run_migrations: bool = True) -> bool:
    """Restore a database from a pg_dump custom-format archive (supports .dump and .dump.gz)."""
    import gzip
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path as _Path

    pg_restore_bin = shutil.which("pg_restore")
    if not pg_restore_bin:
        raise RuntimeError("pg_restore not found on PATH")

    dump_file = _Path(dump_path)
    if not dump_file.exists():
        raise FileNotFoundError(f"Dump file not found: {dump_file}")

    conninfo = (db_url or "").strip() or database_url()
    env = dict(os.environ, PGPASSWORD=_password_from_conninfo(conninfo))

    tmp_path = None
    try:
        if dump_file.name.endswith(".gz"):
            with tempfile.NamedTemporaryFile(suffix=".dump", delete=False) as tmp:
                tmp_path = tmp.name
            with gzip.open(dump_file, "rb") as src, open(tmp_path, "wb") as dst:
                shutil.copyfileobj(src, dst)
            target_path = tmp_path
        else:
            target_path = str(dump_file)
        verify = subprocess.run(
            [pg_restore_bin, "--list", target_path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False, timeout=30,
        )
        if verify.returncode != 0:
            raise RuntimeError(f"Dump verification failed: {verify.stderr.decode()[:300]}")

        cmd = [
            pg_restore_bin,
            "--dbname", _conninfo_without_password(conninfo),
            "--no-owner",
            "--no-privileges",
            "--single-transaction",
        ]
        if clean:
            cmd.extend(["--clean", "--if-exists"])
        cmd.append(target_path)

        import signal
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False,
                timeout=_subprocess_timeout("PG_RESTORE_TIMEOUT_SECONDS", DEFAULT_RESTORE_TIMEOUT_SECONDS),
                killsignal=signal.SIGKILL,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("pg_restore timed out; the restore failed instead of hanging") from exc
        if proc.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {proc.stderr.decode()[:400]}")

        if run_migrations:
            from common.migrations import apply_migrations
            apply_migrations(conninfo)

        return True
    finally:
        if tmp_path:
            _Path(tmp_path).unlink(missing_ok=True)


class _RestoreTestTarget(NamedTuple):
    parts: Any
    clean_query: str
    disposable_name: str
    maintenance_url: str
    target_url: str


def _check_source_archive(dump_path) -> "object":
    """Accept only a regular adulthub archive whose SHA-256 sidecar matches its bytes."""
    import hashlib
    from pathlib import Path as _Path
    source = _Path(dump_path)
    if (source.is_symlink() or not source.is_file() or source.name.startswith(".")
            or not source.name.startswith("adulthub-") or not source.name.endswith(".dump.gz")):
        raise ValueError("Only a regular PostgreSQL backup archive can be tested.")
    sidecar = source.with_name(source.name + ".sha256")
    if sidecar.is_symlink() or not sidecar.is_file():
        raise ValueError("A matching backup checksum is required.")
    try:
        checksum_line = sidecar.read_text(encoding="ascii").strip().split()
        expected_hash, expected_name = checksum_line[0], checksum_line[1]
    except (OSError, UnicodeError, IndexError):
        raise ValueError("Backup checksum is invalid.") from None
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if expected_name != source.name or not re.fullmatch(r"[0-9a-f]{64}", expected_hash) or digest.hexdigest() != expected_hash:
        raise ValueError("Backup checksum does not match.")
    return source


def _build_database_url(parts, clean_query: str, database: str) -> str:
    from urllib.parse import quote
    path = f"/{quote(database, safe='')}"
    if parts.netloc:
        return parts._replace(path=path, query=clean_query).geturl()
    suffix = f"?{clean_query}" if clean_query else ""
    return f"{parts.scheme}://{path}{suffix}"


def _restore_test_target(restore_admin_db_url: str | None, primary_db_url: str | None,
                         job_id: str) -> _RestoreTestTarget:
    from urllib.parse import parse_qsl, urlencode, urlsplit
    conninfo = (restore_admin_db_url or "").strip()
    if not conninfo:
        raise ValueError("A dedicated restore-test database connection is not configured.")
    parts = urlsplit(conninfo)
    primary_url = (primary_db_url or "").strip() or database_url()
    target_identity = _postgres_database_identity(conninfo)
    primary_identity = _postgres_database_identity(primary_url)
    if target_identity is None or primary_identity is None:
        raise ValueError("PostgreSQL restore-test connections are invalid.")
    if target_identity == primary_identity:
        raise ValueError("The restore-test connection must not point at the primary database.")
    disposable_name = f"adult_hub_restore_test_{job_id}"
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise ValueError("Restore test job identifier is invalid.")
    query_pairs = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                   if key.casefold() not in {"dbname", "database"}]
    clean_query = urlencode(query_pairs, doseq=True)
    return _RestoreTestTarget(
        parts=parts,
        clean_query=clean_query,
        disposable_name=disposable_name,
        maintenance_url=_build_database_url(parts, clean_query, "postgres"),
        target_url=_build_database_url(parts, clean_query, disposable_name),
    )


def _copy_gzip_limited(source, raw, max_uncompressed_bytes: int) -> None:
    import gzip
    total = 0
    with gzip.open(source, "rb") as compressed:
        while chunk := compressed.read(1024 * 1024):
            total += len(chunk)
            if total > max_uncompressed_bytes:
                raise ValueError("Backup is too large for a disposable restore test.")
            raw.write(chunk)


def _ensure_archive_listable(pg_restore_bin: str, raw_path: str) -> None:
    import subprocess
    listing = subprocess.run([pg_restore_bin, "--list", raw_path],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             timeout=60, check=False)
    if listing.returncode != 0:
        raise ValueError("Backup archive is invalid.")


def _recreate_disposable_database(admin_conn, disposable_name: str) -> None:
    with admin_conn.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname=%s", (disposable_name,))
        if cursor.fetchone():
            cursor.execute(psycopg.sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                psycopg.sql.Identifier(disposable_name)))
        cursor.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(psycopg.sql.Identifier(disposable_name)))


def _connection_parameter(query: dict, query_name: str, uri_value: str | None = None):
    values = query.get(query_name, [])
    if len(values) > 1:
        raise ValueError("PostgreSQL restore-test connections are invalid.")
    return values[0] if values else uri_value


def _restore_env(clean_query: str, parts, disposable_name: str) -> dict:
    from urllib.parse import parse_qs, unquote
    query = parse_qs(clean_query)
    env = dict(os.environ, PGAPPNAME="adult-hub-restore-test")
    query_host = _connection_parameter(query, "host")
    host = query_host if query_host is not None else (
        unquote(parts.hostname) if parts.hostname else None
    )
    port = _connection_parameter(query, "port", str(parts.port) if parts.port else None)
    username = _connection_parameter(query, "user", unquote(parts.username) if parts.username else None)
    password = _connection_parameter(query, "password", unquote(parts.password) if parts.password else None)
    if host:
        env["PGHOST"] = host
    if port:
        env["PGPORT"] = str(port)
    if username:
        env["PGUSER"] = username
    if password:
        env["PGPASSWORD"] = password
    env["PGDATABASE"] = disposable_name
    for key in ("sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs"):
        if query.get(key):
            env["PG" + key.upper()] = query[key][0]
    return env


def _run_restore_into_test_db(pg_restore_bin: str, disposable_name: str, raw_path: str, env: dict) -> None:
    import subprocess
    restored = subprocess.run(
        [pg_restore_bin, "--dbname", disposable_name, "--no-owner", "--no-privileges",
         "--exit-on-error", raw_path], stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL, env=env, timeout=3600, check=False,
    )
    if restored.returncode != 0:
        raise RuntimeError("Backup restore into the disposable database failed.")


def _count_restored_catalog(target_url: str) -> int:
    with psycopg.connect(target_url, connect_timeout=10) as restored_conn:
        with restored_conn.cursor() as cursor:
            cursor.execute("SELECT to_regclass('public.videos') IS NOT NULL")
            has_catalog = bool(cursor.fetchone()[0])
            if not has_catalog:
                raise RuntimeError("Restored database is missing the video catalog table.")
            cursor.execute("SELECT count(*) FROM public.videos")
            return int(cursor.fetchone()[0])


def _cleanup_restore_test(created: bool, admin_conn, disposable_name: str, raw_path,
                          operation_failed: bool) -> None:
    from pathlib import Path as _Path
    cleanup_error = None
    if created and admin_conn is not None:
        try:
            with admin_conn.cursor() as cursor:
                cursor.execute(psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                    psycopg.sql.Identifier(disposable_name)))
        except Exception as exc:
            cleanup_error = exc
            # Preserve a failed restore result, but never hide the fact that
            # cleanup could not run in logs: this is a fixed safe message.
            import logging
            logging.getLogger("common.db").error("Could not remove disposable restore-test database.")
    if admin_conn is not None:
        try:
            admin_conn.close()
        except Exception as exc:
            cleanup_error = cleanup_error or exc
    if raw_path:
        try:
            _Path(raw_path).unlink(missing_ok=True)
        except OSError as exc:
            cleanup_error = cleanup_error or exc
    if cleanup_error is not None and not operation_failed:
        raise RuntimeError("Restore test cleanup could not be confirmed.") from cleanup_error


def pg_restore_test(dump_path: "object", restore_admin_db_url: str | None = None, *,
                    primary_db_url: str | None, job_id: str,
                    max_uncompressed_bytes: int = 8 * 1024 * 1024 * 1024) -> dict:
    """Restore one checked archive into a random disposable DB, validate, then drop it."""
    import shutil
    import sys
    import tempfile

    source = _check_source_archive(dump_path)
    target = _restore_test_target(restore_admin_db_url, primary_db_url, job_id)
    pg_restore_bin = shutil.which("pg_restore")
    if not pg_restore_bin:
        raise RuntimeError("PostgreSQL restore tools are unavailable.")

    raw_path = None
    created = False
    admin_conn = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".dump", delete=False) as raw:
            raw_path = raw.name
            _copy_gzip_limited(source, raw, max_uncompressed_bytes)
        _ensure_archive_listable(pg_restore_bin, raw_path)

        admin_conn = psycopg.connect(target.maintenance_url, connect_timeout=10, autocommit=True)
        _recreate_disposable_database(admin_conn, target.disposable_name)
        created = True

        env = _restore_env(target.clean_query, target.parts, target.disposable_name)
        _run_restore_into_test_db(pg_restore_bin, target.disposable_name, raw_path, env)
        catalog_rows = _count_restored_catalog(target.target_url)
        return {"outcome": "passed", "catalog_rows": catalog_rows}
    except Exception as exc:
        if isinstance(exc, (ValueError, RuntimeError)):
            raise
        raise RuntimeError("Backup restore test could not be completed.") from exc
    finally:
        _cleanup_restore_test(created, admin_conn, target.disposable_name, raw_path,
                              sys.exc_info()[0] is not None)

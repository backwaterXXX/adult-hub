"""PostgreSQL backup and restore operations."""

from __future__ import annotations

import os
import re

import psycopg

from typing import Any, NamedTuple

from common.db import _postgres_database_identity, database_url
from common.backup_state import archive_version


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


def _sidecar_path(archive_path):
    return archive_path.with_name(archive_path.name + ".sha256")


def _read_checksum_sidecar(archive_path):
    """Return ``(digest, sidecar_path)`` for an exact, regular sidecar pair.

    The recorded filename must equal the archive basename: a checksum that
    describes another file (even with the same digest) is not a matching pair.
    """
    import re
    sidecar = _sidecar_path(archive_path)
    if sidecar.is_symlink() or not sidecar.is_file():
        raise ValueError("A matching backup checksum is required.")
    try:
        line = sidecar.read_text(encoding="ascii").strip().split()
    except (OSError, UnicodeError):
        raise ValueError("Backup checksum is invalid.") from None
    if len(line) < 2:
        raise ValueError("Backup checksum is invalid.")
    expected_hash, expected_name = line[0], line[1]
    if (expected_name != archive_path.name
            or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)):
        raise ValueError("Backup checksum does not match.")
    return expected_hash, sidecar


def _sha256_file(path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _fsync_file(path) -> None:
    try:
        with path.open("rb") as handle:
            os.fsync(handle.fileno())
    except OSError:
        pass


def _fsync_directory(directory) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _existing_job_backup_is_valid(dest, dest_dir, pg_restore: str) -> bool:
    try:
        if dest.is_symlink() or not dest.is_file():
            return False
        expected, _sidecar = _read_checksum_sidecar(dest)
        return bool(expected == _sha256_file(dest)
                    and _archive_is_valid(pg_restore, dest, dest_dir, dest.name))
    except (OSError, ValueError):
        return False


def _dump_verified_archive(conninfo: str, pg_dump: str, pg_restore: str, env: dict,
                           raw_tmp, gzip_tmp, dest=None) -> None:
    """Dump, validate the raw archive, and write the compressed temporary archive.

    Publication happens only after the sidecar has also been prepared; this
    function never replaces an existing archive.
    """
    import gzip
    import shutil
    import subprocess
    try:
        proc = subprocess.run(
            [pg_dump, "--dbname", _conninfo_without_password(conninfo), "--format", "custom",
             "--no-owner", "--no-privileges", "--file", str(raw_tmp)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=env, check=False,
            timeout=_subprocess_timeout("PG_DUMP_TIMEOUT_SECONDS", DEFAULT_DUMP_TIMEOUT_SECONDS),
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
    _fsync_file(gzip_tmp)


def _prepare_checksum_sidecar(archive_path, digest: str):
    """Write a temporary checksum sidecar for ``archive_path`` on the same filesystem."""
    import uuid
    sidecar = _sidecar_path(archive_path)
    temporary = sidecar.with_name(f".{sidecar.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(f"{digest}  {archive_path.name}\n", encoding="ascii")
    _fsync_file(temporary)
    return temporary


def _write_checksum_sidecar(dest) -> None:
    """Compatibility helper: atomically write the sidecar for an existing archive."""
    digest = _sha256_file(dest)
    temporary = _prepare_checksum_sidecar(dest, digest)
    checksum = _sidecar_path(dest)
    try:
        os.replace(temporary, checksum)
    finally:
        temporary.unlink(missing_ok=True)


def _preserve_collision(path, *, logger=None):
    """Move an existing path aside instead of overwriting or deleting it."""
    import uuid
    collision = path.with_name(f"{path.name}.collision-{uuid.uuid4().hex}")
    os.rename(path, collision)
    if logger is not None:
        logger.warning("Preserved conflicting backup path as %s", collision.name)
    return collision


def _publish_archive_pair(gzip_tmp, sidecar_tmp, dest, *, logger=None):  # noqa: C901 - publication rollback branches
    """Publish a complete archive+sidecar pair without overwriting existing files.

    The filesystem has no multi-file transaction: archive and sidecar are two
    independent directory entries. We therefore never overwrite either path.
    Existing conflicting entries are moved aside and kept, each new entry is
    created with an exclusive hard link, and a failure while publishing the
    sidecar removes the newly linked archive and restores the moved entry.
    A crash between the two links leaves a pair that fails verification
    (missing/mismatched sidecar), never a falsely valid backup.
    """
    import errno
    dest = dest.with_name(dest.name)  # pathlib.Path
    sidecar = _sidecar_path(dest)
    moved = []
    published_archive = False
    try:
        for path in (dest, sidecar):
            if path.exists() or path.is_symlink():
                if path.is_dir() and not path.is_symlink():
                    raise RuntimeError("Backup destination collides with a directory.")
                moved.append((path, _preserve_collision(path, logger=logger)))
        try:
            os.link(gzip_tmp, dest)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                raise RuntimeError("Backup archive name collided during publication.") from exc
            raise
        published_archive = True
        os.unlink(gzip_tmp)
        try:
            os.link(sidecar_tmp, sidecar)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                raise RuntimeError("Backup checksum name collided during publication.") from exc
            raise
        os.unlink(sidecar_tmp)
        _fsync_directory(dest.parent)
        return dest
    except Exception:
        if published_archive and dest.exists() and not dest.is_symlink():
            try:
                dest.unlink()
            except OSError:
                pass
        for original, collision in reversed(moved):
            try:
                if not original.exists() and not original.is_symlink():
                    os.rename(collision, original)
                # If restoring is impossible, keep both; never delete the
                # preserved previous copy.
            except OSError:
                if logger is not None:
                    logger.warning("Could not restore preserved path %s", original.name)
        raise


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
    sidecar_tmp = None
    try:
        _dump_verified_archive(conninfo, pg_dump, pg_restore, env, raw_tmp, gzip_tmp)
        digest = _sha256_file(gzip_tmp)
        sidecar_tmp = _prepare_checksum_sidecar(dest, digest)
        _publish_archive_pair(gzip_tmp, sidecar_tmp, dest)
    finally:
        raw_tmp.unlink(missing_ok=True)
        gzip_tmp.unlink(missing_ok=True)
        if sidecar_tmp is not None:
            sidecar_tmp.unlink(missing_ok=True)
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

        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False,
                timeout=_subprocess_timeout("PG_RESTORE_TIMEOUT_SECONDS", DEFAULT_RESTORE_TIMEOUT_SECONDS),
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


class BackupValidationError(ValueError):
    """A safe, coded validation failure (checksum, archive or target policy)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class BackupRestoreTestError(RuntimeError):
    """A safe, coded restore-test failure; no DSN or raw archive text."""

    def __init__(self, code: str, message: str, *, cleanup_failed: bool = False):
        super().__init__(message)
        self.code = code
        self.cleanup_failed = bool(cleanup_failed)


class _RestoreTestTarget(NamedTuple):
    parts: Any
    clean_query: str
    disposable_name: str
    maintenance_url: str
    target_url: str


_RESTORE_TEST_QUERY_KEYS = frozenset({
    "host", "port", "user", "password", "dbname", "database",
    "sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs",
})
_RESTORE_TEST_OWNERSHIP_PREFIX = "adult-hub-restore-test:"
_RESTORE_TEST_CORE_TABLES = (
    "videos", "video_sources", "synced_files", "performer_catalog",
    "performer_catalog_aliases", "performer_photos", "client_users",
    "client_user_watch_progress", "client_user_favorites",
    "client_user_hidden_videos", "video_metadata_overrides", "video_proposals",
    "video_performers", "system_schedules", "admin_schedules", "meta",
    "schema_migrations",
)
_RESTORE_TEST_AUTOMATION_TABLES = (
    "automation_rules", "automation_proposal_state", "automation_decisions",
    "processing_state",
)


def _check_source_archive(dump_path) -> "object":
    """Accept only a regular adulthub archive whose SHA-256 sidecar matches its bytes."""
    from pathlib import Path as _Path
    source = _Path(dump_path)
    if (source.is_symlink() or not source.is_file() or source.name.startswith(".")
            or not source.name.startswith("adulthub-") or not source.name.endswith(".dump.gz")):
        raise BackupValidationError(
            "archive_invalid", "Only a regular PostgreSQL backup archive can be tested.")
    try:
        expected_hash, _sidecar = _read_checksum_sidecar(source)
    except ValueError as exc:
        message = str(exc)
        if "required" in message:
            code = "checksum_missing"
        elif "does not match" in message:
            code = "checksum_mismatch"
        else:
            code = "checksum_invalid"
        raise BackupValidationError(code, message) from None
    try:
        digest = _sha256_file(source)
    except OSError:
        raise BackupValidationError("archive_invalid", "Backup archive could not be read.") from None
    if digest != expected_hash:
        raise BackupValidationError("checksum_mismatch", "Backup checksum does not match.")
    return source


def _build_database_url(parts, clean_query: str, database: str) -> str:
    from urllib.parse import quote
    path = f"/{quote(database, safe='')}"
    if parts.netloc:
        return parts._replace(path=path, query=clean_query).geturl()
    suffix = f"?{clean_query}" if clean_query else ""
    return f"{parts.scheme}://{path}{suffix}"


def latest_backup_for_restore_test(backup_dir, *, now=None, max_age_seconds=None):  # noqa: C901 - selection checks
    """Select the newest completed archive; never mask a bad newest copy with an older one."""
    import time as _time
    from pathlib import Path as _Path
    root = _Path(backup_dir)
    candidates = []
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for path in entries:
        if (not path.name.startswith("adulthub-") or not path.name.endswith(".dump.gz")
                or path.is_symlink() or not path.is_file()):
            continue
        try:
            candidates.append((path.stat().st_mtime_ns, path.name, path))
        except OSError:
            continue
    if not candidates:
        raise BackupRestoreTestError("no_backup", "No PostgreSQL backup archive is available.")
    candidates.sort(reverse=True)
    _mtime_ns, _name, latest = candidates[0]
    try:
        stat = latest.stat()
    except OSError as exc:
        raise BackupRestoreTestError(
            "backup_missing", "The newest backup archive is no longer available.") from exc
    if max_age_seconds is None:
        try:
            max_age_seconds = int(os.getenv("BACKUP_RESTORE_TEST_MAX_BACKUP_AGE_SECONDS", str(72 * 3600)))
        except (TypeError, ValueError):
            max_age_seconds = 72 * 3600
    if max_age_seconds > 0:
        instant = float(now) if now is not None else _time.time()
        if instant - stat.st_mtime > max_age_seconds:
            raise BackupRestoreTestError(
                "backup_too_old", "The newest backup is too old for an automatic restore test.")
    return latest


def _restore_test_target(  # noqa: C901 - DSN validation branches
    restore_admin_db_url: str | None, primary_db_url: str | None,
    job_id: str,
) -> _RestoreTestTarget:
    from urllib.parse import parse_qsl, urlencode, urlsplit
    conninfo = (restore_admin_db_url or "").strip()
    if not conninfo:
        raise BackupValidationError(
            "target_not_configured",
            "A dedicated restore-test database connection is not configured.",
        )
    parts = urlsplit(conninfo)
    if parts.scheme not in {"postgres", "postgresql"}:
        raise BackupValidationError("target_invalid", "PostgreSQL restore-test connections are invalid.")
    try:
        query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    except ValueError:
        raise BackupValidationError("target_invalid", "PostgreSQL restore-test connections are invalid.") from None
    seen = set()
    cleaned_pairs = []
    for key, value in query_pairs:
        key_folded = key.casefold()
        if key_folded not in _RESTORE_TEST_QUERY_KEYS:
            raise BackupValidationError(
                "target_unsafe",
                "The restore-test connection contains unsupported client parameters.",
            )
        if key_folded in {"dbname", "database"}:
            continue
        if key_folded in seen or not str(value).strip():
            raise BackupValidationError(
                "target_unsafe", "PostgreSQL restore-test connections are invalid.")
        seen.add(key_folded)
        cleaned_pairs.append((key, value))
    primary_url = (primary_db_url or "").strip() or database_url()
    target_identity = _postgres_database_identity(conninfo)
    primary_identity = _postgres_database_identity(primary_url)
    if target_identity is None or primary_identity is None:
        raise BackupValidationError("target_invalid", "PostgreSQL restore-test connections are invalid.")
    if target_identity == primary_identity:
        raise BackupValidationError(
            "target_is_primary",
            "The restore-test connection must not point at the primary database.",
        )
    disposable_name = f"adult_hub_restore_test_{job_id}"
    if not re.fullmatch(r"[a-f0-9]{32}", job_id):
        raise BackupValidationError("target_invalid", "Restore test job identifier is invalid.")
    clean_query = urlencode(cleaned_pairs, doseq=True)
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
    try:
        with gzip.open(source, "rb") as compressed:
            while chunk := compressed.read(1024 * 1024):
                total += len(chunk)
                if total > max_uncompressed_bytes:
                    raise BackupValidationError(
                        "archive_too_large", "Backup is too large for a disposable restore test.")
                raw.write(chunk)
    except BackupValidationError:
        raise
    except (OSError, EOFError) as exc:
        raise BackupValidationError("archive_invalid", "Backup archive is invalid.") from exc


def _ensure_archive_listable(pg_restore_bin: str, raw_path: str) -> None:
    import subprocess
    try:
        listing = subprocess.run([pg_restore_bin, "--list", raw_path],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BackupValidationError("archive_invalid", "Backup archive is invalid.") from exc
    if listing.returncode != 0:
        raise BackupValidationError("archive_invalid", "Backup archive is invalid.")


def _snapshot_and_decompress(source, expected_hash: str, tmp_dir, max_uncompressed_bytes: int):
    """Copy once while hashing, verify, then decompress that same private copy."""
    import hashlib
    from pathlib import Path as _Path
    version_before = archive_version(source)
    compressed_copy = _Path(tmp_dir) / "archive.dump.gz"
    raw_copy = _Path(tmp_dir) / "archive.dump"
    digest = hashlib.sha256()
    with source.open("rb") as src, compressed_copy.open("wb") as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b""):
            digest.update(chunk)
            dst.write(chunk)
    if digest.hexdigest() != expected_hash:
        raise BackupValidationError("checksum_mismatch", "Backup checksum does not match.")
    if archive_version(source)["version_token"] != version_before["version_token"]:
        raise BackupValidationError("source_changed", "Backup changed while it was being read.")
    with raw_copy.open("wb") as raw:
        _copy_gzip_limited(compressed_copy, raw, max_uncompressed_bytes)
    return raw_copy, version_before, expected_hash


def _query_cluster_identity(conn) -> str:
    with conn.cursor() as cursor:
        try:
            cursor.execute("SELECT system_identifier::text FROM pg_control_system()")
            row = cursor.fetchone()
        except Exception as exc:
            raise BackupRestoreTestError(
                "cluster_identity_unavailable",
                "Could not verify PostgreSQL cluster identity.",
            ) from exc
    if not row or not row[0]:
        raise BackupRestoreTestError(
            "cluster_identity_unavailable", "Could not verify PostgreSQL cluster identity.")
    return str(row[0])


def _validate_restore_target_role(admin_conn) -> None:
    with admin_conn.cursor() as cursor:
        try:
            cursor.execute(
                "SELECT rolsuper, rolcreatedb FROM pg_roles WHERE rolname=current_user"
            )
            row = cursor.fetchone()
        except Exception as exc:
            raise BackupRestoreTestError(
                "target_role_unverified", "Could not verify the restore-test role.") from exc
    if not row:
        raise BackupRestoreTestError("target_role_unverified", "Could not verify the restore-test role.")
    is_super, can_create = bool(row[0]), bool(row[1])
    if is_super:
        raise BackupRestoreTestError(
            "target_role_unsafe",
            "The restore-test connection must use a dedicated role without superuser rights.",
        )
    if not can_create:
        raise BackupRestoreTestError(
            "target_role_insufficient",
            "The restore-test role needs only CREATEDB for a disposable database.",
        )


def _recreate_disposable_database(admin_conn, disposable_name: str, owner_token: str | None = None) -> None:
    """Create a brand-new disposable database; never drop an existing name."""
    with admin_conn.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_database WHERE datname=%s", (disposable_name,))
        if cursor.fetchone():
            raise BackupRestoreTestError(
                "database_name_collision",
                "Restore-test database name already exists; refusing to replace it.",
            )
        cursor.execute(psycopg.sql.SQL("CREATE DATABASE {}").format(
            psycopg.sql.Identifier(disposable_name)))
        if owner_token:
            marker = _RESTORE_TEST_OWNERSHIP_PREFIX + owner_token
            cursor.execute(psycopg.sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                psycopg.sql.Identifier(disposable_name), psycopg.sql.Literal(marker)))


def _connection_parameter(query: dict, query_name: str, uri_value: str | None = None):
    values = query.get(query_name, [])
    if len(values) > 1:
        raise BackupValidationError(
            "target_invalid", "PostgreSQL restore-test connections are invalid.")
    return values[0] if values else uri_value


def _restore_env(clean_query: str, parts, disposable_name: str) -> dict:
    """Build a minimal libpq environment; never inherit PG*/service/passfile settings."""
    from urllib.parse import parse_qs, unquote
    query = parse_qs(clean_query)
    base = {
        key: os.environ[key]
        for key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")
        if key in os.environ
    }
    base["PGAPPNAME"] = "adult-hub-restore-test"
    query_host = _connection_parameter(query, "host")
    host = query_host if query_host is not None else (
        unquote(parts.hostname) if parts.hostname else None
    )
    port = _connection_parameter(query, "port", str(parts.port) if parts.port else None)
    username = _connection_parameter(query, "user", unquote(parts.username) if parts.username else None)
    password = _connection_parameter(query, "password", unquote(parts.password) if parts.password else None)
    if not host or not username:
        raise BackupValidationError(
            "target_invalid", "The restore-test connection needs explicit host and user.")
    base["PGHOST"] = host
    base["PGPORT"] = str(port or 5432)
    base["PGUSER"] = username
    if password is not None:
        base["PGPASSWORD"] = password
    base["PGDATABASE"] = disposable_name
    for key in ("sslmode", "sslrootcert", "sslcert", "sslkey", "target_session_attrs"):
        if query.get(key):
            base["PG" + key.upper()] = query[key][0]
    return base


def _run_restore_into_test_db(pg_restore_bin: str, disposable_name: str, raw_path: str, env: dict) -> None:
    import subprocess
    try:
        restored = subprocess.run(
            [pg_restore_bin, "--dbname", disposable_name, "--no-owner", "--no-privileges",
             "--single-transaction", "--exit-on-error", raw_path],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env,
            timeout=_subprocess_timeout("PG_RESTORE_TEST_TIMEOUT_SECONDS", 3600), check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BackupRestoreTestError(
            "restore_timeout", "Backup restore into the disposable database timed out.") from exc
    except OSError as exc:
        raise BackupRestoreTestError(
            "tools_unavailable", "PostgreSQL restore tools are unavailable.") from exc
    if restored.returncode != 0:
        raise BackupRestoreTestError(
            "restore_failed", "Backup restore into the disposable database failed.")


def _verify_restored_identity(conn, target: _RestoreTestTarget, cluster_identifier: str,
                              owner_token: str) -> None:
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT current_database(), system_identifier::text FROM pg_control_system()")
            row = cursor.fetchone()
            if not row or str(row[0]) != target.disposable_name or str(row[1]) != cluster_identifier:
                raise BackupRestoreTestError(
                    "validation_failed", "Restored database identity could not be confirmed.")
            cursor.execute(
                "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
                "WHERE datname = current_database()"
            )
            marker_row = cursor.fetchone()
            expected = _RESTORE_TEST_OWNERSHIP_PREFIX + owner_token
            if not marker_row or marker_row[0] != expected:
                raise BackupRestoreTestError(
                    "validation_failed", "Restored database ownership could not be confirmed.")
    except BackupRestoreTestError:
        raise
    except Exception as exc:
        raise BackupRestoreTestError(
            "validation_failed", "Restored database identity could not be confirmed.") from exc


def _validate_restored_database(  # noqa: C901 - one linear validation checklist
    target: _RestoreTestTarget, cluster_identifier: str, owner_token: str,
) -> dict:
    import psycopg.sql as pg_sql
    import uuid
    try:
        with psycopg.connect(target.target_url, connect_timeout=10) as conn:
            _verify_restored_identity(conn, target, cluster_identifier, owner_token)
            with conn.cursor() as cursor:
                cursor.execute("SELECT version, name FROM schema_migrations ORDER BY version")
                migration_rows = cursor.fetchall()
                if not migration_rows:
                    raise BackupRestoreTestError(
                        "schema_invalid", "Restored database has no schema version.")
                if not any(int(row[0]) == 1 and row[1] == "0001_baseline" for row in migration_rows):
                    raise BackupRestoreTestError(
                        "schema_invalid", "Restored database has no baseline schema record.")
                from common.migrations import MIGRATIONS
                known_versions = [migration.version for migration in MIGRATIONS]
                applied_versions = [int(row[0]) for row in migration_rows]
                if any(version not in known_versions for version in applied_versions):
                    raise BackupRestoreTestError(
                        "schema_invalid", "Restored database has an unknown schema version.")
                max_version = max(applied_versions)
                expected_prefix = [version for version in known_versions if version <= max_version]
                if applied_versions != expected_prefix:
                    raise BackupRestoreTestError(
                        "schema_invalid", "Restored database schema history is incomplete.")
                tables = list(_RESTORE_TEST_CORE_TABLES)
                if max_version >= 45:
                    tables.extend(_RESTORE_TEST_AUTOMATION_TABLES)
                for table in tables:
                    cursor.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{table}",))
                    if not bool(cursor.fetchone()[0]):
                        raise BackupRestoreTestError(
                            "tables_missing", "Restored database is missing a required table.")
                cursor.execute(
                    "SELECT count(*) FROM pg_constraint "
                    "WHERE connamespace = 'public'::regnamespace"
                )
                constraints_count = int(cursor.fetchone()[0])
                if constraints_count <= 0:
                    raise BackupRestoreTestError(
                        "schema_invalid", "Restored database has no schema constraints.")
                cursor.execute("SELECT count(*) FROM public.videos")
                catalog_rows = int(cursor.fetchone()[0])
                cursor.execute("SELECT count(*) FROM public.video_sources")
                video_sources_rows = int(cursor.fetchone()[0])
                orphan_sql = {
                    "video_sources": "SELECT count(*) FROM public.video_sources s "
                                     "LEFT JOIN public.videos v ON v.id=s.video_id WHERE v.id IS NULL",
                    "watch_progress": "SELECT count(*) FROM public.client_user_watch_progress p "
                                      "LEFT JOIN public.client_users u ON u.id=p.user_id WHERE u.id IS NULL",
                    "favorites": "SELECT count(*) FROM public.client_user_favorites f "
                                 "LEFT JOIN public.client_users u ON u.id=f.user_id WHERE u.id IS NULL",
                    "hidden_videos": "SELECT count(*) FROM public.client_user_hidden_videos h "
                                     "LEFT JOIN public.client_users u ON u.id=h.user_id WHERE u.id IS NULL",
                    "metadata_overrides": "SELECT count(*) FROM public.video_metadata_overrides o "
                                          "LEFT JOIN public.videos v ON v.id=o.video_id WHERE v.id IS NULL",
                    "video_performers": "SELECT count(*) FROM public.video_performers vp "
                                        "LEFT JOIN public.videos v ON v.id=vp.video_id WHERE v.id IS NULL",
                    "synced_files": "SELECT count(*) FROM public.synced_files sf "
                                    "WHERE sf.video_id IS NOT NULL AND NOT EXISTS "
                                    "(SELECT 1 FROM public.videos v WHERE v.id=sf.video_id)",
                }
                if max_version >= 45:
                    orphan_sql.update({
                        "processing_state": "SELECT count(*) FROM public.processing_state ps "
                                            "LEFT JOIN public.videos v ON v.id=ps.video_id WHERE v.id IS NULL",
                        "automation_decisions": "SELECT count(*) FROM public.automation_decisions d "
                                                "WHERE d.video_id IS NOT NULL AND NOT EXISTS "
                                                "(SELECT 1 FROM public.videos v WHERE v.id=d.video_id)",
                        "automation_proposal_state": "SELECT count(*) FROM public.automation_proposal_state s "
                                                     "LEFT JOIN public.video_proposals p "
                                                     "ON p.proposal_id=s.proposal_id WHERE p.proposal_id IS NULL",
                    })
                orphan_counts = {}
                for name, statement in orphan_sql.items():
                    cursor.execute(statement)
                    count = int(cursor.fetchone()[0])
                    orphan_counts[name] = count
                    if count:
                        raise BackupRestoreTestError(
                            "relations_failed",
                            "Restored database failed a relational consistency check.",
                        )
                # Every owned sequence must be at least at its column maximum.
                cursor.execute("""
                    SELECT s.relname, t.relname, a.attname
                    FROM pg_class s
                    JOIN pg_namespace ns ON ns.oid = s.relnamespace AND ns.nspname = 'public'
                    JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass
                                    AND d.deptype IN ('a', 'i')
                    JOIN pg_class t ON t.oid = d.refobjid AND t.relkind IN ('r', 'p')
                    JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
                    WHERE s.relkind = 'S'
                """)
                sequence_columns = cursor.fetchall()
                sequence_snapshots = []
                for sequence_name, table_name, column_name in sequence_columns:
                    cursor.execute(pg_sql.SQL("SELECT last_value, is_called FROM public.{}").format(
                        pg_sql.Identifier(sequence_name)))
                    seq_row = cursor.fetchone()
                    if not seq_row:
                        continue
                    last_value, is_called = int(seq_row[0]), bool(seq_row[1])
                    cursor.execute(pg_sql.SQL("SELECT max({}) FROM public.{}").format(
                        pg_sql.Identifier(column_name), pg_sql.Identifier(table_name)))
                    max_value = cursor.fetchone()[0]
                    if max_value is not None:
                        max_value = int(max_value)
                        if max_value > last_value or (max_value == last_value and not is_called):
                            raise BackupRestoreTestError(
                                "sequences_failed",
                                "Restored database has a sequence behind its table data.",
                            )
                    sequence_snapshots.append((str(sequence_name), last_value, is_called))
                # Rolled-back write probe proves nextval/write compatibility and
                # leaves neither rows nor sequences permanently changed.
                probe = "__restore_test_write_" + uuid.uuid4().hex
                write_ok = False
                try:
                    cursor.execute(
                        "INSERT INTO public.videos (id, provider, title, duration) "
                        "VALUES (%s, 'restore_test', 'restore test', 600)", (probe,))
                    cursor.execute(
                        "INSERT INTO public.video_sources (video_id, source_id, provider, created_at) "
                        "VALUES (%s, %s, 'restore_test', CURRENT_TIMESTAMP)", (probe, probe + "-src"))
                    if max_version >= 45:
                        cursor.execute(
                            "INSERT INTO public.automation_decisions "
                            "(proposal_id, video_id, kind, rule_id, rule_version, decision, outcome, "
                            "reason, changed, details, actor) "
                            "VALUES (NULL, %s, 'restore_test', 'restore_test', 1, 'defer', "
                            "'deferred', 'restore test', false, '{}'::jsonb, 'restore-test')",
                            (probe,))
                    write_ok = True
                finally:
                    conn.rollback()
                    with conn.cursor() as reset_cursor:
                        for sequence_name, last_value, is_called in sequence_snapshots:
                            reset_cursor.execute(
                                pg_sql.SQL("SELECT setval({}, %s, %s)").format(
                                    pg_sql.Literal(sequence_name)),
                                (last_value, is_called),
                            )
                    conn.commit()
                if not write_ok:
                    raise BackupRestoreTestError(
                        "write_test_failed", "Restored database rejected a write probe.")
                return {
                    "schema_version": int(max_version),
                    "core_tables_ok": True,
                    "tables_checked": len(tables),
                    "catalog_rows": catalog_rows,
                    "video_sources_rows": video_sources_rows,
                    "orphan_counts": orphan_counts,
                    "constraints_count": constraints_count,
                    "sequences_ok": True,
                    "write_test": write_ok,
                }
    except BackupRestoreTestError:
        raise
    except Exception as exc:
        raise BackupRestoreTestError(
            "validation_failed", "Restored database validation failed.") from exc


def _cleanup_restore_test(created: bool, admin_conn, target: _RestoreTestTarget | None,
                          temp_dir, owner_token: str | None,
                          cluster_identifier: str | None) -> str | None:
    """Drop only the database this attempt created and verified; return error code."""
    import shutil as _shutil
    cleanup_error = None
    if created and admin_conn is not None and target is not None:
        owned = False
        try:
            with admin_conn.cursor() as cursor:
                cursor.execute("SELECT system_identifier::text FROM pg_control_system()")
                cluster_row = cursor.fetchone()
                cursor.execute(
                    "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname=%s",
                    (target.disposable_name,),
                )
                marker_row = cursor.fetchone()
            expected = _RESTORE_TEST_OWNERSHIP_PREFIX + (owner_token or "")
            owned = bool(cluster_identifier and cluster_row and str(cluster_row[0]) == cluster_identifier
                         and marker_row and marker_row[0] == expected)
            if owned:
                with admin_conn.cursor() as cursor:
                    cursor.execute(
                        psycopg.sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(
                            psycopg.sql.Identifier(target.disposable_name)))
            else:
                cleanup_error = "ownership_unverified"
                import logging
                logging.getLogger("common.db").error(
                    "Could not confirm ownership of disposable restore-test database; left in place.")
        except Exception:
            cleanup_error = "cleanup_failed"
            import logging
            logging.getLogger("common.db").error(
                "Could not remove disposable restore-test database.")
    if admin_conn is not None:
        try:
            admin_conn.close()
        except Exception:
            cleanup_error = cleanup_error or "cleanup_failed"
    if temp_dir:
        try:
            _shutil.rmtree(str(temp_dir))
        except OSError:
            cleanup_error = cleanup_error or "temp_cleanup_failed"
    return cleanup_error


def pg_restore_test(  # noqa: C901 - restore lifecycle branches
    dump_path: "object", restore_admin_db_url: str | None = None, *,
    primary_db_url: str | None, job_id: str,
    max_uncompressed_bytes: int = 8 * 1024 * 1024 * 1024,
    expected_version_token: str | None = None,
) -> dict:
    """Restore one checked archive into a brand-new disposable DB, validate, then drop it."""
    import secrets
    import shutil
    import tempfile
    import time as _time

    started = _time.monotonic()
    source = _check_source_archive(dump_path)
    if expected_version_token is not None:
        current_version = archive_version(source)
        if current_version["version_token"] != expected_version_token:
            raise BackupValidationError(
                "version_changed", "Backup changed since it was verified.")
    target = _restore_test_target(restore_admin_db_url, primary_db_url, job_id)
    pg_restore_bin = shutil.which("pg_restore")
    if not pg_restore_bin:
        raise BackupRestoreTestError(
            "tools_unavailable", "PostgreSQL restore tools are unavailable.")

    owner_token = secrets.token_hex(16)
    temp_dir = tempfile.mkdtemp(prefix="adult_hub_restore_test_")
    admin_conn = None
    created = False
    cluster_identifier = None
    error = None
    result = None
    try:
        expected_hash, _sidecar = _read_checksum_sidecar(source)
        raw_path, version_before, expected_hash = _snapshot_and_decompress(
            source, expected_hash, temp_dir, max_uncompressed_bytes)
        if (expected_version_token is not None
                and version_before["version_token"] != expected_version_token):
            raise BackupValidationError(
                "version_changed", "Backup changed since it was verified.")
        _ensure_archive_listable(pg_restore_bin, str(raw_path))
        primary_url = (primary_db_url or "").strip() or database_url()
        try:
            with psycopg.connect(primary_url, connect_timeout=10) as primary_conn:
                primary_cluster = _query_cluster_identity(primary_conn)
        except BackupRestoreTestError:
            raise
        except Exception as exc:
            raise BackupRestoreTestError(
                "cluster_identity_unavailable",
                "Could not verify PostgreSQL cluster identity.",
            ) from exc
        try:
            admin_conn = psycopg.connect(target.maintenance_url, connect_timeout=10, autocommit=True)
        except Exception as exc:
            raise BackupRestoreTestError(
                "target_unavailable", "Could not connect to the restore-test database.") from exc
        target_cluster = _query_cluster_identity(admin_conn)
        _validate_restore_target_role(admin_conn)
        if target_cluster == primary_cluster:
            raise BackupRestoreTestError(
                "target_shares_cluster",
                "The restore-test target must be a separate PostgreSQL cluster from the primary database.",
            )
        cluster_identifier = target_cluster
        _recreate_disposable_database(admin_conn, target.disposable_name, owner_token)
        created = True
        env = _restore_env(target.clean_query, target.parts, target.disposable_name)
        _run_restore_into_test_db(pg_restore_bin, target.disposable_name, str(raw_path), env)
        validation = _validate_restored_database(target, cluster_identifier, owner_token)
        result = {
            "outcome": "passed",
            "catalog_rows": validation["catalog_rows"],
            "schema_version": validation["schema_version"],
            "validation": validation,
            "archive_sha256": expected_hash,
            "version_token": version_before["version_token"],
            "duration_ms": int((_time.monotonic() - started) * 1000),
        }
    except Exception as exc:
        if isinstance(exc, (BackupValidationError, BackupRestoreTestError, ValueError, RuntimeError)):
            error = exc
        else:
            error = BackupRestoreTestError(
                "restore_error", "Backup restore test could not be completed.")
            error.__cause__ = exc
    cleanup_error = _cleanup_restore_test(
        created, admin_conn, target, temp_dir, owner_token, cluster_identifier)
    if cleanup_error is not None:
        if error is None:
            error = BackupRestoreTestError(
                "cleanup_failed", "Restore test cleanup could not be confirmed.",
                cleanup_failed=True,
            )
        else:
            try:
                setattr(error, "cleanup_failed", True)
            except Exception:
                pass
    if error is not None:
        raise error
    return result

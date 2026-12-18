"""Deploy the production compose stack without ever running old writers on a new schema.

`make deploy` used to build the images and start the services; the database was
migrated later, by whichever service happened to start first. On a release that
adds a schema step (0.8.5 adds ``0052``) that order lets an old ``sync`` or an
old ``resolver`` keep writing after the database moved on, and the automation
stop cannot reach those processes.

This module owns the order instead:

1. refuse an ambiguous version (``dev``, ``latest``, or an ``APP_VERSION`` that
   disagrees with the ``VERSION`` file) so an image is never mislabelled;
2. build, then remember the image id that was built;
3. stop every writer — ``sync``, ``resolver`` and ``resolver-standby`` — and
   prove they stopped, because ``stop`` is what survives ``restart:
   unless-stopped``;
4. read the schema with the new image and decide: fresh, already current,
   behind (migrate), or newer/unknown (refuse and explain);
5. migrate only when the schema is behind, and require an explicit
   ``CONFIRM_SCHEMA_UPGRADE=1`` (with a verified backup) before writing;
6. verify the schema afterwards, and only then start ``resolver``, ``sync``
   (and the standby when the profile is used), checking that each running
   container is the image that was just built.

Everything here is stdlib-only and every external command goes through an
injectable runner, so the order can be tested on stubs without Docker.
"""

from __future__ import annotations

import argparse
import dataclasses
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable, Sequence

# The last migration this release carries. `tests/test_deploy_upgrade_085.py`
# asserts it equals the real chain, so this copy cannot drift silently.
LATEST_SCHEMA = 52

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_FAILED = 3

_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_REJECTED_VERSIONS = {"", "dev", "latest", "main", "master", "edge", "none"}

STOP_INSTRUCTIONS = """\
Nothing was started. The database is still where it was before this run and the
services are stopped; fix the cause, then run `make deploy` again.

If the database reports a newer schema, it was written by a later release: start
that release's images instead of this checkout, or restore a dump this release
can manage. Do not delete rows from schema_migrations and do not start an older
release on top of it — an older resolver answers a green /admin/health/ready
while ignoring rows and columns it does not know."""

BACKUP_INSTRUCTIONS = """\
The schema is behind this release ({current} -> {latest}) and nothing was written
yet. Take a backup and verify it, then repeat the deploy with the confirmation:

  python3 backup_db.py --db-url "$DATABASE_URL" --dest-dir ./data/backups --keep 7
  # check the archive and its .sha256 sidecar, note the timestamp
  CONFIRM_SCHEMA_UPGRADE=1 make deploy

A restore of that dump is the last resort, not a rollback: it loses everything
written after the dump, and `restore_db.py` re-applies this release's migrations
unless you pass --skip-migrations."""


@dataclasses.dataclass(frozen=True)
class SchemaPlan:
    """What the deploy should do with the database it just read."""

    state: str  # fresh | current | behind | newer | unknown
    current: int
    latest: int

    @property
    def needs_migration(self) -> bool:
        return self.state in ("fresh", "behind")

    @property
    def refuses(self) -> bool:
        return self.state in ("newer", "unknown")


class Refused(RuntimeError):
    """The transition is unsafe; nothing was written and nothing was started."""

    exit_code = EXIT_REFUSED


class Failed(RuntimeError):
    """The transition started and did not complete; services stay stopped."""

    exit_code = EXIT_FAILED


def read_version(root: Path, override: str | None = None) -> str:
    """Return the release version, refusing anything that is not a release tag."""
    file_version = ""
    try:
        file_version = (root / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        file_version = ""
    version = (override or file_version or "").strip()
    if version.lower() in _REJECTED_VERSIONS or not _VERSION_RE.match(version):
        raise Refused(
            f"Refusing to deploy with version {version!r}: production images need an explicit "
            "release tag. The Makefile exports APP_VERSION from VERSION; do not pass a dev, "
            "latest or hand-typed tag."
        )
    if file_version and version != file_version:
        raise Refused(
            f"APP_VERSION {version!r} disagrees with the VERSION file ({file_version!r}). "
            "Deploying the checkout under another release's tag is how an old image gets "
            "restarted next to a new one; set the tag in VERSION, or unset APP_VERSION."
        )
    return version


def parse_status(text: str) -> SchemaPlan:
    """Classify `migrate_db.py status` output without trusting a single line."""
    current_match = re.search(r"^Current Version:\s*(\d+)\s*$", text or "", re.MULTILINE)
    current = int(current_match.group(1)) if current_match else -1
    if "NEWER SCHEMA" in (text or "") or "Unknown history:" in (text or ""):
        return SchemaPlan("newer" if "NEWER SCHEMA" in text else "unknown", current, LATEST_SCHEMA)
    if current < 0:
        return SchemaPlan("unknown", current, LATEST_SCHEMA)
    pending = re.search(r"^Status:\s*(\d+) PENDING\s*$", text or "", re.MULTILINE)
    if pending:
        count = int(pending.group(1))
        if current >= LATEST_SCHEMA and count:
            # It claims to be current yet lists pending steps: do not guess.
            return SchemaPlan("unknown", current, LATEST_SCHEMA)
        return SchemaPlan("fresh" if current == 0 else "behind", current, LATEST_SCHEMA)
    if re.search(r"^Status:\s*UP TO DATE\s*$", text or "", re.MULTILINE):
        if current == LATEST_SCHEMA:
            return SchemaPlan("current", current, LATEST_SCHEMA)
        return SchemaPlan("behind" if current < LATEST_SCHEMA else "newer", current, LATEST_SCHEMA)
    return SchemaPlan("unknown", current, LATEST_SCHEMA)


class Docker:
    """The real commands, with every shell-out in one place."""

    def __init__(self, root: Path, *, docker_bin: str = "docker", log: Callable[[str], None] = print):
        self.root = root
        self.docker_bin = docker_bin
        self.log = log
        self.project_dir = Path(os.environ.get("PROD_ROOT", "/app/adult-hub"))
        self.compose_file = self.project_dir / "docker-compose.yml"

    def _run(self, args: Sequence[str], *, capture: bool = False) -> subprocess.CompletedProcess:
        self.log("  $ " + " ".join(args))
        return subprocess.run(
            list(args), cwd=str(self.root), text=True, check=False,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if capture else None,
        )

    def compose(self, *args: str, capture: bool = False) -> subprocess.CompletedProcess:
        base = [self.docker_bin, "compose", "--project-directory", str(self.project_dir),
                "-f", str(self.compose_file)]
        return self._run([*base, *args], capture=capture)

    def build(self) -> None:
        result = self.compose("build", "resolver", "sync")
        if result.returncode != 0:
            raise Failed("Building the release images failed; the services were not touched.")

    def image_id(self, tag: str) -> str:
        result = self._run([self.docker_bin, "image", "inspect", "--format", "{{.Id}}", tag],
                           capture=True)
        if result.returncode != 0 or not (result.stdout or "").strip():
            raise Failed(f"The built image {tag} cannot be inspected; refusing to start it.")
        return (result.stdout or "").strip().splitlines()[0]

    def running(self, service: str, *, profile: str | None = None) -> bool:
        args = ([ "--profile", profile] if profile else []) + [
            "ps", "--status", "running", "-q", service]
        result = self.compose(*args, capture=True)
        return bool((result.stdout or "").strip())

    def stop(self, service: str, *, timeout: int, profile: str | None = None) -> None:
        args = (["--profile", profile] if profile else []) + [
            "stop", "-t", str(timeout), service]
        result = self.compose(*args)
        if result.returncode != 0:
            raise Failed(f"Stopping {service} failed; refusing to migrate while it may write.")

    def up(self, service: str, *, profile: str | None = None) -> None:
        args = (["--profile", profile] if profile else []) + [
            "up", "-d", "--no-build", "--wait", service]
        result = self.compose(*args)
        if result.returncode != 0:
            raise Failed(f"Starting {service} failed; the database is already on the new schema.")

    def one_off(self, *command: str) -> str:
        """Run a command in a throwaway container from the new image."""
        result = self.compose("run", "--rm", "--no-deps", "resolver", *command, capture=True)
        if result.returncode != 0:
            raise Failed(
                "The command failed inside the new image:\n"
                + (result.stdout or "").strip()[-2000:]
            )
        return result.stdout or ""

    def schema_status(self) -> str:
        return self.one_off("python3", "migrate_db.py", "status")

    def apply_migrations(self) -> None:
        self.one_off("python3", "migrate_db.py", "apply")

    def container_image(self, service: str, *, profile: str | None = None) -> str:
        args = (["--profile", profile] if profile else []) + ["ps", "-q", service]
        result = self.compose(*args, capture=True)
        container = (result.stdout or "").strip().splitlines()
        if not container:
            return ""
        inspect = self._run([self.docker_bin, "inspect", "--format", "{{.Image}}", container[0]],
                            capture=True)
        return (inspect.stdout or "").strip().splitlines()[0] if inspect.returncode == 0 else ""


class DeploySequence:
    """The ordered deploy, with every effect injected so the order can be tested."""

    def __init__(self, docker, *, version: str, confirm_upgrade: bool = False,
                 use_standby: bool = True, pause: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print):
        self.docker = docker
        self.version = version
        self.confirm_upgrade = confirm_upgrade
        self.use_standby = use_standby
        self.pause = pause
        self.log = log
        self.evidence: dict[str, str] = {}

    def run(self) -> dict:
        self.log(f"Deploying Adult Hub {self.version}")
        self.docker.build()
        expected = {
            "resolver": self.docker.image_id(f"adult-hub-resolver:{self.version}"),
            "sync": self.docker.image_id(f"adult-hub-sync:{self.version}"),
        }
        self.evidence["images"] = ", ".join(f"{name}={image[:19]}" for name, image in expected.items())

        self.log("Stopping every writer before the schema is read or changed…")
        self.docker.stop("sync", timeout=240)
        self.docker.stop("resolver", timeout=30)
        if self.use_standby:
            self.docker.stop("resolver-standby", timeout=30, profile="deploy")
        still_running = self._still_running()
        if still_running:
            raise Refused(
                "These services are still running after `stop`, so an old process could keep "
                "writing through the migration: " + ", ".join(still_running) + ".\n"
                "Remove them (`docker compose rm -f <service>`) or make them stop, then repeat.\n"
                + STOP_INSTRUCTIONS
            )

        self.log("Reading the schema with the new image…")
        plan = parse_status(self.docker.schema_status())
        self.evidence["schema_before"] = f"{plan.state} (version {plan.current}, latest {plan.latest})"
        self.log(f"  schema: {plan.state} (version {plan.current}, latest {plan.latest})")

        if plan.refuses:
            raise Refused(
                f"The database reports {plan.state} schema history at version {plan.current}, "
                f"and this release ends at {plan.latest}.\n" + STOP_INSTRUCTIONS
            )
        if plan.needs_migration:
            if plan.state == "behind" and not self.confirm_upgrade:
                raise Refused(BACKUP_INSTRUCTIONS.format(current=plan.current, latest=plan.latest))
            self.log(f"Applying migrations {plan.current} -> {plan.latest}…")
            try:
                self.docker.apply_migrations()
            except Failed as exc:
                raise Failed(
                    "The migrator failed. Every step runs in one transaction, so the schema is "
                    f"unchanged at {plan.current} and the services stay stopped; nothing was "
                    "started.\n" + str(exc) + "\n" + STOP_INSTRUCTIONS
                ) from exc
            after = parse_status(self.docker.schema_status())
            self.evidence["schema_after"] = f"{after.state} (version {after.current})"
            if after.state != "current":
                raise Failed(
                    f"The migration did not finish: the database reports {after.state} "
                    f"(version {after.current}) after applying.\n"
                    "The services stay stopped. Read the migrator output above; if a step failed "
                    "it rolled back and the schema is unchanged, so fix the cause and repeat. "
                    "Do not start an older release against this database and do not edit "
                    "schema_migrations by hand."
                )
            self.log(f"  schema is now {after.current}")

        self._start(expected)
        self.evidence["schema"] = str(parse_status(self.docker.schema_status()).current)
        return self.evidence

    def _still_running(self) -> list[str]:
        running = []
        if self.docker.running("sync"):
            running.append("sync")
        if self.docker.running("resolver"):
            running.append("resolver")
        if self.use_standby and self.docker.running("resolver-standby", profile="deploy"):
            running.append("resolver-standby")
        return running

    def _start(self, expected: dict[str, str]) -> None:
        if self.use_standby:
            self.log("Starting the standby with the new image…")
            self.docker.up("resolver-standby", profile="deploy")
            self._verify_image("resolver-standby", expected["resolver"], profile="deploy")
            # Caddy probes the standby every 2 s; let it mark the upstream healthy.
            self.pause(4)
        self.log("Starting the resolver with the new image…")
        self.docker.up("resolver")
        self._verify_image("resolver", expected["resolver"])
        self.pause(4)
        self.log("Starting sync with the new image…")
        self.docker.up("sync")
        self._verify_image("sync", expected["sync"])
        if self.use_standby:
            self.docker.stop("resolver-standby", timeout=30, profile="deploy")
        self.log(
            "Services are up. Catalog automation keeps whatever state it had; check it with\n"
            "  docker compose exec sync python3 tools/catalog_automation.py --status\n"
            "and stop it during the verification window with --stop --actor <you> --reason <why>."
        )

    def _verify_image(self, service: str, expected: str, *, profile: str | None = None) -> None:
        actual = self.docker.container_image(service, profile=profile)
        self.evidence[f"{service}_image"] = actual[:19] if actual else "missing"
        if not actual or actual != expected:
            raise Failed(
                f"{service} is not running the image this deploy built "
                f"(container {actual[:19] or 'missing'} vs built {expected[:19]}). "
                "An old container may have been left in place; stop and remove it, then repeat."
            )


def main(argv: Iterable[str] | None = None) -> int:  # pragma: no cover - wiring only
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="Checkout directory holding VERSION")
    parser.add_argument("--no-standby", action="store_true",
                        help="Skip resolver-standby (no deploy profile)")
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = Path(args.root).resolve()
    try:
        version = read_version(root, os.environ.get("APP_VERSION"))
        docker = Docker(root)
        sequence = DeploySequence(
            docker, version=version,
            confirm_upgrade=os.environ.get("CONFIRM_SCHEMA_UPGRADE") == "1",
            use_standby=not args.no_standby,
        )
        sequence.run()
    except Refused as exc:
        sys.stderr.write(f"\n[REFUSED] {exc}\n")
        return exc.exit_code
    except Failed as exc:
        sys.stderr.write(f"\n[FAILED] {exc}\n")
        return exc.exit_code
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - wiring only
    raise SystemExit(main())

# Pin the tested Python release and image digest; update after dependency tests.
FROM python:3.15.3-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017

WORKDIR /app

ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Scheduled database backups and their restore test use pg_dump/pg_restore.
# Pin the PostgreSQL 19 client the server runs, not Debian Bookworm's older one.
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl gnupg git \
    && install -d /usr/share/keyrings \
    && curl -fsSL --retry 5 --retry-all-errors --retry-delay 5 https://www.postgresql.org/media/keys/ACCC4CF8.asc \
       | gpg --dearmor -o /usr/share/keyrings/postgresql.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/postgresql.gpg] https://apt.postgresql.org/pub/repos/apt bookworm-pgdg main" \
       > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client-19 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Install the fully pinned sync dependency set, including the shared
# package's runtime dependencies, before installing the local package itself.
# The PyPI set is hash-verified; the one git dependency is content-pinned by
# its immutable commit instead (pip cannot hash-verify VCS requirements).
COPY sync/requirements-git.txt ./
RUN pip install --no-cache-dir --no-deps -r requirements-git.txt
COPY sync/requirements.lock ./requirements.lock
RUN pip install --no-cache-dir --require-hashes -r requirements.lock
COPY common/ ./common/
RUN pip install --no-cache-dir --no-deps ./common

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
LABEL org.opencontainers.image.version=${APP_VERSION}
COPY VERSION /opt/adult-hub/VERSION
COPY sync/ ./sync/
COPY resolver/ ./resolver/
COPY backup_db.py restore_db.py ./
# Operator tools that the documentation promises must exist in the image, not
# only in a host checkout: the emergency stop has to work when the panel and
# the services are the reason you are at a shell.
COPY tools/__init__.py ./tools/__init__.py
COPY tools/catalog_automation.py ./tools/catalog_automation.py
COPY tools/face_cast_control.py ./tools/face_cast_control.py
COPY tools/apply_approved_cast.py ./tools/apply_approved_cast.py
COPY tools/scene_credit_claims.py ./tools/scene_credit_claims.py
COPY tools/undo_performer_merge.py ./tools/undo_performer_merge.py
COPY tools/benchmark_catalog_search.py ./tools/benchmark_catalog_search.py
COPY tools/backfill_telegram_file_sizes.py ./tools/backfill_telegram_file_sizes.py
COPY tools/download_performer_artwork.py ./tools/download_performer_artwork.py
COPY tools/cleanup_dead_streams.py ./tools/cleanup_dead_streams.py
# Same reason as in the resolver image: the queue plan, the cover wave and the moment
# report have to run against the production register, not against a host checkout
# with its own second budget.
COPY tools/face_only_analysis.py ./tools/face_only_analysis.py
COPY tools/plan_phash_backfill.py ./tools/plan_phash_backfill.py
COPY tools/cover_priority_exec.py ./tools/cover_priority_exec.py
COPY tools/cover_useful_hint.py ./tools/cover_useful_hint.py
COPY tools/report_face_moment_gain.py ./tools/report_face_moment_gain.py
COPY tools/report_playback_measurement.py ./tools/report_playback_measurement.py
# Read-only and offline: it runs from either image against a copied log file.
COPY tools/mp4_view_canary.py ./tools/mp4_view_canary.py
COPY tools/verify_shadow_trial.py ./tools/verify_shadow_trial.py
# The dry-run diagnostic has to answer from the container an operator is already in:
# it is read-only, it ships no writer, and the admin panel is often the thing that is
# unavailable when the question is asked.
COPY tools/face_cast_dry_run.py ./tools/face_cast_dry_run.py

# Run as non-root: /data and /cache are volume-mounted read-write in
# compose, so they are writable for appuser (the database lives in Postgres).
RUN useradd -m -u 10000 appuser && mkdir -p /cache /data && chown -R appuser /app /cache
USER appuser

CMD ["python", "-m", "sync.runner"]

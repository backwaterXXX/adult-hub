"""Report damaged performer identities and lost credits in the catalog.

The resolver has been repaired by hand for the same two kinds of damage: one
performer stored under two source identities (``fansdb:`` by name match,
``stashdb:`` by alias) and credit strings that keep a studio label glued to the
name. Both are silent until someone counts videos, so this module turns them
into a report the running worker can produce on a schedule as well as on
demand.

Every check is read-only and returns a count plus a sample.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from common import db
from common import performer_photos as performer_photo_files
from common.cast_corrections import load_confirmed_aliases
from common.performer_catalog import normalize_name
from common.performer_identity_links import (
    CROSS_SOURCES,
    LINK_KINDS,
    LINK_TABLE,
    POLARITY_CONTRADICTS,
    STATUS_CONFIRMED,
    STATUS_PROPOSED,
    pair_key,
    provider_of,
    table_exists,
)
from common.performers import (is_known_non_performer_label, is_non_performer_name,
                               strip_studio_prefix)

ERROR = "error"
WARNING = "warning"
INFO = "info"

DEFAULT_MAX_AGE_HOURS = 48

# What a reported split is known *from*, and what that leaves to do. A group is
# labelled, never dropped: `duplicate_identities` keeps its severity, its count
# and its place in the gate whatever a group reads as, so an unproven pair can
# not be folded into a clean report and a proven one can not be quieted.
#
# The labels are read per pair and only then gathered into one word for the group,
# because a group of three rows is not one verdict: a contradiction between A and B
# says nothing about C, and a proof about A and B says nothing about C either.
BASIS_CONFIRMED_DUPLICATE = "confirmed_duplicate"
BASIS_CONFIRMED_DISTINCT = "confirmed_distinct"
BASIS_CHECKED_ALIAS = "checked_alias"
BASIS_NO_EVIDENCE = "no_evidence"
# A live `contradicts` row that nobody confirmed. The attribution gate blocks on it
# (``load_link_state`` counts proposed counter-evidence), so the pair is not mergeable
# - but no person has answered "same person or not" either, so it is not proof.
BASIS_CONTRADICTION_HOLD = "contradiction_hold"
# Confirmed proof with a live counter-claim on top of it: the gate holds the peer as
# contradicted and will not release the link, so sending the operator to merge here
# would recommend the opposite of what the running system does.
BASIS_MERGE_HOLD = "merge_hold"
# The pairs of this group answer differently, so no single word covers the group and
# the work is per pair: read `pairs`.
BASIS_MIXED = "mixed"
# The claims table is not in this schema: the audit could not look, which is not
# the same statement as "nothing proves it".
BASIS_NOT_EVALUATED = "not_evaluated"

BASIS_ORDER = (BASIS_CONFIRMED_DUPLICATE, BASIS_MIXED, BASIS_CHECKED_ALIAS,
               BASIS_CONFIRMED_DISTINCT, BASIS_MERGE_HOLD, BASIS_CONTRADICTION_HOLD,
               BASIS_NO_EVIDENCE, BASIS_NOT_EVALUATED)

#: The assigned further path, so a repeated collision stops being re-derived by
#: hand on every run. None of these paths is a write this report performs.
BASIS_PATH = {
    BASIS_CONFIRMED_DUPLICATE: "operator merge or deactivation of one id",
    BASIS_MIXED: "one word per pair: act on the pairs, not on the group",
    BASIS_CHECKED_ALIAS: "existing approved-alias path (canonical_credit_spelling)",
    BASIS_CONFIRMED_DISTINCT: "no merge; two people share a spelling",
    BASIS_MERGE_HOLD: "no merge while the gate blocks; a person settles the pair first",
    BASIS_CONTRADICTION_HOLD: "no merge; an unconfirmed counter-claim blocks the gate",
    BASIS_NO_EVIDENCE: "left separate; closes on a data change (source id in cast, "
                       "or the catalog learning the name)",
    BASIS_NOT_EVALUATED: "re-check once performer_identity_links exists",
}


def _check(key: str, title: str, severity: str, count: int, details: list[dict],
           note: str = "") -> dict:
    entry = {"key": key, "title": title, "severity": severity, "count": count,
             "details": details}
    if note:
        entry["note"] = note
    return entry


def _identity_claims(conn, ids: set) -> dict | None:
    """What the persisted claims say about pairs among these catalogue rows, in one read.

    ``None`` when this schema has no claims table, so the caller says it could not
    check instead of claiming it checked and found nothing. The predicates are
    :func:`common.performer_identity_links.load_link_state`'s own, because a report
    that reads differently would recommend what the running gate refuses: live means
    ``confirmed`` *or* ``proposed``, every live ``contradicts`` row blocks (acquisition
    only ever proposes, and a proposed contradiction blocks until a person settles it),
    while positive proof needs a confirmed id-level kind joining the two audited
    providers. A ``retracted`` row is read by neither. Nothing here decides a claim.
    """
    if not table_exists(conn, LINK_TABLE):
        return None
    proven: set[tuple[str, str]] = set()
    contradicted: set[tuple[str, str]] = set()
    refuted: set[tuple[str, str]] = set()
    if ids:
        ordered = sorted(ids)
        rows = conn.execute(f"""
            SELECT left_performer_id, right_performer_id, polarity, status, evidence_kind
            FROM {LINK_TABLE}
            WHERE status = ANY(%s)
              AND (left_performer_id = ANY(%s) OR right_performer_id = ANY(%s))
            ORDER BY link_id
        """, ([STATUS_CONFIRMED, STATUS_PROPOSED], ordered, ordered)).fetchall()
        for left, right, polarity, status, kind in rows:
            pair = pair_key(str(left), str(right))
            if str(polarity) == POLARITY_CONTRADICTS:
                contradicted.add(pair)
                if str(status) == STATUS_CONFIRMED:
                    refuted.add(pair)
            elif (str(status) == STATUS_CONFIRMED
                  and str(kind) in LINK_KINDS - {"scene_co_credit"}
                  and {provider_of(pair[0]), provider_of(pair[1])} == CROSS_SOURCES):
                proven.add(pair)
    return {"proven": proven, "contradicted": contradicted, "refuted": refuted}


def _member_pairs(group: dict) -> list[tuple[str, str]]:
    """Every pair of distinct ids this reported group holds, in a fixed order."""
    members = sorted({str(one["id"]) for one in group["identities"]})
    return [pair_key(left, right)
            for index, left in enumerate(members) for right in members[index + 1:]]


def _claimable(pair: tuple[str, str]) -> bool:
    """Whether any claim can exist about this pair, let alone a confirmed one.

    ``performer_identity_links`` stores ``provider_pair`` as two provider labels and
    its check refuses a pair of one provider, so a same-provider pair has no evidence
    to wait for: the report leaves it unproven instead of inventing a verdict for it.
    """
    return provider_of(pair[0]) != provider_of(pair[1])


def _accepted_alias_owners(conn, keys: set) -> dict[str, str]:
    """Which reported name keys the spelling correction really resolves, and to whom.

    This is the correction's own function, not a narrower copy of it: a
    ``reviewed`` alias on one side of the collision is still dropped when another
    active catalogue row spells itself that name, or when its owner's canonical
    spelling is not unique. Naming ``canonical_credit_spelling`` for such an alias
    pointed at a path that refuses it (rev837 P1-3), so the label now asks the path
    itself and can not drift from it. Costs one catalogue read per report.
    """
    if not keys:
        return {}
    if not (table_exists(conn, "performer_catalog")
            and table_exists(conn, "performer_catalog_aliases")):
        return {}
    index = load_confirmed_aliases(conn)
    return {key: str(index[key]["performer_id"]) for key in keys if key in index}


def _pair_basis(pair: tuple[str, str], claims: dict) -> str:
    """One verdict for one pair, and only from what that pair persists.

    Counter-evidence is read first, the way ``_base_verdict`` in
    :mod:`common.identity_links` orders it. A confirmed contradiction is somebody's
    answer, so it says *distinct*; a contradiction nobody confirmed is not an answer,
    so it holds rather than proves - and it holds over a confirmed proof, because that
    is what the live gate does with it.
    """
    if pair in claims["refuted"]:
        return BASIS_CONFIRMED_DISTINCT
    if pair in claims["contradicted"]:
        return BASIS_MERGE_HOLD if pair in claims["proven"] else BASIS_CONTRADICTION_HOLD
    if pair in claims["proven"]:
        return BASIS_CONFIRMED_DUPLICATE
    return BASIS_NO_EVIDENCE


def _group_basis(group: dict, claims: dict, aliases: dict) -> str:
    """One word for the group, used only when one word covers every pair of it.

    ``confirmed_duplicate`` needs each claimable pair of the group proven, so the
    report closes no transitive gap and never folds an unclaimed member into a split
    somebody confirmed: proof about A and B says nothing about C, since a name is not
    evidence of identity here (:mod:`common.identity_links`), and the group label is
    not allowed to be worth more than the pairs under it.
    """
    labels = [_pair_basis(pair, claims) for pair in _member_pairs(group) if _claimable(pair)]
    if not labels:
        return BASIS_CHECKED_ALIAS if _alias_holder(group, aliases) else BASIS_NO_EVIDENCE
    if len(set(labels)) > 1:
        return BASIS_MIXED
    only = labels[0]
    if only == BASIS_NO_EVIDENCE and _alias_holder(group, aliases):
        return BASIS_CHECKED_ALIAS
    return only


def _alias_holder(group: dict, aliases: dict) -> str | None:
    """The row a checked spelling points at, when this group holds it."""
    holder = aliases.get(normalize_name(str(group["name"])))
    members = {str(one["id"]) for one in group["identities"]}
    return holder if holder in members else None


def _duplicate_identities(conn, limit: int) -> dict:
    """One multi-word name stored under more than one canonical id.

    Mononyms are left out on purpose: ``Angel`` and ``Kris`` are different
    people sharing a short name, while a two-word name repeating across ids is
    the split that ``merge_performer_names.py --unify-split-identities`` fixes.

    A repeated name is a name collision; it is not by itself evidence of one
    identity, and the rest of the system says so in two places
    (:mod:`common.identity_links` - "a name, alias or face match never does";
    ``review.name_ambiguous`` in :mod:`common.automation`). So every group carries
    ``pairs`` - one ``basis`` per pair, from the persisted, reversible claims about
    that pair - plus a group ``basis`` that only says what all of them agree on, and
    a ``note`` that counts both levels. Reading them costs a fixed few indexed
    SELECTs per report whatever the number of groups; nothing is cached, so a
    retracted claim stops changing the label on the next run, and no group is ever
    excluded for good. Labelling is all this does: it closes no group by itself,
    merges nobody, and leaves the gate exactly where the operator put it.
    """
    rows = conn.execute("""
        SELECT canonical_name, canonical_id, video_count
        FROM performer_stats
        WHERE array_length(string_to_array(btrim(canonical_name), ' '), 1) > 1
        ORDER BY canonical_name, canonical_id
    """).fetchall()
    grouped: dict[str, dict] = {}
    for name, canonical_id, videos in rows:
        entry = grouped.setdefault(name.lower(), {"name": name, "identities": []})
        entry["identities"].append({"id": canonical_id, "videos": int(videos)})
    split = [item for item in grouped.values() if len(item["identities"]) > 1]
    split.sort(key=lambda item: -sum(one["videos"] for one in item["identities"]))
    ids = {str(one["id"]) for item in split for one in item["identities"]}
    claims = _identity_claims(conn, ids)
    keys = {normalize_name(str(item["name"])) for item in split}
    aliases = _accepted_alias_owners(conn, keys)
    groups: dict[str, int] = {}
    pair_counts: dict[str, int] = {}
    for item in split:
        members = _member_pairs(item) if claims is not None else []
        item["pairs"] = [{"ids": list(pair), "basis": _pair_basis(pair, claims)}
                         for pair in members]
        basis = (BASIS_NOT_EVALUATED if claims is None
                 else _group_basis(item, claims, aliases))
        item["basis"] = basis
        groups[basis] = groups.get(basis, 0) + 1
        for row in item["pairs"]:
            pair_counts[row["basis"]] = pair_counts.get(row["basis"], 0) + 1
    note = "; ".join(f"{basis}={groups[basis]} ({BASIS_PATH[basis]})"
                     for basis in BASIS_ORDER if basis in groups)
    if pair_counts:
        counted = ", ".join(f"{basis}={pair_counts[basis]}"
                            for basis in BASIS_ORDER if basis in pair_counts)
        note += f"; pairs: {counted}"
    return _check("duplicate_identities", "Performers split across two identities", ERROR,
                  len(split), split[:limit], note=note)


def _studio_prefixed_names(conn, limit: int) -> dict:
    rows = conn.execute(
        "SELECT canonical_name FROM performer_stats ORDER BY canonical_name").fetchall()
    hits = []
    for (name,) in rows:
        stripped = strip_studio_prefix(name)
        if stripped != name:
            hits.append({"name": name, "suggested": stripped})
    return _check("studio_prefixed_names", "Performer names carrying a studio label", ERROR,
                  len(hits), hits[:limit])


def _known_names(conn) -> set[str]:
    """Names some active profile claims, keyed the way the reader compares them.

    A credit is claimed when ``_performers_lateral_sql`` in
    :mod:`resolver.client_catalog` would bind it: ``lower(pc.name)`` of an ``active``
    catalogue row, or ``lower(a.alias)`` of an ``approved`` alias whose owner is
    ``active``. Both keys are asked of those two tables rather than inferred from a
    nightly snapshot, because ``performer_stats`` only describes films that were
    publishable while it was built - so a cast written after it, or a profile holding
    no published film of its own, reads here as damage while the live page shows the
    credit under a real profile id. The snapshot branches stay: they are the only
    claim on synthetic and catalogue-less rows. The alias branch used to read
    ``performer_catalog_aliases.normalized``, which is ``normalize_name(alias)`` -
    letters and digits, spaces removed - so it could never equal a multi-word credit:
    for exactly the aliases a person approved by hand it claimed nothing.
    """
    known: set[str] = set()
    for name, search_names in conn.execute(
            "SELECT canonical_name, search_names FROM performer_stats").fetchall():
        known.add((name or "").strip().lower())
        for alias in search_names or ():
            known.add(alias.strip().lower())
    if table_exists(conn, "performer_catalog"):
        for (key,) in conn.execute(
                "SELECT lower(name) FROM performer_catalog WHERE active").fetchall():
            if key:
                known.add(key)
        if table_exists(conn, "performer_catalog_aliases"):
            for (key,) in conn.execute(
                    "SELECT lower(a.alias) FROM performer_catalog_aliases a"
                    " JOIN performer_catalog pc ON pc.id = a.performer_id"
                    " WHERE a.approved AND pc.active").fetchall():
                if key:
                    known.add(key)
    return known


def _published_films(conn) -> str:
    """SQL predicate: a film the catalog can show a performer page for.

    ``resolver.client_catalog._build_visibility_conditions`` owns the full
    contract and has seven groups; this repeats groups 1-4, the ones that are
    intrinsic to the film and hide it from every reader at once (active loser of
    a duplicate decision, ``playable``, ``duration``, dead streams). Groups 5-7
    hide a film through operator configuration (disabled, hidden or withdrawn
    channels, quarantine) and flip without any catalog change, so they stay out:
    a credit they hide is still counted by ``unresolved_credits``, never dropped.
    ``common`` must not import ``resolver``, so these clauses are pinned one per
    test in ``tests/test_catalog_audit.py``.

    ``video_performers`` has one row per film and name (``video_performers_pkey``)
    and cannot outlive its film (``video_performers_video_id_fkey``, ON DELETE
    CASCADE), so a counted credit is exactly one film.
    """
    tables = set(db.table_names(conn))
    clauses = [
        "COALESCE(v.playable, 1) <> 0",
        "(v.duration IS NULL OR v.duration > 0)",
    ]
    if "video_duplicate_decisions" in tables:
        clauses.append(
            "NOT EXISTS (SELECT 1 FROM video_duplicate_decisions d"
            " WHERE d.loser_id = v.id AND d.state = 'active')"
        )
    if "dead_streams" in tables:
        clauses.append("NOT EXISTS (SELECT 1 FROM dead_streams ds WHERE ds.video_id = v.id)")
    return " AND ".join(clauses)


def _unclaimed_credits(conn) -> tuple[list[dict], list[dict]]:
    """Split unclaimed credits into ``(published, inactive)`` in one pass.

    Both lists hold names the audit accepts as a person: unknown to
    ``performer_stats`` and free of studio/channel labels. A published credit is
    damage a profile refused; an inactive one sits on a film the catalog does not
    publish, so no page could ever have shown it. One name may appear in both
    lists, with the film count of each side.
    """
    known = _known_names(conn)
    published = _published_films(conn)
    rows = conn.execute(f"""
        WITH credits AS (
            SELECT btrim(vp.performer_name) AS name,
                   (v.id IS NOT NULL AND {published}) AS is_published
            FROM video_performers vp
            LEFT JOIN videos v ON v.id = vp.video_id
        )
        SELECT name,
               count(*) FILTER (WHERE is_published) AS films,
               count(*) FILTER (WHERE NOT is_published) AS inactive_films
        FROM credits WHERE name <> ''
        GROUP BY 1
        ORDER BY films DESC, name
    """).fetchall()
    published_rows: list[dict] = []
    inactive_rows: list[dict] = []
    for name, films, inactive_films in rows:
        if (not name or name.lower() in known or is_non_performer_name(name)
                or is_known_non_performer_label(name)):
            continue
        if films:
            published_rows.append({"name": name, "videos": int(films)})
        if inactive_films:
            inactive_rows.append({"name": name, "videos": int(inactive_films)})
    return published_rows, inactive_rows


def _unresolved_credits(conn, limit: int) -> tuple[dict, dict]:
    """Credits no performer profile claims, and the inactive ones kept countable.

    ``performer_stats`` describes published films only, so comparing it against
    every ``video_performers`` row used to report credits of hidden duplicates,
    unplayable files and dead streams as damage the resolver could repair. They
    are their own check now, INFO so the gate stays where the operator put it,
    and never only prose in a note.
    """
    published, inactive = _unclaimed_credits(conn)
    lost = sum(one["videos"] for one in published)
    inactive_credits = sum(one["videos"] for one in inactive)
    note = f"{lost} video credit(s) affected"
    inactive_note = ""
    if inactive:
        published_names = {one["name"] for one in published}
        hidden = sum(1 for one in inactive if one["name"] not in published_names)
        note += (f"; {inactive_credits} credit(s) on {len(inactive)} name(s) of films the"
                 " catalog does not publish are counted by unresolved_credits_inactive")
        inactive_note = (f"{inactive_credits} credit(s) on {len(inactive)} name(s);"
                         f" {hidden} name(s) have no published film at all")
    return (
        _check("unresolved_credits", "Credits no performer profile claims", WARNING,
               len(published), published[:limit], note=note),
        _check("unresolved_credits_inactive",
               "Unclaimed credits on films the catalog does not publish", INFO,
               len(inactive), inactive[:limit], note=inactive_note),
    )


def _missing_photo_reason(
    name: str,
    flag: bool,
    index: dict,
    root: Path,
    ready: bool,
    conflicts: set[str],
    fallback_dir_cache: dict,
) -> str | None:
    lower = name.lower()
    if lower in conflicts:
        return "identity_conflict"
    if not ready:
        # Without a readable mount we cannot verify local files; preserve the
        # legacy flag based count instead of marking every profile missing.
        return "unverifiable" if flag else "no_artwork"
    resources = performer_photo_files.displayable_resources(index, name)
    if not resources:
        resources = performer_photo_files.fallback_displayable_resources(
            root, name, fallback_dir_cache, resolved_root=True,
        )
    if resources:
        return None
    if flag:
        return "unavailable_despite_flag"
    return "non_displayable_entries" if index.get(lower) else "no_artwork"


def _missing_photos(conn, limit: int, media_root=None) -> dict:
    """Profiles without a displayable local artwork, with indistinguishable reasons.

    The old query only counted ``NOT has_photo``, so an entry whose flag was true
    but pointed at a URL/missing file was invisible.  Categories are reported in
    the note and per-detail ``reason`` while the check stays INFO: artwork is an
    optional enrichment, not a mandatory intervention.
    """
    root = (
        Path(media_root).resolve()
        if media_root is not None
        else performer_photo_files.current_media_root()
    )
    ready = performer_photo_files.media_root_ready(root)
    tables = set(db.table_names(conn))
    profile_rows = conn.execute("""
        SELECT canonical_id, canonical_name, video_count, has_photo
        FROM performer_stats
        ORDER BY video_count DESC, canonical_name, canonical_id
    """).fetchall()
    names = [str(row[1] or "").strip() for row in profile_rows]
    if "performer_photos" in tables:
        index = performer_photo_files.load_photo_index(conn, None, root, verify_files=ready)
    else:
        index = {}
    shared_conflicts = performer_photo_files.shared_canonical_conflicts(conn, tables, names)
    name_only = [
        str(row[1] or "").strip() for row in profile_rows
        if str(row[0] or "").startswith("name:")
    ]
    alias_conflicts = (
        performer_photo_files.conflicting_alias_names(conn, tables, name_only)
        if name_only else set()
    )
    conflicts = shared_conflicts | alias_conflicts

    counts = {
        "no_artwork": 0,
        "non_displayable_entries": 0,
        "unavailable_despite_flag": 0,
        "identity_conflict": 0,
        "unverifiable": 0,
    }
    flagged_total = 0
    issues = []
    fallback_dir_cache: dict[Path, tuple[str, object]] = {}
    for canonical_id, raw_name, videos, has_photo in profile_rows:
        name = str(raw_name or "").strip()
        flag = bool(has_photo)
        reason = _missing_photo_reason(
            name, flag, index, root, ready, conflicts, fallback_dir_cache,
        )
        if reason is None:
            continue
        if reason == "unverifiable":
            counts["unverifiable"] += 1
            continue
        counts[reason] += 1
        issues.append({
            "name": name,
            "videos": int(videos),
            "reason": reason,
        })
        if flag:
            flagged_total += 1
    total = len(issues)
    note = (
        "Breakdown: no_artwork={no_artwork}, non_displayable_entries={non_displayable_entries}, "
        "unavailable_despite_flag={unavailable_despite_flag}, identity_conflict={identity_conflict}, "
        "unverifiable={unverifiable}; media_root={state}; flagged_present={flagged}"
    ).format(
        **counts,
        state="ready" if ready else "unverified",
        flagged=flagged_total,
    )
    return _check(
        "missing_photos",
        "Performers without artwork",
        INFO,
        total,
        issues[:max(1, limit)],
        note=note,
    )


def _as_datetime(value) -> datetime:
    """``common.db`` exposes timestamptz columns as epoch seconds."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(float(value), tz=timezone.utc)


def _stats_freshness(conn, max_age_hours: int) -> dict:
    """``performer_stats`` is a materialized snapshot; stale rows hide fixes."""
    meta = conn.execute(
        "SELECT refreshed_at, row_count FROM performer_stats_meta").fetchone()
    actual = int(conn.execute("SELECT count(*) FROM performer_stats").fetchone()[0])
    if not meta or not meta[0]:
        return _check("stats_freshness", "Performer stats snapshot freshness", WARNING, 1,
                      [{"problem": "performer_stats was never refreshed"}])
    refreshed_at = _as_datetime(meta[0])
    age_hours = (datetime.now(timezone.utc) - refreshed_at).total_seconds() / 3600
    problems = []
    if age_hours > max_age_hours:
        problems.append({"problem": "snapshot is stale",
                         "age_hours": round(age_hours, 1),
                         "max_age_hours": max_age_hours})
    if int(meta[1]) != actual:
        problems.append({"problem": "row_count disagrees with the table",
                         "row_count": int(meta[1]), "rows": actual})
    return _check("stats_freshness", "Performer stats snapshot freshness", WARNING,
                  len(problems), problems)


def build_report(conn, limit: int = 10, max_age_hours: int = DEFAULT_MAX_AGE_HOURS,
                 media_root=None) -> dict:
    credits, credits_inactive = _unresolved_credits(conn, limit)
    checks = [
        _duplicate_identities(conn, limit),
        _studio_prefixed_names(conn, limit),
        credits,
        credits_inactive,
        _missing_photos(conn, limit, media_root=media_root),
        _stats_freshness(conn, max_age_hours),
    ]
    failing = [one for one in checks
               if one["severity"] in (ERROR, WARNING) and one["count"] > 0]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "checks": checks,
        "failing": len(failing),
    }


def summary_line(report: dict) -> str:
    """One log line: the failing checks with their counts, and the inactive credits.

    The inactive counter is named even when nothing fails: it is excluded from the
    gate by severity, so a line that only counted ``failing`` would let it drop out
    of the worker log entirely.
    """
    inactive = next((one for one in report["checks"]
                     if one["key"] == "unresolved_credits_inactive"), None)
    tail = (f"; unresolved_credits_inactive={inactive['count']}"
            if inactive is not None and inactive["count"] else "")
    if not report["failing"]:
        return f"catalog audit: clean{tail}"
    parts = [f"{one['key']}={one['count']}" for one in report["checks"]
             if one["severity"] in (ERROR, WARNING) and one["count"] > 0]
    return (f"catalog audit: {report['failing']} check(s) need attention"
            f" ({', '.join(parts)}){tail}")



# --------------------------------------------------------------------------- #
# From a count to a fate: which films a failing check actually sits on
# --------------------------------------------------------------------------- #

#: The failing checks that name a film, and the cause a fate row carries for them. A
#: check missing here stays a count and a log line: an artwork INFO or the age of a
#: snapshot is not damage on an identifiable film, and inventing a subject for it would
#: be a guess dressed up as a decision.
FATE_CAUSES = {"duplicate_identities": "identity_split",
               "unresolved_credits": "credit_unclaimed"}

#: One keyset page of subjects, and the ceiling a caller may ask for.
MAX_SUBJECT_LIMIT = 100


def tracked_causes(report: dict) -> tuple[str, ...]:
    """Which causes the failing checks of one report stand for, in a fixed order.

    The gate is the one ``build_report`` already applies to ``failing`` - severity
    ``error``/``warning`` with a count above zero - so a check that stopped failing stops
    filing, and an INFO check (the inactive credits, missing artwork) never files a fate.
    """
    return tuple(FATE_CAUSES[one["key"]] for one in report["checks"]
                 if one["key"] in FATE_CAUSES
                 and one["severity"] in (ERROR, WARNING) and one["count"] > 0)


def failing_counts(report: dict) -> dict[str, int]:
    """How many groups/names the check behind each cause reported, keyed by cause.

    The fate row carries this number so a journal entry says which incident it belongs to
    instead of only naming the film: without it the row is a claim about a film that no
    audit produced.
    """
    return {FATE_CAUSES[one["key"]]: int(one["count"]) for one in report["checks"]
            if one["key"] in FATE_CAUSES and int(one["count"] or 0) > 0}


def _split_name_keys(conn) -> list[str]:
    """Spellings that answer to more than one canonical id, case- and space-folded.

    The same table and the same multi-word filter as ``_duplicate_identities``: a
    single-word name repeated across ids is two people sharing a short name, not a split.
    """
    return [str(row[0]) for row in conn.execute(
        "SELECT lower(btrim(canonical_name)) FROM performer_stats"
        " WHERE array_length(string_to_array(btrim(canonical_name), ' '), 1) > 1"
        " GROUP BY 1 HAVING count(DISTINCT canonical_id) > 1 ORDER BY 1").fetchall()]


def _unclaimed_name_keys(conn) -> list[str]:
    """The credit strings ``unresolved_credits`` counts, from the audit's own read.

    Asked of :func:`_unclaimed_credits` rather than re-derived here, so the fate and the
    counter cannot drift into two different populations.
    """
    return [str(one["name"]).lower() for one in _unclaimed_credits(conn)[0]]


def _cause_keys(conn, cause: str) -> list[str]:
    if cause == "identity_split":
        return _split_name_keys(conn)
    if cause == "credit_unclaimed":
        return _unclaimed_name_keys(conn)
    return []


def failure_subjects(conn, *, cause: str, after: str | None = None,
                     limit: int = 10) -> list[dict]:
    """The films this cause sits on, lowest id first, starting behind ``after``.

    One row per film, so the subject a fate names is ``(video_id, cause)``: two films
    carrying the same damage are two subjects, and one film carrying two kinds of damage
    is two subjects under two causes. The read is keyset-ordered on
    ``video_performers.video_id`` (the leading column of its primary key) instead of
    ``OFFSET``, so a page is an index range that stops where it said it stopped and the
    next pass resumes behind the film it reached instead of rereading the same head.
    ``_published_films`` keeps the read inside the films the catalog shows: filing a fate
    for damage no reader can see would be noise, and the audit still counts it.
    """
    keys = _cause_keys(conn, cause)
    if not keys:
        return []
    rows = conn.execute(
        "SELECT vp.video_id,"
        "       array_agg(btrim(vp.performer_name) ORDER BY btrim(vp.performer_name)) AS names"
        " FROM video_performers vp"
        " JOIN videos v ON v.id = vp.video_id"
        f" WHERE lower(btrim(vp.performer_name)) = ANY(%s) AND vp.video_id > %s"
        f"   AND {_published_films(conn)}"
        " GROUP BY vp.video_id ORDER BY vp.video_id LIMIT %s",
        (keys, str(after or ""), max(1, min(int(limit), MAX_SUBJECT_LIMIT)))).fetchall()
    return [{"video_id": str(row[0]), "cause": cause,
             "names": [str(one) for one in (row[1] or ())]} for row in rows]

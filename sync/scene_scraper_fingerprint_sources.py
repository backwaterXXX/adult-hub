"""External catalogue lookups by exact OSHASH and approximate PHASH."""

from __future__ import annotations

from typing import Any, Optional

from sync import scene_scrapers as _core


def search_tpdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[_core.ScrapedScene]:
    """Use ThePornDB's exact OSHASH endpoint and require a duration match."""
    token = (_core.os.environ.get("THEPORNDB_API_TOKEN", "").strip()
             or _core.os.environ.get("THEPORNDB_API_KEY", "").strip())
    client = http_client or _core.httpx
    if not token or client is None:
        return None
    response = _core.request_with_host_limit(
        client,
        "get",
        f"https://api.theporndb.net/scenes/hash/{fingerprint}",
        params={"type": "OSHASH"},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                 "User-Agent": _core.USER_AGENT},
        timeout=_core.DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    payload = response.json() if callable(getattr(response, "json", None)) else _core._decode_scene_payload(response)
    item = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(item, dict) or not str(item.get("title") or "").strip():
        return None
    site = item.get("site") if isinstance(item.get("site"), dict) else {}
    cast = item.get("performers") if isinstance(item.get("performers"), list) else []
    names = [str(person.get("name") or "").strip()
             for person in cast if isinstance(person, dict) and person.get("name")]
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    tag_names = [str(tag.get("name") or "").strip()
                 for tag in tags if isinstance(tag, dict) and tag.get("name")]
    image = item.get("poster_image") or item.get("image") or item.get("poster") or ""
    scene = _core.ScrapedScene(
        title=str(item.get("title") or "").strip(),
        plot=str(item.get("description") or "").strip(),
        date=str(item.get("date") or "")[:10],
        duration=int(item.get("duration") or 0),
        poster_url=str(image).strip(), performers=names, tags=tag_names,
        studio=str(site.get("name") or "").strip(),
        external_id=str(item.get("id") or item.get("_id") or ""),
        url=str(item.get("url") or "").strip(), confidence=1.0, source="theporndb:oshash",
    )
    if not _duration_matches(duration, scene.duration, duration_tolerance):
        return None
    return scene


def _duration_matches(
    source_duration: Optional[int], catalog_duration: Optional[int], tolerance: int,
) -> bool:
    """Require known, positive durations that agree within the configured tolerance."""
    try:
        source_seconds = int(source_duration or 0)
        catalog_seconds = int(catalog_duration or 0)
        max_delta = max(0, int(tolerance))
    except (TypeError, ValueError):
        return False
    return (
        source_seconds > 0
        and catalog_seconds > 0
        and abs(source_seconds - catalog_seconds) <= max_delta
    )


def search_stashdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[_core.ScrapedScene]:
    """Query StashDB by exact OSHASH, requiring duration and one unambiguous scene."""
    return _core._search_stashdb_scene_by_fingerprint(
        fingerprint, "OSHASH", http_client=http_client, duration=duration,
        duration_tolerance=duration_tolerance,
    )


def search_fansdb_scene_by_oshash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, duration_tolerance: int = 2,
) -> Optional[_core.ScrapedScene]:
    """Query FansDB by exact OSHASH, requiring duration and one unambiguous scene."""
    return _core._search_fansdb_scene_by_fingerprint(
        fingerprint, "OSHASH", http_client=http_client, duration=duration,
        duration_tolerance=duration_tolerance,
    )


def _stashdb_fingerprint_groups(fingerprint: str, algorithm: str, client: Any, token: str):
    return _stashbox_fingerprint_groups(
        fingerprint, algorithm, client, token,
        _core.os.environ.get("STASHDB_API_URL", "https://stashdb.org/graphql"),
    )


def _fansdb_fingerprint_groups(fingerprint: str, algorithm: str, client: Any, token: str):
    endpoint_url = _core.os.environ.get("FANSDB_API_URL", "https://fansdb.cc/graphql")
    query = """
    query FindScenesByFingerprint($fingerprints: [[FingerprintQueryInput!]!]!) {
      findScenesBySceneFingerprints(fingerprints: $fingerprints) {
        id title details date release_date duration
        studio { name }
        performers { performer { id name } }
        tags { name }
        images { url }
        urls { url }
        fingerprints { hash algorithm }
      }
    }
    """
    response = _core.request_with_host_limit(
        client,
        "post",
        endpoint_url,
        headers={"ApiKey": token, "Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": "AdultHubSync/1.0 (scene-fingerprint)"},
        json={"query": query,
              "variables": {"fingerprints": [[{"algorithm": algorithm, "hash": fingerprint}]]}},
        timeout=_core.DEFAULT_TIMEOUT,
    )
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    payload = response.json() if callable(getattr(response, "json", None)) else _core._decode_scene_payload(response)
    if not isinstance(payload, dict):
        raise RuntimeError("FansDB returned malformed fingerprint response: not a JSON object")
    if payload.get("errors"):
        raise RuntimeError(f"FansDB fingerprint lookup returned GraphQL errors: {payload['errors']}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("FansDB fingerprint response missing data object")
    if "findScenesBySceneFingerprints" not in data:
        raise RuntimeError("FansDB fingerprint response missing findScenesBySceneFingerprints")
    groups = data.get("findScenesBySceneFingerprints")
    if not isinstance(groups, list):
        raise RuntimeError("FansDB fingerprint response findScenesBySceneFingerprints is not a list")
    return groups


def _stashbox_fingerprint_groups(fingerprint: str, algorithm: str, client: Any, token: str, endpoint_url: str):
    """Ask a Stash-box instance (StashDB/FansDB) for scenes matching one fingerprint."""
    query = """
    query FindScenesByFingerprint($fingerprints: [[FingerprintQueryInput!]!]!) {
      findScenesBySceneFingerprints(fingerprints: $fingerprints) {
        id title details date release_date duration
        studio { name }
        performers { performer { id name } }
        tags { name }
        images { url }
        urls { url }
        fingerprints { hash algorithm }
      }
    }
    """
    response = _core.request_with_host_limit(
        client,
        "post",
        endpoint_url,
        headers={"ApiKey": token, "Accept": "application/json", "Content-Type": "application/json",
                 "User-Agent": "AdultHubSync/1.0 (scene-fingerprint)"},
        json={"query": query,
              "variables": {"fingerprints": [[{"algorithm": algorithm, "hash": fingerprint}]]}},
        timeout=_core.DEFAULT_TIMEOUT,
    )
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    payload = response.json() if callable(getattr(response, "json", None)) else _core._decode_scene_payload(response)
    return (((payload or {}).get("data") or {}).get("findScenesBySceneFingerprints")
            if isinstance(payload, dict) else None)


def _stashdb_match_distance(scene: dict, fingerprint: str, algorithm: str, max_distance: int) -> Optional[int]:
    """Hamming distance of a StashDB scene to the fingerprint, or None when it does not qualify."""
    distance = 0
    if algorithm == "PHASH":
        stored = scene.get("fingerprints") if isinstance(scene.get("fingerprints"), list) else []
        distances = [
            (int(str(fp.get("hash") or ""), 16) ^ int(fingerprint, 16)).bit_count()
            for fp in stored
            if isinstance(fp, dict)
            and str(fp.get("algorithm") or "").upper() == "PHASH"
            and _core.re.fullmatch(r"[0-9a-fA-F]{16}", str(fp.get("hash") or ""))
        ]
        if not distances:
            return None
        distance = min(distances)
        if distance > max_distance:
            return None
    return distance


def _stashdb_candidates(scenes: list, fingerprint: str, algorithm: str, *, max_distance: int,
                        duration: Optional[int], duration_tolerance: int,
                        observation: Optional[dict] = None) -> list:
    """Duration-compatible scenes within ``max_distance``.

    ``observation`` receives how close the catalogue came even when nothing
    qualifies: without that number nobody can tell whether the threshold is what
    rejects a film or whether the catalogue simply has no entry for it.
    """
    candidates = []
    for scene in scenes:
        if not isinstance(scene, dict) or not scene.get("title"):
            continue
        if not _duration_matches(duration, scene.get("duration"), duration_tolerance):
            if observation is not None:
                observation["duration_rejected"] = observation.get("duration_rejected", 0) + 1
            continue
        distance = _stashdb_match_distance(scene, fingerprint, algorithm, max_distance)
        if distance is None:
            if observation is not None:
                _note_closest(observation, _closest_distance(scene, fingerprint, algorithm))
            continue
        candidates.append((scene, distance))
    if observation is not None:
        observation["considered"] = observation.get("considered", 0) + len(scenes)
        for _scene, distance in candidates:
            _note_closest(observation, distance)
    return candidates


def _closest_distance(scene: dict, fingerprint: str, algorithm: str) -> Optional[int]:
    """Hamming distance ignoring the threshold, so a near miss stays visible."""
    if algorithm != "PHASH":
        return None
    stored = scene.get("fingerprints") if isinstance(scene.get("fingerprints"), list) else []
    distances = [
        (int(str(fp.get("hash") or ""), 16) ^ int(fingerprint, 16)).bit_count()
        for fp in stored
        if isinstance(fp, dict)
        and str(fp.get("algorithm") or "").upper() == "PHASH"
        and _core.re.fullmatch(r"[0-9a-fA-F]{16}", str(fp.get("hash") or ""))
    ]
    return min(distances) if distances else None


def _note_theporndb(observation: Optional[dict], scene: Optional[_core.ScrapedScene]) -> None:
    """ThePornDB answers by exact hash, so its verdict is only "present or not"."""
    if observation is not None:
        observation["theporndb"] = "hit" if scene is not None else "no_entry"


def _note_closest(observation: dict, distance: Optional[int]) -> None:
    if distance is None:
        return
    current = observation.get("closest_distance")
    if current is None or distance < current:
        observation["closest_distance"] = int(distance)


def _scraped_scene_from_stashbox(
    item: dict, algorithm: str, distance: int, *, source_prefix: str = "stashdb", base_url: str = "https://stashdb.org",
) -> _core.ScrapedScene:
    studio = item.get("studio") if isinstance(item.get("studio"), dict) else {}
    performers = item.get("performers") if isinstance(item.get("performers"), list) else []
    # Keep name and provider id paired: the credit is only as good as the position
    # the id was reported at, and a name alone cannot identify anyone.
    credits = [(person.get("performer") or {}) for person in performers
               if isinstance(person, dict) and isinstance(person.get("performer"), dict)]
    credited = [(str(perf.get("name") or "").strip(), str(perf.get("id") or "").strip())
                for perf in credits]
    credited = [(name, source_id) for name, source_id in credited if name]
    names = [name for name, _ in credited]
    performer_ids = [f"{source_prefix}:{source_id}" if source_id else ""
                     for _, source_id in credited]
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    images = item.get("images") if isinstance(item.get("images"), list) else []
    urls = item.get("urls") if isinstance(item.get("urls"), list) else []
    return _core.ScrapedScene(
        title=str(item.get("title") or "").strip(),
        plot=str(item.get("details") or "").strip(),
        date=str(item.get("release_date") or item.get("date") or "")[:10],
        duration=int(item.get("duration") or 0),
        poster_url=str((images[0] or {}).get("url") or "")
        if images and isinstance(images[0], dict) else "",
        performers=names,
        performer_ids=performer_ids,
        tags=[str(tag.get("name") or "").strip()
              for tag in tags if isinstance(tag, dict) and tag.get("name")],
        studio=str(studio.get("name") or "").strip(),
        external_id=str(item.get("id") or ""),
        url=f"{base_url}/scenes/{item['id']}" if item.get("id") else (str((urls[0] or {}).get("url") or "") if urls and isinstance(urls[0], dict) else ""),
        confidence=1.0 if algorithm == "OSHASH" else max(0.0, 1.0 - distance / 64),
        source=f"{source_prefix}:{algorithm.lower()}",
    )


def _scraped_scene_from_stashdb(item: dict, algorithm: str, distance: int) -> _core.ScrapedScene:
    return _scraped_scene_from_stashbox(item, algorithm, distance, source_prefix="stashdb", base_url="https://stashdb.org")


def _scraped_scene_from_fansdb(item: dict, algorithm: str, distance: int) -> _core.ScrapedScene:
    return _scraped_scene_from_stashbox(item, algorithm, distance, source_prefix="fansdb", base_url="https://fansdb.cc")


def search_stashdb_scene_by_fingerprint(
    fingerprint: str,
    algorithm: str,
    *,
    http_client: Optional[Any] = None,
    max_distance: int = 0,
    duration: Optional[int] = None,
    duration_tolerance: int = 2,
    observation: Optional[dict] = None,
) -> Optional[_core.ScrapedScene]:
    """Query StashDB by fingerprint and reject ambiguous or distant results."""
    token = (_core.os.environ.get("STASHDB_API_KEY", "").strip()
             or _core.os.environ.get("STASH_API_KEY", "").strip())
    client = http_client or _core.httpx
    if not token or client is None:
        return None
    groups = _stashdb_fingerprint_groups(fingerprint, algorithm, client, token)
    if not isinstance(groups, list) or not groups or not isinstance(groups[0], list):
        return None
    candidates = _stashdb_candidates(groups[0], fingerprint, algorithm, max_distance=max_distance,
                                     duration=duration, duration_tolerance=duration_tolerance,
                                     observation=observation)
    if len(candidates) != 1:
        if observation is not None:
            observation["ambiguous"] = len(candidates)
        return None
    item, distance = candidates[0]
    return _scraped_scene_from_stashdb(item, algorithm, distance)


def search_fansdb_scene_by_fingerprint(
    fingerprint: str,
    algorithm: str,
    *,
    http_client: Optional[Any] = None,
    max_distance: int = 0,
    duration: Optional[int] = None,
    duration_tolerance: int = 2,
    observation: Optional[dict] = None,
) -> Optional[_core.ScrapedScene]:
    """Query FansDB by fingerprint and reject ambiguous or distant results."""
    token = _core.os.environ.get("FANSDB_API_KEY", "").strip()
    client = http_client or _core.httpx
    if not token or client is None:
        return None
    try:
        groups = _fansdb_fingerprint_groups(fingerprint, algorithm, client, token)
    except Exception as exc:
        _core.record_fansdb_scene_attempt("error", error=exc)
        raise
    if not isinstance(groups, list) or not groups or not isinstance(groups[0], list):
        _core.record_fansdb_scene_attempt("no_match")
        return None
    candidates = _stashdb_candidates(groups[0], fingerprint, algorithm, max_distance=max_distance,
                                     duration=duration, duration_tolerance=duration_tolerance,
                                     observation=observation)
    if len(candidates) != 1:
        _core.record_fansdb_scene_attempt("no_match")
        return None
    item, distance = candidates[0]
    _core.record_fansdb_scene_attempt("matched")
    return _scraped_scene_from_fansdb(item, algorithm, distance)


def _theporndb_scene(item: dict) -> _core.ScrapedScene:
    site = item.get("site") if isinstance(item.get("site"), dict) else {}
    cast = item.get("performers") if isinstance(item.get("performers"), list) else []
    names = [str(person.get("name") or "").strip()
             for person in cast if isinstance(person, dict) and person.get("name")]
    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
    image = item.get("poster_image") or item.get("image") or item.get("poster") or ""
    return _core.ScrapedScene(
        title=str(item.get("title") or "").strip(),
        plot=str(item.get("description") or "").strip(),
        date=str(item.get("date") or "")[:10],
        duration=int(item.get("duration") or 0),
        poster_url=str(image).strip(), performers=names,
        tags=[str(tag.get("name") or "").strip()
              for tag in tags if isinstance(tag, dict) and tag.get("name")],
        studio=str(site.get("name") or "").strip(),
        external_id=str(item.get("id") or item.get("_id") or ""),
        url=str(item.get("url") or "").strip(), confidence=1.0,
        source="theporndb:phash",
    )


def _theporndb_phash_scene(fingerprint: str, client: Any, token: str, duration: Optional[int],
                           duration_tolerance: int) -> Optional[_core.ScrapedScene]:
    response = _core.request_with_host_limit(
        client,
        "get",
        f"https://api.theporndb.net/scenes/hash/{fingerprint}",
        params={"type": "PHASH"},
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                 "User-Agent": _core.USER_AGENT},
        timeout=_core.DEFAULT_TIMEOUT,
    )
    if response.status_code == 404:
        return None
    if callable(getattr(response, "raise_for_status", None)):
        response.raise_for_status()
    payload = response.json() if callable(getattr(response, "json", None)) else _core._decode_scene_payload(response)
    item = payload.get("data") if isinstance(payload, dict) else None
    if not (isinstance(item, dict) and str(item.get("title") or "").strip()):
        return None
    scene = _theporndb_scene(item)
    if _duration_matches(duration, scene.duration, duration_tolerance):
        return scene
    return None


def search_scene_by_phash(
    fingerprint: str, *, http_client: Optional[Any] = None,
    duration: Optional[int] = None, max_distance: int = 10,
    duration_tolerance: int = 2,
    observation: Optional[dict] = None,
) -> Optional[_core.ScrapedScene]:
    """Find a duration-compatible pHash match; StashDB and FansDB may return near hashes."""
    if not _core.re.fullmatch(r"[0-9a-fA-F]{16}", str(fingerprint or "")):
        return None
    fingerprint = fingerprint.lower()
    client = http_client or _core.httpx
    errors = []
    try:
        stashdb_scene = _core._search_stashdb_scene_by_fingerprint(
            fingerprint, "PHASH", http_client=client, max_distance=max_distance,
            duration=duration, duration_tolerance=duration_tolerance,
            observation=observation,
        )
    except Exception as exc:
        errors.append(exc)
        _core.logger.warning("StashDB PHASH lookup failed (%s)", type(exc).__name__)
        stashdb_scene = None
    if stashdb_scene is not None:
        return stashdb_scene

    try:
        fansdb_scene = _core._search_fansdb_scene_by_fingerprint(
            fingerprint, "PHASH", http_client=client, max_distance=max_distance,
            duration=duration, duration_tolerance=duration_tolerance,
            observation=observation,
        )
    except Exception as exc:
        errors.append(exc)
        _core.logger.warning("FansDB PHASH lookup failed (%s)", type(exc).__name__)
        fansdb_scene = None
    if fansdb_scene is not None:
        return fansdb_scene

    token = (_core.os.environ.get("THEPORNDB_API_TOKEN", "").strip()
             or _core.os.environ.get("THEPORNDB_API_KEY", "").strip())
    if token and client is not None:
        try:
            scene = _theporndb_phash_scene(fingerprint, client, token, duration, duration_tolerance)
            _note_theporndb(observation, scene)
            if scene is not None:
                return scene
        except Exception as exc:
            errors.append(exc)
            _core.logger.warning("ThePornDB PHASH lookup failed (%s)", type(exc).__name__)
    if errors:
        raise errors[0]
    return None

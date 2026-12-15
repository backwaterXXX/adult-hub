"""Read the reference galleries a face match is scored against.

The decision layer works on normalized centroids, so this module turns the stored
galleries into that shape and adds the lookalike exclusions, in one place shared by
the resolver worker and the offline tools. It only reads PostgreSQL: no image
bytes, no embeddings of individual photos outside the caller's process, and no
writes.
"""

from __future__ import annotations

import numpy as np

from common.performer_lookalikes import build_groups, load_exclusions

READY_GALLERY_QUERY = """
    SELECT g.performer_id, c.name, g.centroid, g.embedding_dimensions
    FROM performer_reference_galleries AS g
    JOIN performer_catalog AS c ON c.id = g.performer_id
    WHERE g.status = 'ready'
    ORDER BY g.performer_id
"""

# A gallery is only comparable with a face embedded by the same weights: an
# identical dimension count does not make two models interchangeable. When the
# caller knows the model it is using, the query keeps the galleries built by
# exactly that model and abstains from the rest instead of scoring against them.
READY_GALLERY_MODEL_QUERY = """
    SELECT g.performer_id, c.name, g.centroid, g.embedding_dimensions
    FROM performer_reference_galleries AS g
    JOIN performer_catalog AS c ON c.id = g.performer_id
    WHERE g.status = 'ready' AND g.model_version = %s
    ORDER BY g.performer_id
"""

GALLERY_PHOTOS_QUERY = """
    SELECT performer_id, embedding, embedding_dimensions
    FROM performer_reference_embeddings WHERE performer_id = ANY(%s)
"""


def _unit(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    return vector / norm if norm else vector


def _embedding(blob: bytes, dimensions: int) -> np.ndarray:
    return _unit(np.frombuffer(blob, dtype="<f4").astype(np.float32).reshape(dimensions))


def load_ready_galleries(conn, model_version: str | None = None) -> list[tuple[str, str, np.ndarray]]:
    """(performer id, name, normalized centroid) for every gallery ready to match.

    ``model_version`` restricts the result to galleries built by that model.
    """
    query, params = READY_GALLERY_QUERY, ()
    if model_version:
        query, params = READY_GALLERY_MODEL_QUERY, (str(model_version),)
    rows = conn.execute(query, params).fetchall()
    return [(str(row[0]), str(row[1]), _embedding(row[2], row[3])) for row in rows]


def load_gallery_photos(conn, performer_ids: list[str]) -> dict[str, np.ndarray]:
    """Accepted photo embeddings per performer, as a normalized matrix."""
    photos: dict[str, list[np.ndarray]] = {}
    for performer_id, blob, dimensions in conn.execute(GALLERY_PHOTOS_QUERY,
                                                       (performer_ids,)):
        photos.setdefault(str(performer_id), []).append(_embedding(blob, dimensions))
    return {performer_id: np.asarray(vectors, dtype=np.float32)
            for performer_id, vectors in photos.items()}


def _pairs(performer_ids: list[str], centroids: np.ndarray,
           photos: dict[str, np.ndarray]):
    """Yield one scored pair at a time.

    A catalog-wide comparison builds n(n-1)/2 pairs; materialising them costs
    ~170 MiB at 1 172 galleries and grows quadratically (about 1.2 GiB at 5 000),
    so the pairs are streamed and only the flagged ones are kept by the grouping.
    """
    similarity = centroids @ centroids.T
    for left, left_id in enumerate(performer_ids):
        left_matrix = photos.get(left_id)
        for right in range(left + 1, len(performer_ids)):
            right_matrix = photos.get(performer_ids[right])
            individual = None
            if left_matrix is not None and right_matrix is not None:
                individual = float(np.median(left_matrix @ right_matrix.T))
            yield {
                "a": left_id,
                "b": performer_ids[right],
                "centroid_cosine": float(similarity[left, right]),
                "individual_median": individual,
            }


def scored_pairs(performer_ids: list[str], centroids: np.ndarray,
                 photos: dict[str, np.ndarray]):
    """Public name for the streamed pair scoring the audit reuses."""
    return _pairs(performer_ids, centroids, photos)


def lookalike_exclusions(performer_ids: list[str], centroids: np.ndarray,
                         photos: dict[str, np.ndarray]) -> set[str]:
    """Performers whose galleries overlap enough that an automatic match must abstain."""
    if len(performer_ids) < 2:
        return set()
    groups = build_groups(performer_ids, _pairs(performer_ids, centroids, photos))
    return {member for group in groups for member in group["members"]}


def decision_inputs(conn, *, model_version: str | None = None,
                    exclusions: set[str] | None = None
                    ) -> tuple[dict[str, str], dict[str, tuple[float, ...]], set[str]]:
    """Everything a decision needs: names, centroids per performer, exclusions.

    The exclusions come from the stored audit when one exists, because comparing
    every gallery with every other one costs seconds per reload (16 s for 1 172
    galleries). Without an audit the comparison runs here, so a fresh database
    still decides correctly - only slower.
    """
    galleries = load_ready_galleries(conn, model_version)
    if not galleries:
        return {}, {}, set()
    if exclusions is None:
        exclusions, _meta = load_exclusions(conn)
        if not exclusions:
            performer_ids = [row[0] for row in galleries]
            centroids = np.asarray([row[2] for row in galleries], dtype=np.float32)
            photos = load_gallery_photos(conn, performer_ids)
            exclusions = lookalike_exclusions(performer_ids, centroids, photos)
    names = {row[0]: row[1] for row in galleries}
    plain = {row[0]: tuple(float(value) for value in row[2]) for row in galleries}
    return names, plain, set(exclusions)

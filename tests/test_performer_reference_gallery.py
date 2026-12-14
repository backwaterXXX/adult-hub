"""Worker tests for bounded performer reference gallery construction."""

from __future__ import annotations

import hashlib
from unittest import mock

import httpx

from common import db
from common.performer_reference_images import replace_reference_images_for_source_people
from pg_helper import PgTestCase
from resolver.biometric_faces import BiometricConfigurationError
from sync import performer_reference_gallery as gallery_module
from sync.performer_reference_gallery import build_performer_reference_gallery


PERFORMER_ID = "stashdb:abc"


class _Response:
    def __init__(self, status_code: int = 200, body: bytes = b"", headers=None):
        self.status_code = status_code
        self.headers = {"content-type": "image/jpeg"} if headers is None else headers
        self._body = body

    def iter_bytes(self, chunk_size=None):
        yield self._body


class _Stream:
    def __init__(self, response: _Response):
        self._response = response

    def __enter__(self) -> _Response:
        return self._response

    def __exit__(self, *_exc) -> bool:
        return False


class FakeClient:
    """Minimal ``httpx.Client`` stand-in; every request is recorded by URL."""

    def __init__(self, routes):
        self.routes = routes
        self.requested: list[str] = []

    def stream(self, method, url, **_kwargs):
        self.requested.append(url)
        value = self.routes.get(url)
        if value is None:
            raise httpx.HTTPError("no route configured")
        if isinstance(value, Exception):
            raise value
        return _Stream(value)


class FakeExtractor:
    """One consistent face per payload, unless a callback takes over."""

    def __init__(self, *, on_extract=None):
        self.model_version = "test-model-v1"
        self._on_extract = on_extract

    def extract(self, image_bytes: bytes):
        if self._on_extract is not None:
            self._on_extract(image_bytes)
        # One identical face per payload keeps a profile mutually consistent.
        return (_Face((1.0, 0.0, 0.0, 0.0)),)


class _Face:
    def __init__(self, embedding):
        self.embedding = embedding
        self.detector_score = 0.92


def _url(index: int) -> str:
    return f"https://stashdb.org/photo-{index}.jpg"


def _routes(count: int, *, body=None) -> dict:
    return {
        _url(index): _Response(body=(body or f"payload-{index}".encode("ascii")))
        for index in range(count)
    }


class GalleryWorkerTestCase(PgTestCase):
    def setUp(self):
        super().setUp()
        with self.conn:
            self.conn.execute(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES (%s, 'stashdb', 'abc', 'Dato Foland', TRUE)",
                (PERFORMER_ID,),
            )

    def _seed_images(self, count: int, *, source_person_id: str = "abc") -> list[str]:
        urls = [_url(index) for index in range(count)]
        with self.conn:
            replace_reference_images_for_source_people(
                self.conn, "stashdb", [(PERFORMER_ID, source_person_id, urls)])
        return urls

    def _build(self, client, extractor=None, *, apply=False):
        return build_performer_reference_gallery(
            self.conn, PERFORMER_ID, extractor or FakeExtractor(), client,
            apply=apply, pause_seconds=0.0,
        )

    def _gallery(self):
        return self.conn.execute(
            "SELECT status,centroid,embedding_dimensions,reference_image_count,"
            "unique_image_count,single_face_count,accepted_reference_count,"
            "excluded_reference_count,retry_after,last_failure,model_version "
            "FROM performer_reference_galleries WHERE performer_id=%s",
            (PERFORMER_ID,),
        ).fetchone()

    def _embeddings(self):
        return self.conn.execute(
            "SELECT count(*) FROM performer_reference_embeddings WHERE performer_id=%s",
            (PERFORMER_ID,),
        ).fetchone()[0]

    def _image_state(self):
        return self.conn.execute(
            "SELECT content_sha256,face_count,processed_model_version "
            "FROM performer_reference_images WHERE performer_id=%s",
            (PERFORMER_ID,),
        ).fetchall()


class DryRunTests(GalleryWorkerTestCase):
    def test_dry_run_writes_nothing_to_the_database(self):
        urls = self._seed_images(4)

        result = self._build(FakeClient(_routes(4)))

        self.assertEqual(result.state, "would_write")
        self.assertEqual(result.reference_images, 4)
        self.assertEqual(result.unique_images, 4)
        self.assertEqual(result.accepted_references, 4)
        self.assertIsNone(self._gallery())
        self.assertEqual(self._embeddings(), 0)
        self.assertEqual({row[0] for row in self._image_state()}, {None})
        # Logs and tool output must never carry provider URLs or image bytes.
        for url in urls:
            self.assertNotIn(url, str(result))
        self.assertNotIn("stashdb.org", str(result))


class ApplyTests(GalleryWorkerTestCase):
    def test_apply_persists_the_gallery_and_accepted_embeddings(self):
        self._seed_images(4)

        result = self._build(FakeClient(_routes(4)), apply=True)

        self.assertEqual(result.state, "written")
        status, centroid, dimensions, references, unique, single_face, accepted, excluded, \
            retry_after, last_failure, model_version = self._gallery()
        self.assertEqual(status, "ready")
        self.assertEqual(dimensions, 4)
        self.assertEqual(len(centroid), 16)
        self.assertEqual((references, unique, single_face, accepted, excluded), (4, 4, 4, 4, 0))
        self.assertIsNone(retry_after)
        self.assertIsNone(last_failure)
        self.assertEqual(model_version, "test-model-v1")
        self.assertEqual(self._embeddings(), 4)
        for content_sha256, face_count, processed_model_version in self._image_state():
            self.assertRegex(content_sha256, r"^[0-9a-f]{64}$")
            self.assertEqual(face_count, 1)
            self.assertEqual(processed_model_version, "test-model-v1")

    def test_reference_change_during_extraction_is_not_persisted(self):
        self._seed_images(4)
        other = db.connect(self.db_url)

        def drop_a_reference(_payload):
            with other:
                other.execute(
                    "DELETE FROM performer_reference_images WHERE performer_id=%s "
                    "AND source_image_key=%s",
                    (PERFORMER_ID, hashlib.sha256(_url(0).encode("utf-8")).hexdigest()),
                )

        try:
            result = self._build(
                FakeClient(_routes(4)),
                FakeExtractor(on_extract=drop_a_reference),
                apply=True,
            )
        finally:
            other.close()

        self.assertEqual(result.state, "references_changed")
        self.assertEqual(result.failure_reason, "references_changed")
        self.assertIsNone(self._gallery())
        self.assertEqual(self._embeddings(), 0)

    def test_profile_without_active_images_drops_the_old_gallery(self):
        self._seed_images(1)
        with self.conn:
            self.conn.execute(
                "DELETE FROM performer_reference_images WHERE performer_id=%s",
                (PERFORMER_ID,),
            )
            self.conn.execute(
                "INSERT INTO performer_reference_galleries (performer_id,model_version,status,"
                "reference_image_count,unique_image_count,single_face_count,"
                "accepted_reference_count,excluded_reference_count,consensus_threshold,"
                "minimum_support,minimum_coverage,reference_set_updated_at) VALUES "
                "(%s,'test-model-v1','no_vector',1,1,1,0,1,0.5,0,0.8,CURRENT_TIMESTAMP)",
                (PERFORMER_ID,),
            )

        result = self._build(FakeClient({}), apply=True)

        self.assertEqual(result.state, "no_active_images")
        self.assertIsNone(self._gallery())


class DownloadFailureTests(GalleryWorkerTestCase):
    def _expect_incomplete(self, result, reason: str):
        self.assertEqual(result.state, "download_incomplete")
        self.assertEqual(result.failure_reason, reason)
        row = self._gallery()
        self.assertIsNotNone(row)
        status, centroid, _dimensions, references, unique, _single_face, accepted, \
            _excluded, retry_after, last_failure, _model_version = row
        self.assertEqual(status, "incomplete")
        self.assertIsNone(centroid)
        self.assertEqual(references, 4)
        self.assertEqual(unique, 0)
        self.assertEqual(accepted, 0)
        self.assertIsNotNone(retry_after)
        self.assertEqual(last_failure, reason)
        self.assertEqual(self._embeddings(), 0)
        for content_sha256, face_count, processed_model_version in self._image_state():
            self.assertIsNone(content_sha256)
            self.assertIsNone(face_count)
            self.assertEqual(processed_model_version, "test-model-v1")

    def test_server_error_records_a_retryable_incomplete_gallery(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(2)] = _Response(status_code=500)

        result = self._build(FakeClient(routes), apply=True)

        self._expect_incomplete(result, "http_500")

    def test_html_response_is_not_accepted_as_an_image(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(1)] = _Response(headers={"content-type": "text/html; charset=utf-8"})

        result = self._build(FakeClient(routes), apply=True)

        self._expect_incomplete(result, "non_image_content")

    def test_oversized_content_length_is_refused_before_the_body(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(3)] = _Response(headers={
            "content-type": "image/jpeg",
            "content-length": str(gallery_module.MAX_IMAGE_BYTES + 1),
        })

        result = self._build(FakeClient(routes), apply=True)

        self._expect_incomplete(result, "image_too_large")

    def test_redirect_outside_the_source_domains_is_refused(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(0)] = _Response(
            status_code=302, headers={"location": "https://evil.example/photo.jpg"})
        client = FakeClient(routes)

        result = self._build(client, apply=True)

        self._expect_incomplete(result, "redirect_host_rejected")
        self.assertNotIn("https://evil.example/photo.jpg", client.requested)

    def test_timeout_is_reported_as_a_redacted_failure(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(1)] = httpx.TimeoutException("read timed out")

        result = self._build(FakeClient(routes), apply=True)

        self._expect_incomplete(result, "timeout")
        self.assertNotIn("photo-1", str(result.failure_reason))

    def test_profile_byte_budget_stops_the_batch(self):
        self._seed_images(4)
        with mock.patch.object(gallery_module, "MAX_PROFILE_BYTES", 10):
            result = self._build(FakeClient(_routes(4)), apply=True)

        self._expect_incomplete(result, "profile_size_limit")

    def test_image_limit_is_recorded_without_downloading(self):
        self._seed_images(gallery_module.MAX_REFERENCE_IMAGES_PER_PROFILE + 1)
        client = FakeClient({})

        result = self._build(client, apply=True)

        self.assertEqual(result.state, "image_limit")
        self.assertEqual(result.failure_reason, "image_limit")
        self.assertEqual(client.requested, [])
        row = self._gallery()
        self.assertEqual(row[0], "incomplete")
        self.assertEqual(row[9], "image_limit")

    def test_failed_download_is_not_written_on_a_dry_run(self):
        self._seed_images(4)
        routes = _routes(4)
        routes[_url(2)] = _Response(status_code=503)

        result = self._build(FakeClient(routes))

        self.assertEqual(result.state, "download_incomplete")
        self.assertEqual(result.failure_reason, "http_503")
        self.assertIsNone(self._gallery())
        self.assertEqual({row[0] for row in self._image_state()}, {None})


class ExtractorFailureTests(GalleryWorkerTestCase):
    def test_unsupported_image_bytes_are_counted_and_never_embedded(self):
        self._seed_images(4)

        def reject(payload):
            if payload in {b"payload-1", b"payload-2"}:
                raise BiometricConfigurationError("Input is not a supported image")

        result = self._build(FakeClient(_routes(4)), FakeExtractor(on_extract=reject),
                             apply=True)

        self.assertEqual(result.state, "written")
        status, centroid, _dimensions, references, unique, single_face, accepted, \
            excluded = self._gallery()[:8]
        self.assertEqual(status, "no_vector")
        self.assertIsNone(centroid)
        self.assertEqual((references, unique, single_face, accepted, excluded), (4, 4, 2, 0, 2))
        self.assertEqual(self._embeddings(), 0)
        # Rejected payloads keep their digest provenance but never gain a face.
        states = self._image_state()
        self.assertEqual([row[0] for row in states].count(None), 0)
        self.assertEqual(sum(1 for row in states if row[1] == 0), 2)
        self.assertEqual(sum(1 for row in states if row[1] == 1), 2)

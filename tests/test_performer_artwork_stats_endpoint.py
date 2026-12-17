"""End-to-end performer list/detail/artwork consistency through the local API."""

from __future__ import annotations

import http.client
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
from urllib.parse import quote

from PIL import Image
from starlette.testclient import TestClient

from common import db
from common.client_auth.service import bootstrap_owner
from resolver.client_catalog import refresh_performer_stats
from resolver.desktop_api import create_desktop_integration_app
from tests.pg_helper import PgTestCase


def _png_bytes(color=(180, 70, 150)) -> bytes:
    from io import BytesIO

    stream = BytesIO()
    Image.new("RGB", (32, 32), color).save(stream, format="PNG")
    return stream.getvalue()


class TestPerformerArtworkEndpointConsistency(PgTestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="ah_o8_endpoint_")
        self.addCleanup(self._tmp.cleanup)
        self.media = Path(self._tmp.name)
        (self.media / "performers").mkdir()
        (self.media / "photos").mkdir()
        self._env = mock.patch.dict(os.environ, {"MEDIA_DIR": str(self.media)})
        self._env.start()
        self.addCleanup(self._env.stop)

        self.case_bytes = _png_bytes((180, 70, 150))
        (self.media / "performers" / "endpoint-case.png").write_bytes(self.case_bytes)
        self.fallback_bytes = _png_bytes((50, 170, 130))
        (self.media / "photos" / "Endpoint Fallback Actor.png").write_bytes(self.fallback_bytes)

        with self.conn:
            self.conn.executemany(
                "INSERT INTO performer_catalog (id, source, source_id, name, active) "
                "VALUES (%s, 'synthetic', %s, %s, true)",
                [
                    ("stashdb:synthetic-endpoint-case", "case", "Endpoint Case Actor"),
                    ("stashdb:synthetic-endpoint-fallback", "fallback", "Endpoint Fallback Actor"),
                    ("stashdb:synthetic-endpoint-none", "none", "Endpoint No Photo"),
                ],
            )
            self.conn.executemany(
                "INSERT INTO videos (id, provider, title, duration, playable, performers) "
                "VALUES (%s, 'telegram', 'Synthetic Endpoint Video', 900, 1, %s::jsonb)",
                [
                    ("telegram:-100123:31:31", '["Endpoint Case Actor"]'),
                    ("telegram:-100123:32:32", '["Endpoint Fallback Actor"]'),
                    ("telegram:-100123:33:33", '["Endpoint No Photo"]'),
                ],
            )
            self.conn.executemany(
                "INSERT INTO performer_photos (name, thumb, updated_at) VALUES (%s, %s, %s)",
                [
                    ("Endpoint Case Actor", "https://cdn.invalid/endpoint-case.png", 1767312000.0),
                    ("endpoint case actor", "performers/endpoint-case.png", 1767225600.0),
                    ("Endpoint No Photo", "performers/endpoint-missing.png", 1767225600.0),
                ],
            )
        refresh_performer_stats(self.conn)
        self.app = create_desktop_integration_app(db_url=self.db_url)
        self.client = TestClient(self.app)
        self.auth = self._login()

    def _login(self) -> dict[str, str]:
        with db.connect(self.db_url) as conn:
            bootstrap_owner(conn, "synthetic_owner", "SyntheticPassword123!")
        res = self.client.post(
            "/api/v1/auth/login",
            json={
                "username": "synthetic_owner",
                "password": "SyntheticPassword123!",
                "device_name": "Synthetic Test Device",
                "device_id": "synthetic-device-001",
            },
        )
        self.assertEqual(res.status_code, 200, res.text)
        return {"Authorization": f"Bearer {res.json()['access_token']}"}

    def test_list_detail_and_real_local_artwork_endpoint_agree(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("external request attempted")

        with mock.patch("urllib.request.urlopen", side_effect=forbidden), \
             mock.patch.object(http.client.HTTPConnection, "connect", side_effect=forbidden):
            listing = self.client.get(
                "/api/v1/catalog/performers?photo_only=true&sort=photo_count&direction=desc&limit=50",
                headers=self.auth,
            )
            self.assertEqual(listing.status_code, 200, listing.text)
            data = listing.json()
            self.assertEqual(data["total_count"], 2)
            names = [item["name"] for item in data["items"]]
            self.assertEqual(names, ["Endpoint Case Actor", "Endpoint Fallback Actor"])
            self.assertNotIn("Endpoint No Photo", names)
            self.assertNotIn("cdn.invalid", listing.text)
            self.assertNotIn(str(self.media), listing.text)

            by_name = {item["name"]: item for item in data["items"]}
            for name, expected_bytes in (
                ("Endpoint Case Actor", self.case_bytes),
                ("Endpoint Fallback Actor", self.fallback_bytes),
            ):
                item = by_name[name]
                expected_url = f"/api/v1/artwork/performer/{quote(item['id'], safe='')}"
                self.assertEqual(item["photo_url"], expected_url)
                detail = self.client.get(
                    f"/api/v1/catalog/performers/{quote(item['id'], safe='')}",
                    headers=self.auth,
                )
                self.assertEqual(detail.status_code, 200, detail.text)
                self.assertEqual(detail.json()["photo_url"], expected_url)

                image = self.client.get(expected_url, headers=self.auth)
                self.assertEqual(image.status_code, 200, image.text)
                self.assertEqual(image.headers["content-type"], "image/png")
                self.assertEqual(image.content, expected_bytes)
                self.assertNotIn(str(self.media), str(dict(image.headers)))
                self.assertNotIn("cdn.invalid", str(dict(image.headers)))

                head = self.client.head(expected_url, headers=self.auth)
                self.assertEqual(head.status_code, 200)
                etag = head.headers.get("etag")
                self.assertTrue(etag)
                cached = self.client.get(expected_url, headers={**self.auth, "If-None-Match": etag})
                self.assertEqual(cached.status_code, 304)

            no_photo = self.client.get(
                "/api/v1/catalog/performers/stashdb%3Asynthetic-endpoint-none",
                headers=self.auth,
            )
            self.assertEqual(no_photo.status_code, 200)
            self.assertIsNone(no_photo.json()["photo_url"])
            missing_art = self.client.get(
                "/api/v1/artwork/performer/stashdb%3Asynthetic-endpoint-none",
                headers=self.auth,
            )
            self.assertEqual(missing_art.status_code, 404)

            all_items = self.client.get("/api/v1/catalog/performers?limit=50", headers=self.auth).json()
            self.assertEqual(all_items["total_count"], 3)
            desc = self.client.get(
                "/api/v1/catalog/performers?sort=photo_count&direction=desc&limit=50",
                headers=self.auth,
            ).json()
            asc = self.client.get(
                "/api/v1/catalog/performers?sort=photo_count&direction=asc&limit=50",
                headers=self.auth,
            ).json()
            self.assertEqual([i["name"] for i in desc["items"]],
                             ["Endpoint Case Actor", "Endpoint Fallback Actor", "Endpoint No Photo"])
            self.assertEqual([i["name"] for i in asc["items"]],
                             ["Endpoint No Photo", "Endpoint Case Actor", "Endpoint Fallback Actor"])
            pages = [
                self.client.get(
                    f"/api/v1/catalog/performers?photo_only=true&sort=photo_count&direction=desc"
                    f"&limit=1&offset={offset}", headers=self.auth
                ).json()
                for offset in (0, 1)
            ]
            first_page = self.client.get(
                "/api/v1/catalog/performers?photo_only=true&sort=photo_count&direction=desc"
                "&limit=1&offset=0", headers=self.auth
            ).json()
            self.assertTrue(first_page["has_more"])
            seen = [page["items"][0]["name"] for page in pages if page["items"]]
            self.assertEqual(seen, ["Endpoint Case Actor", "Endpoint Fallback Actor"])

    def test_media_file_change_after_refresh_is_picked_up_without_restart(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("external request attempted")

        with mock.patch("urllib.request.urlopen", side_effect=forbidden):
            before = self.client.get(
                "/api/v1/catalog/performers?q=Endpoint%20Case%20Actor", headers=self.auth
            ).json()["items"][0]
            self.assertIsNotNone(before.get("photo_url"))

            time.sleep(0.02)
            (self.media / "performers" / "endpoint-case.png").unlink()
            after = self.client.get(
                "/api/v1/catalog/performers?q=Endpoint%20Case%20Actor", headers=self.auth
            ).json()["items"][0]
            self.assertIsNone(after.get("photo_url"))
            detail = self.client.get(
                "/api/v1/catalog/performers/stashdb%3Asynthetic-endpoint-case", headers=self.auth
            ).json()
            self.assertIsNone(detail["photo_url"])
            self.assertEqual(
                self.client.get("/api/v1/artwork/performer/stashdb%3Asynthetic-endpoint-case",
                                headers=self.auth).status_code,
                404,
            )

            new_file = self.media / "photos" / "Endpoint No Photo.png"
            new_file.write_bytes(_png_bytes((70, 90, 210)))
            time.sleep(0.02)
            # Touch the directory after creation so the change is visible even on
            # filesystems with coarse timestamp resolution.
            os.utime(self.media / "photos", None)
            updated = self.client.get(
                "/api/v1/catalog/performers?q=Endpoint%20No%20Photo", headers=self.auth
            ).json()["items"][0]
            self.assertIsNotNone(updated.get("photo_url"))
            image = self.client.get(updated["photo_url"], headers=self.auth)
            self.assertEqual(image.status_code, 200)
            self.assertEqual(image.content, new_file.read_bytes())


if __name__ == "__main__":
    unittest.main()

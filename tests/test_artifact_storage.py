from __future__ import annotations

import io
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from api.artifact_storage import (
    LocalArtifactStorage,
    S3ArtifactStorage,
    StorageConfigurationError,
    StorageError,
    get_storage,
    storage_backend,
)


class _MissingObject(Exception):
    def __init__(self):
        self.response = {"Error": {"Code": "404"}, "ResponseMetadata": {"HTTPStatusCode": 404}}


class _FakeS3:
    def __init__(self):
        self.objects = {}

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise _MissingObject()

    def upload_file(self, filename, bucket, key):
        self.objects[key] = Path(filename).read_bytes()

    def put_object(self, *, Bucket, Key, Body, ContentType):
        self.objects[Key] = bytes(Body)

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise _MissingObject()
        return {"Body": io.BytesIO(self.objects[Key])}

    def download_file(self, bucket, key, filename):
        Path(filename).write_bytes(self.objects[key])

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)


class _FakeConnection:
    def lock_key(self, key):
        assert key == "stif-campus-ai:artifact-manifest"

    def execute(self, sql, parameters=()):
        assert "FROM source_registry" in sql
        return _EmptyRows()


class _EmptyRows:
    def fetchall(self):
        return []


class ArtifactStorageTests(unittest.TestCase):
    def test_local_default_and_explicit_invalid_configuration(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(storage_backend(), "local")
            self.assertIsInstance(get_storage(), LocalArtifactStorage)
        with mock.patch.dict("os.environ", {"STIF_STORAGE_BACKEND": "mystery"}, clear=True):
            with self.assertRaises(StorageConfigurationError):
                storage_backend()

    def test_explicit_r2_without_private_configuration_fails_instead_of_using_local(self):
        with mock.patch.dict("os.environ", {"STIF_STORAGE_BACKEND": "r2"}, clear=True):
            self.assertEqual(storage_backend(), "r2")
            with self.assertRaisesRegex(StorageConfigurationError, "STIF_STORAGE_BUCKET"):
                get_storage()

    def test_seed_and_materialize_generation_integrity(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            (root / "index_fast").mkdir(parents=True)
            original = b'{"text":"SVCE Tirupati synthetic test"}\n'
            (root / "index_fast" / "chunks.jsonl").write_bytes(original)
            inventory = root / "fast_active_sources.json"
            inventory.write_text('{"version":1,"active_urls":["https://svce.edu.in/"]}', encoding="utf-8")
            client = _FakeS3()
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            session = mock.MagicMock()
            session.__enter__.return_value = _FakeConnection()
            with (
                mock.patch("api.db.database_backend", return_value="postgres"),
                mock.patch("api.db.session", return_value=session),
                mock.patch("api.db.transaction") as transaction,
            ):
                transaction.return_value.__enter__.return_value = None
                result = storage.publish_local(allow_initial=True)
            self.assertEqual(result["files"], 3)
            self.assertTrue(storage.check_ready())
            (root / "index_fast" / "chunks.jsonl").write_bytes(b"stale local copy")
            hydrated = storage.materialize_active()
            self.assertEqual(hydrated["generation"], result["generation"])
            self.assertEqual((root / "index_fast" / "chunks.jsonl").read_bytes(), original)
            self.assertTrue(inventory.is_file())
            manifest = json.loads(client.objects["test/active.json"])
            self.assertEqual(manifest["generation"], result["generation"])
            self.assertEqual(manifest["version"], 2)
            snapshot = json.loads(client.objects[f"test/generations/{result['generation']}/source_registry/snapshot.json"])
            self.assertEqual(snapshot["generation"], manifest["generation"])
            self.assertEqual(snapshot["sources"], [])
            self.assertTrue((root / "source_registry" / "snapshot.json").is_file())
            marker = json.loads((root / ".active_artifact_generation.json").read_text(encoding="utf-8"))
            self.assertEqual(marker["generation"], hydrated["generation"])
            self.assertEqual(marker["index_path"], "index_fast/chunks.jsonl")
            self.assertEqual(marker["index_sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(marker["snapshot_sha256"], hashlib.sha256(
                (root / "source_registry" / "snapshot.json").read_bytes()
            ).hexdigest())

    def test_active_generation_removes_unlisted_stale_fast_index(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            (root / "index").mkdir(parents=True)
            (root / "index_fast").mkdir(parents=True)
            (root / "index_fast" / "chunks.jsonl").write_text('{"text":"stale candidate"}\n', encoding="utf-8")
            client = _FakeS3()
            generation = "a" * 32
            relative = "index/chunks.jsonl"
            content = b'{"text":"active regular generation"}\n'
            key = f"test/generations/{generation}/{relative}"
            client.objects[key] = content
            client.objects["test/active.json"] = json.dumps({
                "version": 1, "generation": generation,
                "files": [{"path": relative, "key": key, "size": len(content),
                           "sha256": hashlib.sha256(content).hexdigest()}],
            }).encode()
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            storage.materialize_active()
            self.assertFalse((root / "index_fast" / "chunks.jsonl").exists())
            self.assertEqual((root / "index" / "chunks.jsonl").read_bytes(), content)

    def test_seed_refuses_storage_outage_and_missing_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            (root / "index").mkdir(parents=True)
            (root / "index" / "chunks.jsonl").write_text('{"text":"synthetic"}\n', encoding="utf-8")
            client = _FakeS3()
            client.head_object = mock.Mock(side_effect=RuntimeError("private remote details"))
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            session = mock.MagicMock()
            session.__enter__.return_value = _FakeConnection()
            with (
                mock.patch("api.db.database_backend", return_value="postgres"),
                mock.patch("api.db.session", return_value=session),
                mock.patch("api.db.transaction") as transaction,
            ):
                transaction.return_value.__enter__.return_value = None
                with self.assertRaises(StorageError):
                    storage.publish_local(allow_initial=True)
            self.assertEqual(client.objects, {})

    def test_stale_instance_cannot_replace_a_newer_active_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            index = root / "index"
            index.mkdir(parents=True)
            target = index / "chunks.jsonl"
            target.write_text('{"text":"synthetic original"}\n', encoding="utf-8")
            client = _FakeS3()
            first = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            second = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            session = mock.MagicMock()
            session.__enter__.return_value = _FakeConnection()
            with (
                mock.patch("api.db.database_backend", return_value="postgres"),
                mock.patch("api.db.session", return_value=session),
                mock.patch("api.db.transaction") as transaction,
            ):
                transaction.return_value.__enter__.return_value = None
                seeded = first.publish_local(allow_initial=True)
                second.materialize_active()
                target.write_text('{"text":"newer synthetic generation"}\n', encoding="utf-8")
                advanced = first.publish_local()
                self.assertNotEqual(seeded["generation"], advanced["generation"])
                with self.assertRaisesRegex(StorageError, "generation changed"):
                    second.publish_local()

    def test_manifest_path_escape_and_checksum_corruption_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            root.mkdir()
            client = _FakeS3()
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            client.objects["test/active.json"] = json.dumps({
                "version": 1, "generation": "a" * 32,
                "files": [{"path": "../secret", "key": "x", "size": 0, "sha256": "0" * 64}],
            }).encode()
            with self.assertRaises(StorageError):
                storage.materialize_active()

    def test_v2_manifest_requires_registry_snapshot_and_matching_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            root.mkdir()
            client = _FakeS3()
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            generation = "b" * 32
            index_path = "index_fast/chunks.jsonl"
            index_key = f"test/generations/{generation}/{index_path}"
            index_bytes = b'{"text":"index"}\n'
            client.objects[index_key] = index_bytes
            index_entry = {"path": index_path, "key": index_key, "size": len(index_bytes),
                           "sha256": hashlib.sha256(index_bytes).hexdigest()}
            client.objects["test/active.json"] = json.dumps({
                "version": 2, "generation": generation, "files": [index_entry],
            }).encode()
            with self.assertRaisesRegex(StorageError, "registry snapshot"):
                storage.materialize_active()

            snapshot_path = "source_registry/snapshot.json"
            snapshot_key = f"test/generations/{generation}/{snapshot_path}"
            snapshot_bytes = json.dumps({"version": 1, "generation": "c" * 32,
                                         "created_at": "2026-01-01T00:00:00Z", "sources": []}).encode()
            client.objects[snapshot_key] = snapshot_bytes
            snapshot_entry = {"path": snapshot_path, "key": snapshot_key, "size": len(snapshot_bytes),
                              "sha256": hashlib.sha256(snapshot_bytes).hexdigest()}
            client.objects["test/active.json"] = json.dumps({
                "version": 2, "generation": generation, "files": [index_entry, snapshot_entry],
            }).encode()
            with self.assertRaisesRegex(StorageError, "does not match"):
                storage.materialize_active()

            matching_snapshot = json.dumps({"version": 1, "generation": generation,
                                            "created_at": "2026-01-01T00:00:00Z", "sources": []}).encode()
            client.objects[snapshot_key] = matching_snapshot
            snapshot_entry["size"] = len(matching_snapshot)
            snapshot_entry["sha256"] = hashlib.sha256(matching_snapshot).hexdigest()
            client.objects["test/active.json"] = json.dumps({
                "version": 2, "generation": generation, "files": [index_entry, snapshot_entry],
            }).encode()
            client.objects[snapshot_key] = matching_snapshot + b"corrupt"
            with self.assertRaisesRegex(StorageError, "integrity check"):
                storage.materialize_active()

            client.objects[snapshot_key] = matching_snapshot
            snapshot_entry["size"] = len(matching_snapshot)
            snapshot_entry["sha256"] = hashlib.sha256(matching_snapshot).hexdigest()
            client.objects["test/active.json"] = json.dumps({
                "version": 2, "generation": generation, "files": [index_entry, snapshot_entry],
            }).encode()
            local_index = root / "index_fast" / "chunks.jsonl"
            local_index.parent.mkdir(parents=True)
            local_index.write_bytes(b"previous local index")
            client.objects[index_key] = index_bytes + b"corrupt"
            with self.assertRaisesRegex(StorageError, "integrity check"):
                storage.materialize_active()
            self.assertEqual(local_index.read_bytes(), b"previous local index")

    def test_snapshot_export_omits_reviewer_details_and_matches_generation(self):
        from api import auth_service, db, source_registry

        with tempfile.TemporaryDirectory() as folder:
            database = str(Path(folder) / "registry.sqlite")
            db.init_db(database)
            conn = db.connect(database)
            try:
                user = auth_service.create_user(conn, email="reviewer@example.test", full_name="Test Reviewer",
                                                password="Correct-Horse-42", role="admin")
                source_registry.register_discovery(conn, [{"url": "https://svce.edu.in/admissions",
                                                           "title": "Admissions", "content_hash": "a" * 64,
                                                           "success": True}])
                source = source_registry.list_sources(conn)["items"][0]
                source_registry.review_source(conn, source["source_id"], target="VERIFIED", reviewer_id=user.id,
                                              reviewer_email=user.email, notes="Private review notes")
                snapshot = S3ArtifactStorage._registry_snapshot(conn, "d" * 32)
            finally:
                conn.close()
        self.assertEqual(snapshot["generation"], "d" * 32)
        self.assertEqual(snapshot["sources"][0]["verification_status"], "VERIFIED")
        self.assertEqual(snapshot["sources"][0]["canonical_url"], "https://svce.edu.in/admissions")
        self.assertNotIn("reviewer_email", snapshot["sources"][0])
        self.assertNotIn("evidence_notes", snapshot["sources"][0])
        self.assertNotIn("Private review notes", json.dumps(snapshot))

    def test_ambiguous_manifest_activation_restores_previous_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "data"
            index_dir = root / "index_fast"
            index_dir.mkdir(parents=True)
            index = index_dir / "chunks.jsonl"
            index.write_bytes(b'{"text":"first"}\n')
            client = _FakeS3()
            storage = S3ArtifactStorage(client, bucket="fixture", prefix="test", data_root=root)
            session = mock.MagicMock()
            session.__enter__.return_value = _FakeConnection()
            with (mock.patch("api.db.database_backend", return_value="postgres"),
                  mock.patch("api.db.session", return_value=session),
                  mock.patch("api.db.transaction") as transaction):
                transaction.return_value.__enter__.return_value = None
                first = storage.publish_local(allow_initial=True)
                old_manifest = client.objects["test/active.json"]
                index.write_bytes(b'{"text":"second"}\n')
                original_put = client.put_object
                calls = {"count": 0}
                def ambiguous_put(**kwargs):
                    calls["count"] += 1
                    original_put(**kwargs)
                    if calls["count"] == 1:
                        raise RuntimeError("response lost after write")
                client.put_object = ambiguous_put
                with self.assertRaises(StorageError):
                    storage.publish_local()
                self.assertEqual(client.objects["test/active.json"], old_manifest)
                self.assertEqual(storage._current_generation, first["generation"])


if __name__ == "__main__":
    unittest.main()

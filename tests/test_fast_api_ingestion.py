from __future__ import annotations

import tempfile
import unittest
import os
from pathlib import Path
from unittest import mock

with mock.patch("dotenv.load_dotenv", lambda *a, **k: False):
    from api import main
from ingestion.runner_lock import ingestion_lock, ingestion_lock_is_held


class FastApiIngestionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []
        main._ingest_state = {"status": "idle"}
        self.addCleanup(main._release_pending_ingestion_lock)

    def test_queued_api_response_and_max_pages_contract_are_preserved(self):
        from fastapi import BackgroundTasks
        background = BackgroundTasks()
        captured = []
        with mock.patch.dict(os.environ, {"START_URL": "https://svce.edu.in/", "MAX_PAGES": "99"}), \
             mock.patch.object(main, "_run_ingest_task", side_effect=lambda *args: captured.append(args)):
            response = main.start_ingestion(background, max_pages=17)
            background.tasks[0].func()
        self.assertEqual(response, {"status": "queued", "message": "Ingestion job queued. Check /api/v1/ingest/status."})
        self.assertEqual(captured, [("https://svce.edu.in/", 17)])
        self.assertFalse(main._ingest_lock.locked())

    def test_production_ingestion_requires_single_instance_confirmation(self):
        from fastapi import BackgroundTasks, HTTPException
        with mock.patch.dict(os.environ, {"STIF_ENV": "production"}, clear=False):
            os.environ.pop("STIF_INGESTION_SINGLE_INSTANCE_CONFIRMED", None)
            with self.assertRaises(HTTPException) as error:
                main.start_ingestion(BackgroundTasks())
        self.assertEqual(error.exception.status_code, 503)

    def _report(self):
        index = self.root / "data" / "index_fast" / "chunks.jsonl"
        index.parent.mkdir(parents=True, exist_ok=True)
        index.write_text('{"chunk_id":"new","text":"synthetic candidate"}\n', encoding="utf-8")
        return {"published": True, "status": "published", "sha256": "a" * 64,
                "backup": "backup.jsonl", "index_file": str(index)}

    def test_api_uses_fast_runner_and_verifies_exact_path_and_digest(self):
        report = self._report()

        def run(**kwargs):
            self.calls.append(kwargs)
            return report

        serving = {"serving_published_index": True, "serving_source": report["index_file"],
                   "serving_reason": None, "last_error": None}
        with (
            mock.patch.object(main, "ROOT", self.root),
            mock.patch.object(main, "run_fast_ingestion", side_effect=run),
            mock.patch.object(main, "storage_backend", return_value="local"),
            mock.patch.object(main, "hold_index_activation") as hold,
            mock.patch.object(main, "reload_index", return_value={"index_ready": True}) as reload,
            mock.patch.object(main, "describe_serving", return_value=serving) as describe,
            mock.patch.object(main, "release_index_activation") as release,
        ):
            main._run_ingest_task("https://svce.edu.in/", 42)
        self.assertEqual(self.calls, [{"start_url": "https://svce.edu.in/", "max_pages": 42,
                                      "defer_inventory_backup_cleanup": True,
                                      "acquire_lock": False,
                                      "hold_activation_lock": False,
                                      "registry_sync": main._sync_source_registry}])
        hold.assert_called_once_with()
        reload.assert_called_once_with()
        describe.assert_called_once_with(self.root / "data" / "index_fast" / "chunks.jsonl", "a" * 64)
        release.assert_called_once_with()
        self.assertEqual(main._ingest_state["status"], "completed")

    def test_r2_failure_rolls_back_fast_index_before_releasing_gate(self):
        report = self._report()
        inventory = self.root / "data" / "fast_active_sources.json"
        old_inventory = b'{"active_urls":["https://svce.edu.in/old"]}'
        inventory.write_bytes(b'{"active_urls":["https://svce.edu.in/new"]}')
        inventory_backup = self.root / "data" / ".fast_inventory_backup_test.json"
        inventory_backup.write_bytes(old_inventory)
        report["inventory_existed_before"] = True
        report["inventory_backup_path"] = str(inventory_backup)
        order = []
        fake_storage = mock.Mock()
        fake_storage.publish_local.side_effect = RuntimeError("opaque")
        with (
            mock.patch.object(main, "ROOT", self.root),
            mock.patch.object(main, "run_fast_ingestion", return_value=report),
            mock.patch.object(main, "storage_backend", return_value="r2"),
            mock.patch.object(main, "get_storage", return_value=fake_storage),
            mock.patch.object(main, "hold_index_activation", side_effect=lambda: order.append("hold")),
            mock.patch.object(main, "reload_index", side_effect=lambda: order.append("reload")),
            mock.patch.object(main, "release_index_activation", side_effect=lambda: order.append("release")),
            mock.patch("ingestion.index_publisher.rollback_index", side_effect=lambda path, backup: order.append(("rollback", path, backup))),
        ):
            main._run_ingest_task("https://svce.edu.in/", 42)
        self.assertEqual(main._ingest_state["status"], "failed")
        self.assertEqual(order, ["hold", ("rollback", self.root / "data" / "index_fast", "backup.jsonl"), "reload", "release"])
        self.assertEqual(inventory.read_bytes(), old_inventory)
        fake_storage.publish_local.assert_called_once_with()

    def test_r2_success_reloads_only_after_generation_activation(self):
        report = self._report()
        order = []
        fake_storage = mock.Mock()

        def activate():
            self.assertTrue(ingestion_lock_is_held(self.root / "data" / ".fast_ingestion.lock"))
            self.assertTrue(ingestion_lock_is_held(self.root / "data" / ".fast_index_activation.lock"))
            order.append("r2-activate")
            return {"generation": "a" * 32}

        fake_storage.publish_local.side_effect = activate
        fake_storage.materialize_active.side_effect = lambda: order.append("r2-materialize") or {"generation": "a" * 32}
        serving = {"serving_published_index": True, "serving_source": report["index_file"],
                   "serving_reason": None, "last_error": None}
        with (
            mock.patch.object(main, "ROOT", self.root),
            mock.patch.object(main, "run_fast_ingestion", return_value=report),
            mock.patch.object(main, "storage_backend", return_value="r2"),
            mock.patch.object(main, "get_storage", return_value=fake_storage),
            mock.patch.object(main, "hold_index_activation", side_effect=lambda: order.append("hold")),
            mock.patch.object(main, "reload_index", side_effect=lambda: order.append("reload") or {"index_ready": True}),
            mock.patch.object(main, "describe_serving", side_effect=lambda path, digest: order.append(("verify", path, digest, ingestion_lock_is_held(self.root / "data" / ".fast_ingestion.lock"), ingestion_lock_is_held(self.root / "data" / ".fast_index_activation.lock"))) or serving),
            mock.patch.object(main, "release_index_activation", side_effect=lambda: order.append("release")),
        ):
            main._run_ingest_task("https://svce.edu.in/", 42)
        self.assertEqual(order, [
            "hold", "r2-activate", "r2-materialize", "reload",
            ("verify", self.root / "data" / "index_fast" / "chunks.jsonl", "a" * 64, True, True), "release",
        ])
        self.assertEqual(main._ingest_state["status"], "completed")
        self.assertFalse(ingestion_lock_is_held(self.root / "data" / ".fast_ingestion.lock"))
        self.assertFalse(ingestion_lock_is_held(self.root / "data" / ".fast_index_activation.lock"))

    def test_manual_reload_is_rejected_while_ingestion_lock_is_held(self):
        from fastapi import HTTPException
        with mock.patch.object(main, "ROOT", self.root):
            with ingestion_lock(self.root / "data" / ".fast_ingestion.lock"):
                with self.assertRaises(HTTPException) as error:
                    main.index_reload()
        self.assertEqual(error.exception.status_code, 409)

    def test_failed_r2_rollback_holds_lock_until_old_generation_is_reloaded(self):
        report = self._report()
        previous = {"index_ready": True, "source": str(self.root / "data" / "index_fast" / "chunks.jsonl"),
                    "sha256": "b" * 64, "serving_index": "fast", "serving_stale": False}
        fake_storage = mock.Mock()
        fake_storage.publish_local.side_effect = RuntimeError("upload failed")
        with (
            mock.patch.object(main, "ROOT", self.root),
            mock.patch.object(main, "get_index_status", return_value=previous),
            mock.patch.object(main, "run_fast_ingestion", return_value=report),
            mock.patch.object(main, "storage_backend", return_value="r2"),
            mock.patch.object(main, "get_storage", return_value=fake_storage),
            mock.patch.object(main, "hold_index_activation"),
            mock.patch.object(main, "release_index_activation"),
            mock.patch.object(main, "_rollback_fast_candidate", side_effect=OSError("rollback blocked")),
        ):
            main._run_ingest_task("https://svce.edu.in/", 42)
            self.assertTrue(main._ingest_state["activation_pending"])
            self.assertTrue(ingestion_lock_is_held(self.root / "data" / ".fast_ingestion.lock"))
            with (
                mock.patch.object(main, "reload_index", return_value={"index_ready": True}),
                mock.patch.object(main, "get_index_status", return_value=previous),
            ):
                response = main.index_reload()
            self.assertTrue(response["index_ready"])
            self.assertFalse(main._ingest_state["activation_pending"])
            self.assertEqual(main._ingest_state["status"], "failed")
            self.assertFalse(ingestion_lock_is_held(self.root / "data" / ".fast_ingestion.lock"))


if __name__ == "__main__":
    unittest.main()

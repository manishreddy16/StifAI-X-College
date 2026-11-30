from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi import BackgroundTasks, HTTPException

from api import retrieval
from api import main
from api import source_eligibility


LIBRARY = {
    "chunk_id": "candidate-1",
    "doc_id": "candidate-doc",
    "title": "Candidate evidence",
    "url": "https://svce.edu.in/example",
    "canonical_url": "https://svce.edu.in/example",
    "verification_status": "NEEDS_VERIFICATION",
    "candidate_only": True,
    "provenance_evidence_grade": "C",
    "text": "Synthetic candidate evidence must not be returned.",
}


class StagingDeploymentSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.fast = root / "data" / "index_fast" / "chunks.jsonl"
        self.old = root / "data" / "index" / "chunks.jsonl"
        self.fast.parent.mkdir(parents=True)
        self.old.parent.mkdir(parents=True)
        self.fast.write_text(json.dumps(LIBRARY) + "\n", encoding="utf-8")
        self.old.write_text(json.dumps(LIBRARY) + "\n", encoding="utf-8")
        self.fast_before = self.fast.read_bytes()
        self.old_before = self.old.read_bytes()
        self.path_patches = [
            mock.patch.object(retrieval, "FAST_CHUNKS_PATH", self.fast),
            mock.patch.object(retrieval, "OLD_CHUNKS_PATH", self.old),
        ]
        for patcher in self.path_patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {
            "STIF_ENV": "staging",
            "STIF_ENABLE_LEGACY_RETRIEVAL": "1",
            "STIF_DISABLE_INGESTION": "0",
            "STIF_STORAGE_BACKEND": "local",
            "OPENROUTER_API_KEY": "",
            "OPENROUTER_MODEL": "",
        }, clear=False)
        env.start()
        self.addCleanup(env.stop)
        retrieval._reset_state_for_tests()
        self.addCleanup(retrieval._reset_state_for_tests)
        main._ingest_state = {"status": "idle"}

    def test_disabled_retrieval_never_loads_either_index(self):
        self.assertTrue(retrieval.get_index_status()["index_ready"])
        with mock.patch.dict(os.environ, {"STIF_ENABLE_LEGACY_RETRIEVAL": "0"}), \
             mock.patch.object(retrieval, "_build_state") as build_state:
            status = retrieval.get_index_status()
            self.assertEqual(retrieval.load_chunks(), [])
            self.assertEqual(retrieval.retrieve("candidate evidence"), [])
            reloaded = retrieval.reload_index()

        self.assertFalse(status["index_ready"])
        self.assertEqual(status["chunks_loaded"], 0)
        self.assertIsNone(status["source"])
        self.assertEqual(status["candidates"], [
            str(self.fast), str(self.old),
        ])
        self.assertFalse(reloaded["index_ready"])
        build_state.assert_not_called()
        self.assertEqual(self.fast.read_bytes(), self.fast_before)
        self.assertEqual(self.old.read_bytes(), self.old_before)

    def test_health_reports_disabled_index_as_not_ready(self):
        with mock.patch.dict(os.environ, {"STIF_ENABLE_LEGACY_RETRIEVAL": "0"}):
            health = main.health()
        self.assertFalse(health["index_ready"])
        self.assertEqual(health["chunks_loaded"], 0)

    def test_disabled_retrieval_skips_remote_index_materialization_at_startup(self):
        with mock.patch.dict(os.environ, {"STIF_ENABLE_LEGACY_RETRIEVAL": "0"}), \
             mock.patch.object(main, "storage_backend", return_value="r2"), \
             mock.patch.object(main, "get_storage") as get_storage:
            main._check_production_database()
        get_storage.assert_not_called()

    def test_chat_filters_candidate_hit_and_returns_safe_no_index_fallback(self):
        with mock.patch.dict(os.environ, {
            "STIF_ENABLE_LEGACY_RETRIEVAL": "0",
            "OPENROUTER_API_KEY": "test-key-not-real",
        }), \
             mock.patch.object(retrieval, "retrieve", return_value=[LIBRARY]) as retrieve, \
             mock.patch.object(retrieval.requests, "post") as post:
            result = retrieval.answer_question("Tell me about candidate evidence.")
            retrieve.assert_not_called()
            post.assert_not_called()
        self.assertEqual(result["mode"], "index_unavailable")
        self.assertEqual(result["sources"], [])
        self.assertIn("can't verify this SVCE-specific answer", result["answer"])
        self.assertNotIn("Synthetic candidate evidence", result["answer"])

    def test_candidate_marker_blocks_evidence_and_legacy_status_remains_compatible(self):
        self.assertEqual(retrieval._answer_eligible_hits([LIBRARY]), [])
        legacy_record = {**LIBRARY, "candidate_only": False}
        with mock.patch.dict(os.environ, {"STIF_ENV": "local"}):
            self.assertEqual(retrieval._answer_eligible_hits([legacy_record]), [legacy_record])

    def test_staging_source_eligibility_fails_closed_without_a_verified_generation(self):
        with mock.patch.dict(os.environ, {"STIF_ENV": "staging"}), \
             mock.patch.object(source_eligibility, "_snapshot", side_effect=ValueError("missing test snapshot")):
            filter_hit = source_eligibility.prepare_verified_hit_filter()
        self.assertIsNotNone(filter_hit)
        self.assertIsNone(filter_hit({"url": "https://svce.edu.in/unreviewed"}))

    def test_explicitly_enabled_retrieval_preserves_existing_index_loading(self):
        with mock.patch.dict(os.environ, {"STIF_ENABLE_LEGACY_RETRIEVAL": "1"}):
            status = retrieval.get_index_status()
            hits = retrieval.retrieve("candidate evidence", mode="legacy")
        self.assertTrue(status["index_ready"])
        self.assertEqual(status["source"], str(self.fast))
        self.assertTrue(hits)

    def test_disabled_ingestion_blocks_start_worker_and_manual_reload(self):
        with mock.patch.dict(os.environ, {"STIF_DISABLE_INGESTION": "1"}), \
             mock.patch.object(main, "run_fast_ingestion") as run_ingestion:
            with self.assertRaises(HTTPException) as start_error:
                main.start_ingestion(BackgroundTasks())
            self.assertEqual(start_error.exception.status_code, 503)
            self.assertIn("Ingestion is disabled", start_error.exception.detail)

            main._run_ingest_task("https://svce.edu.in/", 1)
            self.assertEqual(main._ingest_state["status"], "disabled")

            with self.assertRaises(HTTPException) as reload_error:
                main.index_reload()
            self.assertEqual(reload_error.exception.status_code, 503)
            self.assertIn("Index reload is disabled", reload_error.exception.detail)
            run_ingestion.assert_not_called()

        self.assertEqual(self.fast.read_bytes(), self.fast_before)
        self.assertEqual(self.old.read_bytes(), self.old_before)


if __name__ == "__main__":
    unittest.main()

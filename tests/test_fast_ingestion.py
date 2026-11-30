from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ingestion import fast_ingestion as fast
from ingestion.index_publisher import IndexPublishError
from ingestion.fast_ingestion import FastIngestionActivationError
from ingestion.runner_lock import IngestionAlreadyRunning, ingestion_lock, ingestion_lock_is_held


class Response:
    def __init__(self, body=b"", content_type="text/html", status=200, headers=None):
        self.content = body
        self.text = body.decode("utf-8", errors="replace")
        self.status_code = status
        self.headers = {"content-type": content_type, **(headers or {})}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http failure")


class FakeSession:
    def __init__(self, route):
        self.route = route
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        result = self.route(url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    def close(self):
        pass


class FastIngestionTests(unittest.TestCase):
    def test_discovery_reports_complete_and_capped_state(self):
        def route(url, _):
            if url.endswith("/"):
                return Response(b'<a href="/a">A</a>')
            return Response(b"<main>page</main>")
        result = fast.discover_urls("https://svce.edu.in/", max_pages=5,
                                    session=FakeSession(route))
        self.assertTrue(result.complete)
        self.assertEqual(result.pending_urls, [])
        capped = fast.discover_urls("https://svce.edu.in/", max_pages=1,
                                    session=FakeSession(route))
        self.assertFalse(capped.complete)
        self.assertTrue(capped.cap_reached)
        self.assertEqual(capped.pending_urls, ["https://svce.edu.in/a"])

    def test_discovery_records_out_of_scope_links_and_accepts_sitemap_seeds(self):
        def route(url, _):
            if url.endswith("/"):
                return Response(b'<a href="/a">A</a><a href="https://svec.edu.in/about">Other college</a>')
            return Response(b"<main>page</main>")
        result = fast.discover_urls("https://svce.edu.in/", max_pages=5,
                                    seed_urls=["https://svce.edu.in/from-sitemap"],
                                    session=FakeSession(route))
        self.assertIn("https://svce.edu.in/from-sitemap", result.visited_pages)
        self.assertTrue(any(item["reason"] == "outside_svce_edu_in_scope"
                            for item in result.rejected_urls))

    def test_raw_capture_preserves_exact_response_and_fetch_provenance(self):
        import hashlib

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            raw = root / "raw"
            processed = root / "processed"
            body = b"<html><title>SVCE</title><main>SVCE Tirupati exact bytes</main></html>"
            result = fast.download_document("https://svce.edu.in/page", processed_dir=processed,
                                            raw_dir=raw, session=FakeSession(lambda *_: Response(
                                                body, headers={"ETag": '"v1"'})))
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
            saved = Path(result["raw_path"])
            self.assertEqual(saved.read_bytes(), body)
            record = json.loads(next(processed.glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(record["source_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(record["final_url"], "https://svce.edu.in/page")

    def test_discovery_request_error_makes_completeness_false(self):
        result = fast.discover_urls(session=FakeSession(lambda *_: RuntimeError("offline")))
        self.assertFalse(result.complete)
        self.assertEqual(result.request_errors[0]["url"], fast.BASE_URL)
        self.assertEqual(result.request_errors[0]["error_type"], "RuntimeError")

    def test_empty_or_non_html_discovery_cannot_confirm_removals(self):
        empty = fast.discover_urls(session=FakeSession(lambda *_: Response(b"<html></html>")))
        self.assertFalse(empty.complete)
        non_html = fast.discover_urls(session=FakeSession(lambda *_: Response(b"pdf", "application/pdf")))
        self.assertFalse(non_html.complete)
        self.assertTrue(non_html.request_errors)

    def test_etag_304_reuses_successful_cache(self):
        import hashlib

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            doc_id = __import__("hashlib").sha256(b"https://svce.edu.in/page").hexdigest()[:18]
            path = root / f"{doc_id}.json"
            path.write_text(json.dumps({"url": "https://svce.edu.in/page", "text": "kept",
                                       "etag": '"v1"', "last_modified": "Mon, 01 Jan 2024 00:00:00 GMT",
                                       "source_sha256": "a" * 64,
                                       "extraction_sha256": hashlib.sha256(b"kept").hexdigest()}), encoding="utf-8")
            session = FakeSession(lambda *_: Response(status=304))
            result = fast.download_document("https://svce.edu.in/page", processed_dir=root, session=session)
            self.assertEqual(result["status"], "cached")
            self.assertEqual(session.calls[0][1]["headers"], {
                "If-None-Match": '"v1"', "If-Modified-Since": "Mon, 01 Jan 2024 00:00:00 GMT",
            })
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["text"], "kept")
            self.assertTrue(json.loads(path.read_text(encoding="utf-8"))["last_checked_at"])

    def test_unchanged_content_hash_reuses_extraction_without_validator(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            body = b"<html><title>Page</title><main>same text</main></html>"
            doc_id = __import__("hashlib").sha256(b"https://svce.edu.in/page").hexdigest()[:18]
            path = root / f"{doc_id}.json"
            path.write_text(json.dumps({"url": "https://svce.edu.in/page", "text": "cached",
                                       "source_sha256": __import__("hashlib").sha256(body).hexdigest(),
                                       "extraction_sha256": __import__("hashlib").sha256(b"cached").hexdigest()}),
                            encoding="utf-8")
            result = fast.download_document("https://svce.edu.in/page", processed_dir=root,
                                             session=FakeSession(lambda *_: Response(body)))
            self.assertEqual(result["reason"], "content_unchanged")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["text"], "cached")

    def test_missing_extraction_hash_forces_reextraction_of_unchanged_source(self):
        import hashlib

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            url = "https://svce.edu.in/page"
            body = b"<html><title>Page</title><main>new extracted text</main></html>"
            doc_id = hashlib.sha256(url.encode()).hexdigest()[:18]
            path = root / f"{doc_id}.json"
            path.write_text(json.dumps({
                "url": url, "text": "stale cached extraction",
                "source_sha256": hashlib.sha256(body).hexdigest(),
            }), encoding="utf-8")
            result = fast.download_document(url, processed_dir=root,
                                            session=FakeSession(lambda *_: Response(body)))
            updated = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "success")
            self.assertEqual(updated["text"], "new extracted text")
            self.assertEqual(updated["extraction_sha256"], hashlib.sha256(b"new extracted text").hexdigest())

    def test_unverified_cache_does_not_send_validators_or_trust_304(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            url = "https://svce.edu.in/page"
            doc_id = __import__("hashlib").sha256(url.encode()).hexdigest()[:18]
            path = root / f"{doc_id}.json"
            original = {"url": url, "text": "legacy text", "etag": '"v1"'}
            path.write_text(json.dumps(original), encoding="utf-8")
            session = FakeSession(lambda *_: Response(status=304))
            result = fast.download_document(url, processed_dir=root, session=session)
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["reason"], "unverified_cache_not_modified")
            self.assertEqual(session.calls[0][1]["headers"], {})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)

    def test_empty_failed_and_unsupported_refreshes_preserve_last_good(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            url = "https://svce.edu.in/page"
            doc_id = __import__("hashlib").sha256(url.encode()).hexdigest()[:18]
            path = root / f"{doc_id}.json"
            original = {"url": url, "text": "last known good", "etag": '"v1"'}
            path.write_text(json.dumps(original), encoding="utf-8")
            for response in (Response(b"<main></main>"), Response(b"binary", "application/octet-stream"),
                             Response(b"unavailable", status=503), RuntimeError("timeout")):
                result = fast.download_document(url, processed_dir=root, session=FakeSession(lambda *_ , r=response: r))
                self.assertIn(result["status"], {"empty", "skipped", "failed"})
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)

    def test_empty_extraction_keeps_exact_fetch_provenance(self):
        import hashlib

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            body = b"<html><body><nav>only navigation</nav></body></html>"
            result = fast.download_document("https://svce.edu.in/empty", processed_dir=root / "processed",
                                            raw_dir=root / "raw",
                                            session=FakeSession(lambda *_: Response(body)))
            self.assertEqual(result["status"], "empty")
            self.assertEqual(result["http_status"], 200)
            self.assertEqual(result["content_sha256"], hashlib.sha256(body).hexdigest())
            self.assertEqual(Path(result["raw_path"]).read_bytes(), body)

    def test_changed_content_replaces_cache_only_after_successful_extraction(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            url = "https://svce.edu.in/page"
            doc_id = __import__("hashlib").sha256(url.encode()).hexdigest()[:18]
            path = root / f"{doc_id}.json"
            path.write_text(json.dumps({"url": url, "text": "old text", "source_sha256": "old"}), encoding="utf-8")
            response = Response(b"<html><title>New</title><main>new source text</main></html>",
                                headers={"ETag": '"v2"'})
            result = fast.download_document(url, processed_dir=root, session=FakeSession(lambda *_: response))
            updated = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(result["status"], "success")
            self.assertIn("new source text", updated["text"])
            self.assertEqual(updated["etag"], '"v2"')
            self.assertNotEqual(updated["source_sha256"], "old")

    def test_corrupt_pdf_extraction_preserves_cached_record(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            url = "https://svce.edu.in/page.pdf"
            doc_id = __import__("hashlib").sha256(url.encode()).hexdigest()[:18]
            path = root / f"{doc_id}.json"
            original = {"url": url, "text": "last known good", "etag": '"v1"'}
            path.write_text(json.dumps(original), encoding="utf-8")
            response = Response(b"bad pdf", "application/pdf")
            with mock.patch.object(fast, "extract_pdf", side_effect=ValueError("bad PDF")):
                result = fast.download_document(url, processed_dir=root, session=FakeSession(lambda *_: response))
            self.assertEqual(result["status"], "failed")
            self.assertTrue(result["last_known_good_retained"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), original)

    def test_inventory_only_reconciles_on_complete_discovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            processed = root / "processed"
            processed.mkdir()
            inventory = root / "inventory.json"
            inventory.write_text(json.dumps({"version": 1, "active_urls": ["https://svce.edu.in/old"]}), encoding="utf-8")
            # Incomplete discovery unions with prior inventory.
            found = fast.DiscoveryResult(fast.BASE_URL, [fast.BASE_URL], [fast.BASE_URL],
                                        ["https://svce.edu.in/pending"], [], True, False)
            with mock.patch.object(fast, "discover_urls", return_value=found), \
                 mock.patch.object(fast, "download_document", return_value={"status": "failed"}), \
                 mock.patch("ingestion.build_fast_index.build_index", return_value={"published": True, "sha256": "a" * 64}):
                fast.run_ingestion(processed_dir=processed, raw_dir=root / "raw", index_dir=root / "index",
                                   reports_dir=root / "reports", inventory_path=inventory)
            self.assertEqual(set(json.loads(inventory.read_text(encoding="utf-8"))["active_urls"]),
                             {fast.BASE_URL, "https://svce.edu.in/old"})
            # Complete discovery confirms a removed source.
            found.complete = True
            found.pending_urls = []
            with mock.patch.object(fast, "discover_urls", return_value=found), \
                 mock.patch.object(fast, "download_document", return_value={"status": "success"}), \
                 mock.patch("ingestion.build_fast_index.build_index", return_value={"published": True, "sha256": "b" * 64}):
                report = fast.run_ingestion(processed_dir=processed, raw_dir=root / "raw", index_dir=root / "index",
                                            reports_dir=root / "reports", inventory_path=inventory)
            self.assertEqual(report["removed_sources"], ["https://svce.edu.in/old"])
            self.assertEqual(json.loads(inventory.read_text(encoding="utf-8"))["active_urls"], [fast.BASE_URL])

    def test_post_publish_inventory_failure_carries_rollback_report(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            found = fast.DiscoveryResult(fast.BASE_URL, [fast.BASE_URL, "https://svce.edu.in/page"],
                                         [fast.BASE_URL, "https://svce.edu.in/page"], [], [], False, True)
            build_report = {"published": True, "status": "published", "sha256": "a" * 64,
                            "backup": "previous.jsonl"}
            with mock.patch.object(fast, "discover_urls", return_value=found), \
                 mock.patch.object(fast, "download_document", return_value={"status": "success"}), \
                 mock.patch("ingestion.build_fast_index.build_index", return_value=build_report), \
                 mock.patch.object(fast, "write_inventory", side_effect=OSError("inventory write")), \
                 mock.patch("ingestion.index_publisher.rollback_index", side_effect=OSError("rollback failure")):
                with self.assertRaises(FastIngestionActivationError) as error:
                    fast.run_ingestion(processed_dir=root / "processed", raw_dir=root / "raw",
                                       index_dir=root / "index_fast", reports_dir=root / "reports",
                                       inventory_path=root / "fast_active_sources.json")
            self.assertTrue(error.exception.report["published"])
            self.assertEqual(error.exception.report["sha256"], "a" * 64)

    def test_legacy_cache_seeds_inventory_conservatively(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            processed = root / "processed"
            processed.mkdir()
            legacy = "https://svce.edu.in/orphan"
            (processed / "legacy.json").write_text(json.dumps({"url": legacy, "text": "cached"}), encoding="utf-8")
            active, existed = fast.load_inventory(root / "missing.json", processed)
            self.assertFalse(existed)
            self.assertEqual(active, {legacy})

    def test_registry_sync_receives_discovery_before_index_build(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            found = fast.DiscoveryResult(fast.BASE_URL, [fast.BASE_URL], [fast.BASE_URL], [], [], False, True)
            order = []
            def sync(observations, *, active_urls=None):
                order.append("registry")
                self.assertEqual(observations[0]["url"], fast.BASE_URL)
                self.assertTrue(observations[0]["success"])
                return {"created": 1, "source_bindings": {
                    fast.BASE_URL: {"source_id": "registry-issued-id", "content_hash": "a" * 64,
                                        "academic_year": "2025-26", "verification_status": "OFFICIAL_UNVERIFIED"}
                }}
            def build(*args, **kwargs):
                order.append("build")
                self.assertEqual(kwargs["registry_sources"][fast.BASE_URL]["source_id"], "registry-issued-id")
                return {"published": True, "sha256": "a" * 64}
            with mock.patch.object(fast, "discover_urls", return_value=found), \
                 mock.patch.object(fast, "download_document", return_value={"status": "success", "url": fast.BASE_URL}), \
                 mock.patch("ingestion.build_fast_index.build_index", side_effect=build):
                report = fast.run_ingestion(processed_dir=root / "processed", raw_dir=root / "raw",
                                            index_dir=root / "index", reports_dir=root / "reports",
                                            inventory_path=root / "inventory.json", registry_sync=sync)
            self.assertEqual(order, ["registry", "build"])
            self.assertEqual(report["source_registry"]["created"], 1)
            self.assertEqual(report["source_registry"]["source_bindings"][fast.BASE_URL]["source_id"],
                             "registry-issued-id")
            self.assertEqual(report["source_registry"]["source_bindings"][fast.BASE_URL]["verification_status"],
                             "OFFICIAL_UNVERIFIED")

    def test_disabled_runner_does_not_create_directories_or_start_discovery(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with mock.patch.dict("os.environ", {"STIF_DISABLE_INGESTION": "1"}), \
                 mock.patch.object(fast, "discover_urls") as discover:
                with self.assertRaisesRegex(IndexPublishError, "disabled by STIF_DISABLE_INGESTION"):
                    fast.run_ingestion(
                        raw_dir=root / "raw", processed_dir=root / "processed",
                        index_dir=root / "index", reports_dir=root / "reports",
                        inventory_path=root / "inventory.json",
                    )
            discover.assert_not_called()
            self.assertFalse((root / "raw").exists())

    def test_registry_failure_prevents_index_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            found = fast.DiscoveryResult(fast.BASE_URL, [fast.BASE_URL], [fast.BASE_URL], [], [], False, True)
            with mock.patch.object(fast, "discover_urls", return_value=found), \
                 mock.patch.object(fast, "download_document", return_value={"status": "success", "url": fast.BASE_URL}), \
                 mock.patch("ingestion.build_fast_index.build_index") as build:
                with self.assertRaisesRegex(RuntimeError, "registry unavailable"):
                    fast.run_ingestion(processed_dir=root / "processed", raw_dir=root / "raw",
                                       index_dir=root / "index", reports_dir=root / "reports",
                                       inventory_path=root / "inventory.json",
                                       registry_sync=lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("registry unavailable")))
            build.assert_not_called()

    def test_cached_extraction_checksum_mismatch_is_not_reused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "corrupt.json"
            path.write_text(json.dumps({"url": "https://svce.edu.in/x", "text": "corrupted text",
                                       "extraction_sha256": "0" * 64}), encoding="utf-8")
            self.assertIsNone(fast._read_cache(path))

    def test_runner_lock_rejects_overlap(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".fast_ingestion.lock"
            with ingestion_lock(path):
                self.assertTrue(ingestion_lock_is_held(path))
                with self.assertRaises(IngestionAlreadyRunning):
                    with ingestion_lock(path):
                        pass
            self.assertFalse(ingestion_lock_is_held(path))


if __name__ == "__main__":
    unittest.main()

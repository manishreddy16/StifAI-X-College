from __future__ import annotations

import uuid
from contextlib import nullcontext
from unittest import mock

from api import source_eligibility as eligibility
from api import source_registry
from api import retrieval as retrieval_module
from tests._campus_support import DbTestCase, T0
from tests.fixtures.serving import serving, tmpdir, write_jsonl


class SourceEligibilityTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict("os.environ", {"STIF_ENV": "production"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.session = mock.patch.object(eligibility.db, "session", return_value=nullcontext(self.conn))
        self.session.start()
        self.addCleanup(self.session.stop)
        self.records = []
        for suffix, digest in (("one", "a" * 64), ("two", "b" * 64)):
            url = f"https://svce.edu.in/{suffix}"
            source_registry.register_discovery(
                self.conn, [{"url": url, "title": suffix, "content_hash": digest, "success": True}], now=T0
            )
            item = self.conn.execute("SELECT * FROM source_registry WHERE canonical_url=?", (url,)).fetchone()
            item = dict(zip(item.keys(), (item[key] for key in item.keys())))
            self.conn.execute(
                "UPDATE source_registry SET verification_status='VERIFIED' WHERE source_id=?",
                (item["source_id"],),
            )
            self.records.append({**item, "verification_status": "VERIFIED", "is_active": True})
        self.snapshot = {item["source_id"]: item for item in self.records}
        self.snapshot_patch = mock.patch.object(eligibility, "_snapshot", return_value=self.snapshot)
        self.snapshot_patch.start()
        self.addCleanup(self.snapshot_patch.stop)

    def ref(self, record):
        return {"source_id": record["source_id"], "content_hash": record["content_hash"],
                "url": record["canonical_url"], "canonical_url": record["canonical_url"],
                "title": record["page_title"], "doc_id": record["source_id"]}

    def test_verified_source_is_eligible(self):
        hit = {"text": "evidence", "source_refs": [self.ref(self.records[0])]}
        self.assertEqual(eligibility.filter_verified_hits([hit])[0]["source_id"], self.records[0]["source_id"])

    def test_unverified_rejected_and_revoked_sources_are_excluded(self):
        ref = self.ref(self.records[0])
        for status in ("OFFICIAL_UNVERIFIED", "REJECTED"):
            self.conn.execute("UPDATE source_registry SET verification_status=? WHERE source_id=?",
                              (status, ref["source_id"]))
            self.assertEqual(eligibility.filter_verified_hits([{"source_refs": [ref]}]), [])
        self.conn.execute("UPDATE source_registry SET verification_status='VERIFIED', is_active=0 WHERE source_id=?",
                          (ref["source_id"],))
        self.assertEqual(eligibility.filter_verified_hits([{"source_refs": [ref]}]), [])

    def test_changed_content_missing_identity_or_hash_is_excluded(self):
        ref = self.ref(self.records[0])
        self.conn.execute("UPDATE source_registry SET content_hash=? WHERE source_id=?",
                          ("c" * 64, ref["source_id"]))
        self.assertEqual(eligibility.filter_verified_hits([{"source_refs": [ref]}]), [])
        for bad in ({**ref, "source_id": "missing"}, {key: value for key, value in ref.items() if key != "content_hash"}):
            self.assertEqual(eligibility.filter_verified_hits([{"source_refs": [bad]}]), [])

    def test_explicit_academic_year_requires_matching_registry_year(self):
        record = self.records[0]
        self.conn.execute("UPDATE source_registry SET academic_year='2025-26' WHERE source_id=?",
                          (record["source_id"],))
        record["academic_year"] = "2025-26"
        hit = {"source_refs": [self.ref(record)]}
        good_filter = eligibility.prepare_verified_hit_filter("placement for 2025-26")
        bad_filter = eligibility.prepare_verified_hit_filter("placement for 2024-25")
        self.assertIsNotNone(good_filter(hit))
        self.assertIsNone(bad_filter(hit))

    def test_deduplicated_chunk_keeps_only_independently_eligible_refs(self):
        first, second = self.records
        self.conn.execute("UPDATE source_registry SET verification_status='REJECTED' WHERE source_id=?",
                          (first["source_id"],))
        hit = {"text": "shared passage", "source_refs": [self.ref(first), self.ref(second)]}
        result = eligibility.filter_verified_hits([hit])
        self.assertEqual([item["source_id"] for item in result[0]["source_refs"]], [second["source_id"]])
        self.assertEqual(result[0]["source_id"], second["source_id"])

    def test_database_or_snapshot_failure_fails_closed(self):
        hit = {"source_refs": [self.ref(self.records[0])]}
        with mock.patch.object(eligibility.db, "session", side_effect=RuntimeError("offline")):
            self.assertEqual(eligibility.filter_verified_hits([hit]), [])
        with mock.patch.object(eligibility, "_snapshot", side_effect=ValueError("corrupt")):
            self.assertEqual(eligibility.filter_verified_hits([hit]), [])

    def test_identity_is_canonical_registry_identity_not_url_only(self):
        ref = self.ref(self.records[0])
        ref["source_id"] = str(uuid.uuid4())
        self.assertEqual(eligibility.filter_verified_hits([{"source_refs": [ref]}]), [])

    def test_governance_filter_runs_before_candidate_truncation(self):
        rows = [{"chunk_id": f"blocked-{i}", "doc_id": f"blocked-{i}", "url": f"https://svce.edu.in/{i}",
                 "title": "Library borrowing period", "text": "Library borrowing period details and borrowing rules."
                 } for i in range(50)]
        rows.append({"chunk_id": "eligible-last", "doc_id": "eligible-last",
                     "url": "https://svce.edu.in/eligible", "title": "Library borrowing period",
                     "text": "Library borrowing period details and borrowing rules."})
        with tmpdir() as temp:
            path = write_jsonl(temp / "chunks.jsonl", rows)
            with serving(path):
                hits = retrieval_module.retrieve("library borrowing period", limit=1,
                                                 eligibility_filter=lambda hit: hit if hit["chunk_id"] == "eligible-last" else None)
        self.assertEqual([hit["chunk_id"] for hit in hits], ["eligible-last"])

from __future__ import annotations

from api import source_registry as sr
from api.errors import Conflict, ValidationFailed
from tests._campus_support import DbTestCase, GOOD_PASSWORD, T0
from api import auth_service


class SourceRegistryTests(DbTestCase):
    def setUp(self):
        super().setUp()
        self.admin = auth_service.create_user(
            self.conn, email="registry-admin@example.test", full_name="Registry Admin",
            password=GOOD_PASSWORD, role="admin", now=T0,
        )

    def observe(self, url="https://www.svce.edu.in/admissions/?utm_source=test", digest="a" * 64, success=True):
        return sr.register_discovery(self.conn, [{"url": url, "title": "Admissions", "content_hash": digest,
                                                   "success": success}], now=T0)

    def get_one(self):
        return sr.list_sources(self.conn)["items"][0]

    def review(self, source, target, notes="Reviewed official evidence"):
        return sr.review_source(self.conn, source["source_id"], target=target, reviewer_id=self.admin.id,
                                reviewer_email=self.admin.email, notes=notes, academic_year="2026-27")

    def test_migration_creates_registry_constraints_and_history(self):
        tables = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertTrue({"source_registry", "source_review_history"} <= tables)
        self.assertEqual([r[0] for r in self.conn.execute("SELECT version FROM schema_migrations")], [1, 2])

    def test_discovery_canonicalizes_duplicates_and_defaults_unverified(self):
        self.observe()
        self.observe("https://svce.edu.in/admissions")
        rows = sr.list_sources(self.conn)["items"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["canonical_url"], "https://svce.edu.in/admissions")
        self.assertEqual(rows[0]["verification_status"], "OFFICIAL_UNVERIFIED")
        result = self.observe()
        self.assertEqual(
            result["source_bindings"]["https://svce.edu.in/admissions"]["verification_status"],
            "OFFICIAL_UNVERIFIED",
        )
        self.assertEqual(rows[0]["last_successfully_checked_at"], "2026-11-19T10:00:00Z")
        self.assertEqual(len(rows[0].get("history", [])), 0)

    def test_non_svce_urls_rejected(self):
        with self.assertRaises(ValidationFailed):
            self.observe("https://example.org/fake")

    def test_verified_source_hash_change_requires_review_and_records_history(self):
        self.observe()
        source = self.get_one()
        self.review(source, "VERIFIED")
        sr.register_discovery(self.conn, [{"url": source["canonical_url"], "title": "Admissions",
                                          "content_hash": "b" * 64, "success": True}], now=T0)
        changed = sr.get_source(self.conn, source["source_id"])
        self.assertEqual(changed["verification_status"], "OFFICIAL_UNVERIFIED")
        result = sr.register_discovery(self.conn, [{"url": source["canonical_url"], "title": "Admissions",
                                                    "content_hash": "b" * 64, "success": True}], now=T0)
        self.assertEqual(
            result["source_bindings"][source["canonical_url"]]["verification_status"],
            "OFFICIAL_UNVERIFIED",
        )
        self.assertIsNone(changed["reviewer_id"])
        self.assertEqual([e["action"] for e in changed["history"]],
                         ["DISCOVERED", "REVIEW_DECISION", "CONTENT_CHANGED_REVIEW_REQUIRED"])

    def test_failed_or_incomplete_observation_does_not_advance_checked_time_or_status(self):
        self.observe()
        source = self.get_one()
        self.review(source, "VERIFIED")
        before = sr.get_source(self.conn, source["source_id"])
        sr.register_discovery(self.conn, [{"url": source["canonical_url"], "success": False}], now=T0)
        after = sr.get_source(self.conn, source["source_id"])
        self.assertEqual(after["verification_status"], "VERIFIED")
        self.assertEqual(after["last_successfully_checked_at"], before["last_successfully_checked_at"])

    def test_only_explicit_complete_discovery_deactivates_and_rediscovery_reactivates(self):
        self.observe()
        source = self.get_one()
        sr.register_discovery(self.conn, [], now=T0)
        self.assertTrue(sr.get_source(self.conn, source["source_id"])["is_active"])
        sr.register_discovery(self.conn, [], active_urls=set(), now=T0)
        removed = sr.get_source(self.conn, source["source_id"])
        self.assertFalse(removed["is_active"])
        sr.register_discovery(self.conn, [{"url": source["canonical_url"], "success": True}], now=T0)
        restored = sr.get_source(self.conn, source["source_id"])
        self.assertTrue(restored["is_active"])
        self.assertEqual([e["action"] for e in restored["history"]][-2:],
                         ["SOURCE_DEACTIVATED", "SOURCE_REACTIVATED"])

    def test_rejected_cannot_be_verified_without_explicit_reopen(self):
        self.observe()
        source = self.get_one()
        rejected = self.review(source, "REJECTED", "Superseded source")
        with self.assertRaises(Conflict):
            self.review(rejected, "VERIFIED")
        reopened = sr.review_source(self.conn, source["source_id"], target="OFFICIAL_UNVERIFIED",
                                    reviewer_id=self.admin.id, reviewer_email=self.admin.email,
                                    notes="Reopened for fresh assessment", action="REOPENED")
        self.assertEqual(reopened["verification_status"], "OFFICIAL_UNVERIFIED")
        self.assertEqual(sr.review_source(self.conn, source["source_id"], target="VERIFIED",
                                          reviewer_id=self.admin.id, reviewer_email=self.admin.email,
                                          notes="Evidence checked")["verification_status"], "VERIFIED")

    def test_conflict_resolution_requires_explicit_review_and_history_is_append_only(self):
        self.observe()
        source = self.get_one()
        conflict = self.review(source, "CONFLICTING", "Two current pages disagree")
        self.review(conflict, "VERIFIED", "Reviewed and resolved against the signed notice")
        verified = sr.get_source(self.conn, source["source_id"])
        self.assertEqual(verified["verification_status"], "VERIFIED")
        self.assertEqual([e["to_status"] for e in verified["history"]],
                         ["OFFICIAL_UNVERIFIED", "CONFLICTING", "VERIFIED"])

    def test_required_reason_and_pagination_validation(self):
        self.observe()
        source = self.get_one()
        with self.assertRaises(ValidationFailed):
            self.review(source, "OUTDATED", "")
        self.assertEqual(sr.list_sources(self.conn, page=1, page_size=1)["total"], 1)
        with self.assertRaises(ValidationFailed):
            sr.list_sources(self.conn, status="APPROVED")

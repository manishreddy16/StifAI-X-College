from __future__ import annotations

import hashlib
import os
import unittest
from unittest import mock
from fastapi.testclient import TestClient

from api import main, retrieval


def hit(*, status="VERIFIED", source_id="source-1", url="https://svce.edu.in/admissions"):
    row = {
        "chunk_id": "admissions-1",
        "doc_id": "admissions",
        "url": url,
        "title": "Admissions",
        "text": "SVCE Tirupati admissions information.",
        "verification_status": status,
        "source_refs": [{
            "doc_id": "admissions",
            "title": "Admissions",
            "url": url,
            "canonical_url": url,
            "source_id": source_id,
            "content_hash": hashlib.sha256(b"admissions").hexdigest(),
            "verification_status": status,
        }],
    }
    return row


class ConversationIntentTests(unittest.TestCase):
    def test_complete_message_matrix_without_index_or_llm(self):
        greetings = ("hi", "hello", "hey", "good morning", "how are you?",
                     "what's up?", "thank you", "bye")
        for message in greetings:
            with self.subTest(message=message), \
                 mock.patch.object(retrieval, "retrieve") as retrieve, \
                 mock.patch.object(retrieval, "_generate_with_llm") as generate:
                result = retrieval.answer_question(message)
            self.assertEqual(result["mode"], "conversational")
            retrieve.assert_not_called()
            generate.assert_not_called()

        factual = (
            "What courses does SVCE offer?",
            "What is the admission process?",
            "What are the fees?",
            "Tell me about placements.",
            "What is the principal office contact number?",
        )
        for message in factual:
            with self.subTest(message=message), \
                 mock.patch.object(retrieval, "legacy_retrieval_enabled", return_value=False), \
                 mock.patch.object(retrieval, "retrieve") as retrieve, \
                 mock.patch.object(retrieval, "_generate_with_llm") as generate:
                result = retrieval.answer_question(message)
            self.assertEqual(result["mode"], "index_unavailable")
            retrieve.assert_not_called()
            generate.assert_not_called()

        mixed = (
            ("Hi, what courses are offered?", "Hey!"),
            ("Hello, what is the admission process?", "Hey!"),
        )
        for message, greeting in mixed:
            with self.subTest(message=message), \
                 mock.patch.object(retrieval, "legacy_retrieval_enabled", return_value=False), \
                 mock.patch.object(retrieval, "retrieve") as retrieve, \
                 mock.patch.object(retrieval, "_generate_with_llm") as generate:
                result = retrieval.answer_question(message)
            self.assertIn(greeting, result["answer"])
            self.assertEqual(result["mode"], "index_unavailable")
            retrieve.assert_not_called()
            generate.assert_not_called()

        unrelated = (
            "What is the capital of Japan?",
            "Tell me a joke.",
            "Write a poem.",
        )
        for message in unrelated:
            with self.subTest(message=message), \
                 mock.patch.object(retrieval, "retrieve") as retrieve, \
                 mock.patch.object(retrieval, "_generate_with_llm") as generate:
                result = retrieval.answer_question(message)
            self.assertEqual(result["mode"], "scope_redirect")
            retrieve.assert_not_called()
            generate.assert_not_called()

    def test_api_validation_and_chat_pipeline(self):
        client = TestClient(main.app)
        greeting = client.post("/api/v1/chat", json={"message": "hi"})
        self.assertEqual(greeting.status_code, 200)
        self.assertEqual(greeting.json()["mode"], "conversational")

        empty = client.post("/api/v1/chat", json={"message": "   "})
        self.assertEqual(empty.status_code, 422)

        punctuation = client.post("/api/v1/chat", json={"message": "!!!"})
        self.assertEqual(punctuation.status_code, 422)

        too_long = client.post("/api/v1/chat", json={"message": "x" * 3001})
        self.assertEqual(too_long.status_code, 422)

        unrelated = client.post(
            "/api/v1/chat",
            json={"message": "What is the capital of Japan?"},
        )
        self.assertEqual(unrelated.status_code, 200)
        self.assertEqual(unrelated.json()["mode"], "scope_redirect")
    def test_common_greetings_do_not_retrieve(self):
        messages = (
            "Hi", "hello!", "HEY", "What's up?", "How are you?",
            "Good morning", "Good afternoon.", "Good evening",
            "Thank you", "Thanks", "Bye", "See you",
        )
        for message in messages:
            with self.subTest(message=message), mock.patch.object(retrieval, "retrieve") as retrieve:
                result = retrieval.answer_question(message)
                retrieve.assert_not_called()
            self.assertEqual(result["mode"], "conversational")
            self.assertTrue(result["answer"])

    def test_greeting_with_college_question_runs_evidence_path(self):
        with mock.patch.object(retrieval, "retrieve", return_value=[]), \
             mock.patch.object(retrieval, "get_index_status", return_value={"index_ready": True}), \
             mock.patch.object(retrieval, "legacy_retrieval_enabled", return_value=False):
            result = retrieval.answer_question("Hi, what is the admission process?")
        self.assertIn("Hey!", result["answer"])
        self.assertIn("SVCE-specific answer", result["answer"])

    def test_genuine_college_question_is_not_treated_as_greeting(self):
        kind, remainder = retrieval.classify_conversational_message(
            "What is the B.Tech admission process?"
        )
        self.assertEqual(kind, "other")
        self.assertIsNone(remainder)

    def test_unrelated_question_is_redirected(self):
        result = retrieval.answer_question("What is the weather tomorrow?")
        self.assertEqual(result["mode"], "scope_redirect")
        self.assertIn("SVCE", result["answer"])

    def test_greeting_works_with_empty_index(self):
        with mock.patch.object(retrieval, "retrieve") as retrieve, \
             mock.patch.object(retrieval, "get_index_status", return_value={"index_ready": False}):
            result = retrieval.answer_question("Hello")
        retrieve.assert_not_called()
        self.assertEqual(result["mode"], "conversational")


class EvidenceEligibilityTests(unittest.TestCase):
    def test_verified_evidence_remains_eligible(self):
        self.assertEqual(retrieval._answer_eligible_hits([hit(status="VERIFIED")])[0]["source_id"], "source-1")

    def test_bound_provisional_evidence_is_separate_from_verified(self):
        result = retrieval._answer_eligible_hits([hit(status="PROVISIONALLY_ELIGIBLE")])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_refs"][0]["verification_status"], "PROVISIONALLY_ELIGIBLE")

    def test_unbound_provisional_evidence_is_excluded(self):
        row = hit(status="PROVISIONALLY_ELIGIBLE")
        row["source_refs"][0].pop("source_id")
        self.assertEqual(retrieval._answer_eligible_hits([row]), [])

    def test_quarantined_ambiguous_and_mixed_content_is_excluded(self):
        self.assertEqual(retrieval._answer_eligible_hits([hit(status="QUARANTINED")]), [])
        mixed = hit(status="VERIFIED")
        mixed["source_refs"].append({
            "url": "https://www.svec.edu.in/admissions",
            "verification_status": "QUARANTINED",
            "source_id": "foreign",
            "content_hash": hashlib.sha256(b"foreign").hexdigest(),
        })
        result = retrieval._answer_eligible_hits([mixed])
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]["source_refs"]), 1)

    def test_untraceable_legacy_chunk_is_blocked_in_staging(self):
        row = hit(status="NEEDS_VERIFICATION")
        row["source_refs"][0].pop("source_id")
        with mock.patch.dict(os.environ, {"STIF_ENV": "staging"}):
            self.assertEqual(retrieval._answer_eligible_hits([row]), [])

    def test_provisional_answer_requires_confirmation_disclosure_in_llm_context(self):
        row = hit(status="PROVISIONALLY_ELIGIBLE")
        with mock.patch.object(retrieval, "_openrouter_configuration",
                               return_value=("test-key", "test-model", "https://openrouter.ai/api/v1")), \
             mock.patch.object(retrieval.requests, "post") as post:
            response = mock.Mock()
            response.status_code = 200
            response.raise_for_status.return_value = None
            response.json.return_value = {"choices": [{"finish_reason": "stop",
                                                       "message": {"content": "The page lists admissions. [Source 1]"}}]}
            post.return_value = response
            result = retrieval._generate_with_llm("What is admission?", [row])
        self.assertIn("[Source 1]", result)
        system = post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn("PROVISIONALLY ELIGIBLE", system)
        self.assertIn("confirm", system.lower())


if __name__ == "__main__":
    unittest.main()

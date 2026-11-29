from __future__ import annotations

import unittest

from api.retrieval import resolve_follow_up


class ConversationContextTests(unittest.TestCase):
    def test_svce_046_department_follow_up_uses_explicit_prior_user_department(self):
        rewritten, clarification = resolve_follow_up(
            "What about its fees?",
            ["For the CSE department, which laboratory information does SVCE Tirupati publish?"],
        )
        self.assertIsNone(clarification)
        self.assertEqual(rewritten, "What about CSE department's fees?")

    def test_multiple_prior_departments_require_clarification(self):
        rewritten, clarification = resolve_follow_up(
            "What about that department's laboratories?", ["Compare CSE and IT departments."],
        )
        self.assertIsNone(rewritten)
        self.assertIn("Which SVCE Tirupati department", clarification)

    def test_regulation_and_year_references_resolve_only_from_user_turns(self):
        rewritten, clarification = resolve_follow_up(
            "Does that regulation apply in the same academic year?",
            ["I am asking about R23 for academic year 2024/25."],
        )
        self.assertIsNone(clarification)
        self.assertEqual(rewritten, "Does R23 apply in the 2024-25?")

    def test_missing_user_turn_context_does_not_infer_from_prior_assistant_claims(self):
        rewritten, clarification = resolve_follow_up("What about that regulation?", [])
        self.assertIsNone(rewritten)
        self.assertIn("Which SVCE academic regulation", clarification)

    def test_unrelated_follow_up_remains_unchanged(self):
        question = "What are the current library hours?"
        self.assertEqual(resolve_follow_up(question, ["For CSE, list the labs."]), (question, None))


if __name__ == "__main__":
    unittest.main()

"""Private diagnostics must not control published failure descriptions."""

import unittest

from dependency_failures import REASONS, ReviewBlocked


class FailureTests(unittest.TestCase):
    def test_known_codes_provide_fixed_stages_and_keep_diagnostics_private(self):
        for code, (stage, explanation, step) in REASONS.items():
            with self.subTest(code=code):
                error = ReviewBlocked("private source and credentials", code)
                self.assertEqual(code, error.code)
                self.assertEqual(stage, error.stage)
                self.assertEqual("private source and credentials", str(error))
                self.assertNotIn(str(error), explanation + step)

    def test_legacy_and_unrecognized_codes_have_no_publishable_classification(self):
        for code in (None, "untrusted\nsecret", "unknown"):
            with self.subTest(code=code):
                error = ReviewBlocked("private", code)
                self.assertIsNone(error.code)
                self.assertIsNone(error.stage)


if __name__ == "__main__":
    unittest.main()

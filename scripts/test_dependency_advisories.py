"""Intent (requested): a dependency is held when its own source repository has
published an advisory that covers the target version, even when GitHub's database
has no entry, and a wrongly written publisher range alone doesn't hold a fixed
version.

testdata/advisories.json holds GitHub's real answers, cut to the fields read.
"""

import copy
import json
import unittest
from pathlib import Path

import dependency_advisories as advisories
from dependency_failures import ReviewBlocked

ANSWERS = json.loads(
    (Path(__file__).parent / "testdata" / "advisories.json").read_text()
)
CODEQL = "github/codeql-action"
HARDEN = "step-security/harden-runner"
PRETTIER = "prettier/prettier"
BLACK = "psf/black"


def listing(repository):
    return f"/repos/{repository}/security-advisories?state=published&per_page=100"


class Answers:
    """Serve the saved answers; as_of hides advisories not yet published then."""

    def __init__(self, as_of=None):
        self.data = copy.deepcopy(ANSWERS)
        self.as_of = as_of
        self.failing = ()

    def request(self, method, path, expression="."):
        if path.startswith(self.failing):
            raise OSError("GitHub is unavailable")
        # GitHub's `affects` filter is not under test here; no entry names a target.
        if "&affects=" in path:
            return []
        batch = copy.deepcopy(self.data[path])
        if self.as_of:
            batch = [
                item
                for item in batch
                if "published_at" not in item
                or item["published_at"][:10] <= self.as_of
            ]
        return batch

    def global_entry(self, ghsa):
        return self.data[f"/advisories?ghsa_id={ghsa}"][0]

    def published(self, repository, ghsa):
        return next(a for a in self.data[listing(repository)] if a["ghsa_id"] == ghsa)


def check(client, repository, version):
    ecosystem, name = {
        PRETTIER: ("npm", "prettier"),
        BLACK: ("pip", "black"),
    }.get(repository, ("actions", repository))
    advisories.check_publisher(client, ecosystem, {name}, version, repository)


class SavedAnswerTests(unittest.TestCase):
    def test_versions_a_publisher_lists_are_held(self):
        for repository, version, day in (
            (CODEQL, "v4.39.6", "2026-12-17"),
            (PRETTIER, "3.9.0", None),
            (PRETTIER, "3.9.9", None),
            (BLACK, "26.9.0", None),
            (BLACK, "26.10.0", None),
            (HARDEN, "v2.11.0", None),
            (HARDEN, "v2.11.1", None),
        ):
            with self.subTest(repository=repository, version=version):
                with self.assertRaises(ReviewBlocked) as held:
                    check(Answers(day), repository, version)
                self.assertEqual("advisory_found", held.exception.code)

    def test_fixed_and_unaffected_versions_pass(self):
        for repository, version, day in (
            (CODEQL, "v4.39.5", "2026-12-10"),
            (CODEQL, "v4.39.7", None),
            (PRETTIER, "3.9.10", None),
            (BLACK, "26.10.1", None),
            (HARDEN, "v2.24.0", None),
            (HARDEN, "v2.24.1", None),
        ):
            with self.subTest(repository=repository, version=version):
                check(Answers(day), repository, version)


class WrongRangeTests(unittest.TestCase):
    """harden-runner publishes "> 0.12.0" for a flaw that 2.12.0 fixed."""

    GHSA = "GHSA-mxr3-8whj-j74r"

    def assertHeld(self, client, code):
        with self.assertRaises(ReviewBlocked) as held:
            check(client, HARDEN, "v2.24.1")
        self.assertEqual(code, held.exception.code)

    def test_github_range_replaces_it_only_while_every_detail_agrees(self):
        def missing(entry, client):
            client.data[f"/advisories?ghsa_id={self.GHSA}"] = []

        for label, change in {
            "missing entry": missing,
            "withdrawn": lambda e, c: e.update(withdrawn_at="2026-01-01T00:00:00Z"),
            "unreviewed": lambda e, c: e.update(type="unreviewed"),
            "other ecosystem": lambda e, c: e["vulnerabilities"][0]["package"].update(
                ecosystem="npm"
            ),
            "other package": lambda e, c: e["vulnerabilities"][0]["package"].update(
                name="step-security/other"
            ),
            "other fix": lambda e, c: e["vulnerabilities"][0].update(
                first_patched_version="2.13.0"
            ),
        }.items():
            with self.subTest(label):
                client = Answers()
                change(client.global_entry(self.GHSA), client)
                self.assertHeld(client, "advisory_found")

    def test_github_range_that_covers_the_target_still_holds(self):
        client = Answers()
        client.global_entry(self.GHSA)["vulnerabilities"][0][
            "vulnerable_version_range"
        ] = ">= 0.12.0, < 3.0.0"
        self.assertHeld(client, "advisory_found")

    def test_a_range_that_stops_at_its_post_release_fix_is_not_wrong(self):
        client = Answers()
        # Other harden-runner advisories cover this target and would mask the result.
        advisory = client.published(HARDEN, self.GHSA)
        client.data[listing(HARDEN)] = [advisory]
        row = advisory["vulnerabilities"][0]
        row.update(
            vulnerable_version_range="< 2.12.0.post1", patched_versions="2.12.0.post1"
        )
        reviewed = client.global_entry(self.GHSA)["vulnerabilities"][0]
        reviewed.update(
            vulnerable_version_range="< 2.12.0", first_patched_version="2.12.0.post1"
        )
        with self.assertRaises(ReviewBlocked):
            check(client, HARDEN, "v2.12.0")

    def test_a_failed_or_incomplete_read_holds(self):
        for failing in (listing(HARDEN), f"/advisories?ghsa_id={self.GHSA}"):
            with self.subTest(failing):
                client = Answers()
                client.failing = (failing,)
                self.assertHeld(client, "advisory_unavailable")
        client = Answers()
        client.data[listing(HARDEN)] *= 20
        self.assertHeld(client, "advisory_unavailable")

    def test_an_unreadable_publisher_range_holds(self):
        client = Answers()
        row = client.published(HARDEN, self.GHSA)["vulnerabilities"][0]
        row["vulnerable_version_range"] = "all versions before the fix"
        self.assertHeld(client, "advisory_unavailable")


class ReviewedReadingTests(unittest.TestCase):
    """The prettier reading is tied to the exact text the publisher wrote."""

    def test_any_publisher_edit_ends_the_reading(self):
        for key, value in (
            ("vulnerable_version_range", ">=3.9.0, <=3.9.10; 3.9.10 tested"),
            ("patched_versions", "3.9.11"),
        ):
            with self.subTest(key):
                client = Answers()
                advisory = client.published(PRETTIER, "GHSA-4cm8-f57v-mqm6")
                advisory["vulnerabilities"][0][key] = value
                with self.assertRaises(ReviewBlocked) as held:
                    check(client, PRETTIER, "3.9.10")
                self.assertEqual("advisory_unavailable", held.exception.code)


class NameTests(unittest.TestCase):
    def test_another_repositorys_action_on_the_page_does_not_hold_this_one(self):
        # github/gh-aw publishes GHSA-rh8x-x68m-9c93 for an Action in a second
        # repository.
        row = {
            "package": {"ecosystem": "actions", "name": "github/gh-aw-actions/setup"},
            "vulnerable_version_range": ">= 0.87.5, <= 1.4.5",
            "patched_versions": None,
        }
        client = Answers()
        client.data[listing("github/gh-aw")] = [
            {"ghsa_id": "GHSA-rh8x-x68m-9c93", "vulnerabilities": [row]}
        ]
        client.data["/advisories?ghsa_id=GHSA-rh8x-x68m-9c93"] = []
        check(client, "github/gh-aw", "v1.2.2")
        client.data[listing("github/gh-aw-actions")] = client.data[
            listing("github/gh-aw")
        ]
        with self.assertRaises(ReviewBlocked):
            check(client, "github/gh-aw-actions", "v1.3.0")


class RangeTests(unittest.TestCase):
    def test_limits_mean_all_and_bare_versions_or_alternatives_mean_any(self):
        for text, version, expected in (
            (">= 4.0.0 and < 4.39.7", "4.39.7", False),
            (">= 4.0.0, < 4.39.7", "v4.39.6", True),
            ("26.9.0, 26.10.0", "26.10.0", True),
            ("26.9.0, 26.10.0", "26.10.1", False),
            # The range CodeQL Action's GHSA-vqf5-2xx6-9wfm publishes.
            (">= 3.26.11 and <= 3.28.2, or >= 2.26.11 and < 3", "2.27.0", True),
            (">= 3.26.11 and <= 3.28.2, or >= 2.26.11 and < 3", "3.28.3", False),
            ("< v2.14.2", "v2.14.1", True),
            ("2.15.1", "2.15.1", True),
            ("<= 1.2.3", "1.2.3.post1", True),
            ("< 1.2.3.post1", "1.2.3.post1", False),
            ("< 1.2.3.post1", "1.2.3.post2", False),
        ):
            with self.subTest(range=text, version=version):
                self.assertIs(expected, advisories.covers(text, version))

    def test_everything_else_is_unreadable(self):
        for text in (
            "",
            None,
            "all versions",
            "< 2.0.0-rc.1",
            "2.15",
            "<= 1.2",
            "> 1",
            "1.0.0 and 1.1.0",
            "< 2.0.0, 1.0.0",
            "< 1.0.0 or",
            "--split-exp",
        ):
            with self.subTest(range=text):
                self.assertIsNone(advisories.covers(text, "1.0.0"))


if __name__ == "__main__":
    unittest.main()

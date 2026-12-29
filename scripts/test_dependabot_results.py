"""The result counter states what the hourly job merged from its log and GitHub.

Intent source: the Dependabot triage success plan's result counter. Count each
in-scope update once, read contents from merge base to head, and report a missing
record as missing. Log decisions, patches, commits and versions come from public
pull requests in github-community-projects.
"""

import base64
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import dependabot_results as results
from dependabot_api import AutomationError

CONTRIBUTORS = "github-community-projects/contributors"
CLEANOWNERS = "github-community-projects/cleanowners"
SCOPE = {
    "organizations": ["github-community-projects"],
    "repositories": [],
    "exclude_repositories": ["github-community-projects/.github"],
}
MERGE_BASE_571 = "04c2ba0108dc399a4a38aef9f259dab9810f8118"
HEAD_571 = "b6da4be34533a1a7bfcd867fd91d8ee9e3e237fe"
RELEASE = "44312020a067cc9b527e9e5911d299401fec5591"
HEAD_572 = "5b748a09b1bdddb0b49175ebe7134deb45f95a7d"
HARDEN = (
    "aebdcf6156ab6691adf63218240e476564a1ed4c",
    "a0aec960f8e7f7f2a0335a089fb53d28a4bedeab",
)
UV = (
    "1db35dd8eee11c5894872e0b383ae6c406cf738d",
    "36300bab3f61b84e19f32b6bd26b7897f3c7e951",
)
REUSABLE = (
    "ee8277bd76ef808b3a6e0bdd1f5a46a520a12c5d",
    "258c09cb8682238ff4a54424c24d4e8ef734ff8e",
)
TAGS = {
    "step-security/harden-runner": {"v2.23.0": HARDEN[0], "v2.24.0": HARDEN[1]},
    "astral-sh/setup-uv": {"v10.4.0": UV[0], "v10.4.2": UV[1]},
    "github-community-projects/ospo-reusable-workflows": {
        "v2.3.1": REUSABLE[0],
        "v2.4.0": REUSABLE[1],
    },
}


def pin(prefix, action, ref, version):
    return f"{prefix}        uses: {action}@{ref} # {version}"


PATCHES_572 = [
    {
        "filename": ".github/workflows/python-ci.yml",
        "patch": "\n".join(
            [
                "@@ -25,15 +25,15 @@ jobs:",
                pin("-", "step-security/harden-runner", HARDEN[0], "v2.23.0"),
                pin("+", "step-security/harden-runner", HARDEN[1], "v2.24.0"),
                pin("-", "astral-sh/setup-uv", UV[0], "v10.4.0"),
                pin("+", "astral-sh/setup-uv", UV[1], "v10.4.2"),
            ]
        ),
    },
    {
        "filename": ".github/workflows/release.yml",
        "patch": "\n".join(
            [
                "@@ -16,7 +16,7 @@ jobs:",
                (
                    "-    uses: github-community-projects/ospo-reusable-workflows/"
                    f".github/workflows/release.yaml@{REUSABLE[0]} # v2.3.1"
                ),
                (
                    "+    uses: github-community-projects/ospo-reusable-workflows/"
                    f".github/workflows/release.yaml@{REUSABLE[1]} # v2.4.0"
                ),
            ]
        ),
    },
]


def lock(pylint):
    return (
        '[[package]]\nname = "black"\nversion = "26.10.1"\n\n'
        f'[[package]]\nname = "pylint"\nversion = "{pylint}"\n'
    )


def decision(repo, number, action, reason, **extra):
    return {"repo": repo, "number": number, "action": action, "reason": reason, **extra}


def scan(started, *decisions, **extra):
    return {
        "started_at": started,
        "dry_run": False,
        "scope_confirmed": True,
        "scope": SCOPE,
        "decisions": list(decisions),
        "errors": [],
        "failed_prs": [],
        **extra,
    }


MERGED_571 = decision(
    CONTRIBUTORS,
    571,
    "merged",
    "stable upgrade with passing checks",
    security_review={
        "decision": "allow",
        "dependencies": [
            {"name": "pylint", "ecosystem": "pip", "new_version": "4.1.5"}
        ],
    },
)
CHECKS_572 = decision(CONTRIBUTORS, 572, "hold", "CI checks failing")
BLOCKED_572 = decision(
    CONTRIBUTORS,
    572,
    "hold",
    "security review unavailable: workflow contains edits outside Action pin/comment substitutions",
    reason_code="reference_unsupported",
)


class Stand:
    """Answer the reads the counter makes, and refuse every other one."""

    def __init__(
        self,
        pulls,
        files=(),
        searched=(),
        advisories=(),
        lock_base=MERGE_BASE_571,
        compared=(),
    ):
        self.compared = dict(compared)
        self.pulls = pulls
        self.files = dict(files)
        self.searched = list(searched)
        self.advisories = dict(advisories)
        self.locks = {lock_base: lock("4.1.4"), HEAD_571: lock("4.1.5")}
        self.merge_base = lock_base

    def request(self, method, path, expression="."):
        assert method == "GET"
        if path.startswith("/advisories?"):
            query = parse_qs(urlsplit(path).query)
            if query["type"] != ["reviewed"]:
                return []
            return self.advisories.get(query["affects"][0], [])
        if "/compare/" in path:
            head = path.rpartition("...")[2]
            return {"sha": self.merge_base, "files": self.compared.get(head, [])}
        if "/contents/uv.lock?ref=" in path:
            text = self.locks[path.rpartition("=")[2]]
            return {
                "encoding": "base64",
                "content": base64.b64encode(text.encode()).decode(),
            }
        repo, _, number = path.removeprefix("/repos/").partition("/pulls/")
        key = repo, int(number)
        if key not in self.pulls:
            raise AutomationError(f"GET {path}: HTTP 404")
        return self.pulls[key]

    def pages(self, path, expression="."):
        if path.startswith("/search/issues?"):
            return self.searched
        if path.endswith("/tags"):
            name = path.removeprefix("/repos/").removesuffix("/tags")
            return [{"name": tag, "sha": sha} for tag, sha in TAGS[name].items()]
        repo, _, number = (
            path.removeprefix("/repos/").removesuffix("/files").partition("/pulls/")
        )
        return self.files[repo, int(number)]


def pull(merged_at=None, head=HEAD_572, base=MERGE_BASE_571):
    return {
        "state": "closed" if merged_at else "open",
        "merged_at": merged_at,
        "closed_at": merged_at,
        "base": base,
        "head": head,
    }


class ResultTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.releases = self.folder / "installation-backups"
        backup = self.releases / "20261204T175110Z"
        backup.mkdir(parents=True)
        (backup / "validation.json").write_text(json.dumps({"source_commit": RELEASE}))
        self.route = self.folder / "triage-dependabot"
        self.route.symlink_to(self.folder / "releases" / RELEASE)

    def run_counter(self, runs, client=None, *options):
        log = self.folder / "triage-dependabot.log"
        log.write_text(
            "INFO scan\n" + "".join(json.dumps(run, indent=2) + "\n" for run in runs)
        )
        output = io.StringIO()
        arguments = ["--log", str(log), "--releases", str(self.releases), *options]
        arguments += ["--route", str(self.route)]
        if client is None:
            arguments.append("--offline")
        with contextlib.redirect_stdout(output):
            status = results.main(arguments, client)
        self.assertEqual(0, status)
        return output.getvalue()

    def test_each_update_counts_once_from_its_first_scan_to_the_last_scan(self):
        excluded = decision(
            "github-community-projects/.github", 1, "hold", "CI checks failing"
        )
        preview = scan("2026-12-20T00:00:00+00:00", CHECKS_572, dry_run=True)
        preview["decisions"] = [decision(CLEANOWNERS, 494, "merged", "preview")]
        output = self.run_counter(
            [
                scan(
                    "2026-11-02T21:00:00+00:00", decision(CLEANOWNERS, 1, "hold", "old")
                ),
                scan("2026-12-07T21:00:04+00:00", MERGED_571, excluded),
                scan("2026-12-14T21:00:06+00:00", CHECKS_572),
                preview,
                scan("2026-12-29T17:00:07+00:00", BLOCKED_572),
            ]
        )
        self.assertIn("results to the last scan, Dec 29", output)
        self.assertIn(
            "Window Dec 1 to Dec 29: job merged 1 of 2 updates judged", output
        )
        self.assertIn("Since release 4431202 was installed", output)

        # A failed switch leaves the earlier route in place.
        self.route.unlink()
        self.route.symlink_to(self.folder / "releases" / ("0" * 40))
        unconfirmed = self.run_counter([scan("2026-12-14T21:00:06+00:00", CHECKS_572)])
        self.assertIn(
            "Since the latest installation: missing, no confirmed", unconfirmed
        )
        self.assertIn("  not recorded: job merged 0 of 1", unconfirmed)
        self.assertIn("  Dec 14: job merged 0 of 1 updates judged", output)

    def test_missing_records_are_reported_as_missing_not_zero(self):
        runs = [scan("2026-12-07T21:00:04+00:00", MERGED_571, CHECKS_572)]
        offline = self.run_counter(runs)
        self.assertIn("  person merged: missing", offline)
        self.assertIn("a pin with no release tag): missing", offline)
        self.assertIn("a person had to approve in the window: missing", offline)

        self.releases = self.folder / "none"
        unread = self.run_counter(runs, Stand(pulls={}))
        self.assertIn("  state missing: 1", unread)
        self.assertIn("Since the latest installation: missing", unread)
        self.assertIn("not recorded: job merged 1 of 2", unread)
        self.assertIn(
            "a person had to approve in the window: missing "
            "(state for 1 updates missing)",
            unread,
        )

        merged = Stand(
            pulls={(CONTRIBUTORS, 572): pull("2026-12-07T20:00:00Z")},
            files={(CONTRIBUTORS, 572): []},
        )
        self.assertIn(
            "a person had to approve in the window: missing "
            "(contents for 1 updates missing)",
            self.run_counter(runs, merged),
        )

    def test_contents_are_read_from_merge_base_to_head_and_repeats_are_found(self):
        moved_base = "303e1167f613dd787bdec9a162e51ec384dc12d5"
        lock_file = [
            {"filename": "pyproject.toml", "patch": ""},
            {"filename": "uv.lock"},
        ]
        client = Stand(
            pulls={
                (CONTRIBUTORS, 572): pull("2026-12-18T21:42:52Z"),
                (CLEANOWNERS, 494): pull("2026-12-08T21:00:00Z"),
                # The base branch moved on after this update forked from it.
                (CONTRIBUTORS, 571): pull("2026-12-09T01:00:00Z", HEAD_571, moved_base),
            },
            files={
                (CONTRIBUTORS, 572): PATCHES_572,
                (CLEANOWNERS, 494): PATCHES_572,
                (CONTRIBUTORS, 571): lock_file,
            },
            searched=[{"repo": CLEANOWNERS, "number": 494}],
        )
        output = self.run_counter(
            [
                scan(
                    "2026-12-14T21:00:06+00:00",
                    CHECKS_572,
                    decision(
                        CONTRIBUTORS, 571, "hold", "security review: needs a person"
                    ),
                ),
                scan("2026-12-18T21:00:06+00:00", BLOCKED_572),
                scan("2026-12-29T17:00:07+00:00"),
            ],
            client,
        )
        # Three Action pins in 572 and pylint alone in 571: black is unchanged.
        self.assertIn("a person had to approve in the window: 4\n", output)
        self.assertIn(f"  {results.REPEAT}: 1", output)
        self.assertIn(f"    {CONTRIBUTORS}#572", output)
        self.assertIn("first hold: CI checks failing", output)
        self.assertIn("last hold: security review unavailable", output)
        self.assertIn("  person merged: 2", output)

    def test_named_exclusions_leave_only_the_second_rate(self):
        client = Stand(
            pulls={(CONTRIBUTORS, 572): pull(), (CONTRIBUTORS, 571): pull()},
            files={(CONTRIBUTORS, 572): PATCHES_572, (CONTRIBUTORS, 571): []},
        )
        output = self.run_counter(
            [scan("2026-12-14T21:00:06+00:00", MERGED_571, CHECKS_572)], client
        )
        self.assertIn(
            "Window Nov 16 to Dec 14: job merged 1 of 2 updates judged; "
            "rate without four named exclusions (prerelease image, failed checks, "
            "a person already acting, a pin with no release tag): 1 of 1",
            output,
        )
        self.assertIn(f"  {results.FAILED_CHECKS}: 1", output)
        self.assertNotIn("without correct holds", output)

    def test_contents_the_job_never_judged_are_missing(self):
        judged = decision(
            CONTRIBUTORS, 572, "hold", "CI checks failing", sha=MERGE_BASE_571
        )
        runs = [
            scan("2026-12-14T21:00:06+00:00", judged),
            scan("2026-12-29T17:00:07+00:00"),
        ]
        merged = {(CONTRIBUTORS, 572): pull("2026-12-18T21:42:52Z")}
        files = {(CONTRIBUTORS, 572): PATCHES_572}

        rebased = Stand(merged, files, compared={MERGE_BASE_571: PATCHES_572})
        self.assertIn(
            "a person had to approve in the window: 3\n",
            self.run_counter(runs, rebased),
        )
        changed = Stand(merged, files, compared={MERGE_BASE_571: PATCHES_572[:1]})
        self.assertIn(
            "a person had to approve in the window: missing "
            "(contents for 1 updates missing)",
            self.run_counter(runs, changed),
        )

    def test_extras_pins_and_worker_prerelease_tags_are_counted(self):
        patches = [
            {
                "filename": "requirements.txt",
                "patch": "-requests[socks]==2.31.0\n+requests[socks]==2.32.0\n"
                "-idna==3.6\n+idna==3.7",
            },
        ]
        image = [
            {
                "filename": "Dockerfile",
                "patch": "-FROM python:3.14.0-slim\n+FROM python:3.15.0-beta.2-slim",
            }
        ]
        client = Stand(
            pulls={
                (CONTRIBUTORS, 572): pull("2026-12-14T22:00:00Z"),
                (CONTRIBUTORS, 571): pull(),
            },
            files={(CONTRIBUTORS, 572): patches, (CONTRIBUTORS, 571): image},
        )
        output = self.run_counter(
            [
                scan(
                    "2026-12-14T21:00:06+00:00",
                    CHECKS_572,
                    decision(CONTRIBUTORS, 571, "hold", "needs a person"),
                ),
                scan("2026-12-29T17:00:07+00:00"),
            ],
            client,
        )
        self.assertIn("a person had to approve in the window: 2\n", output)
        self.assertIn(f"  {results.PRERELEASE}: 1", output)

    def test_job_merges_with_a_public_advisory_or_weak_records_are_named(self):
        outside = decision(
            "example-org/elsewhere", 1, "merged", "stable upgrade with passing checks"
        )
        advisory = {
            "ghsa_id": "GHSA-cg8m-r9f2-5wm2",
            "published_at": "2026-10-22T16:18:57Z",
            "withdrawn_at": None,
        }
        digest_only = decision(
            CONTRIBUTORS,
            573,
            "merged",
            "digest rule with passing checks",
            security_review={"decision": "allow", "dependencies": []},
        )
        sub_action = decision(
            CONTRIBUTORS,
            574,
            "merged",
            "stable upgrade with passing checks",
            security_review={
                "decision": "allow",
                "dependencies": [
                    {
                        "name": "github/codeql-action",
                        "ecosystem": "actions",
                        "new_version": "v4.32.0",
                        "advisory_names": [
                            "github/codeql-action",
                            "github/codeql-action/init",
                        ],
                    }
                ],
            },
        )
        narrow = {**SCOPE, "repositories": ["example-org/elsewhere"]}
        output = self.run_counter(
            [
                scan("2026-12-07T21:00:04+00:00", MERGED_571, digest_only, sub_action),
                scan("2026-12-08T21:00:04+00:00", outside),
                scan("2026-12-29T17:00:07+00:00", scope=narrow),
            ],
            Stand(
                pulls={},
                advisories={
                    "pylint@4.1.5": [advisory],
                    "github/codeql-action/init@4.32.0": [advisory],
                },
            ),
        )
        self.assertIn(
            f"public advisory before the merge: 2 found: {CONTRIBUTORS}#571 "
            f"(GHSA-cg8m-r9f2-5wm2), {CONTRIBUTORS}#574 (GHSA-cg8m-r9f2-5wm2); "
            f"record missing for 2: {CONTRIBUTORS}#573, example-org/elsewhere#1",
            output,
        )
        self.assertIn(
            "repository outside the list: 1 found: example-org/elsewhere#1", output
        )
        self.assertIn(
            "no recorded review evidence: 1 found: example-org/elsewhere#1", output
        )


if __name__ == "__main__":
    unittest.main()

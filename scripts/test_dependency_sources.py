"""Source recovery accepts only complete, verified immutable Git evidence."""

import base64
import json
import os
import re
import subprocess
import tempfile
import unittest
from unittest import mock

import dependency_review
import dependency_sources as sources
from dependabot_api import MAX_GET_OUTPUT_BYTES, AutomationError
from dependency_failures import ReviewBlocked

REPO = "owner/repo"
ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}
OBJECT = re.compile(r"/repos/owner/repo/git/(commits|trees|blobs)/([0-9a-f]{40})")


class GitAPI:
    """Serve GitHub's Git database response shapes from a real local repository."""

    def __init__(self, directory):
        self.directory = directory
        self.calls = []
        self.failures = set()
        self.edits = {}

    def git(self, *args, data=None, env=None):
        return subprocess.run(
            ["git", "-C", self.directory, *args],
            input=data,
            capture_output=True,
            check=True,
            env=env or ENV,
        ).stdout

    def commit(self, files, parent=None):
        """Write files as {path: bytes | (mode, bytes | submodule sha)}."""
        env = {**ENV, "GIT_INDEX_FILE": os.path.join(self.directory, "scratch-index")}
        self.git("read-tree", "--empty", env=env)
        for path, value in files.items():
            mode, content = value if isinstance(value, tuple) else ("100644", value)
            sha = (
                content
                if mode == "160000"
                else self.git("hash-object", "-w", "--stdin", data=content)
                .decode()
                .strip()
            )
            self.git(
                "update-index", "--add", "--cacheinfo", f"{mode},{sha},{path}", env=env
            )
        tree = self.git("write-tree", env=env).decode().strip()
        parents = ["-p", parent] if parent else []
        return self.git("commit-tree", tree, *parents, "-m", "state").decode().strip()

    def diff(self, before, after, path):
        """Return GitHub's compare patch form: git diff hunks without file headers."""
        output = self.git("diff", "--no-renames", before, after, "--", path).decode()
        return output[output.index("@@") :].removesuffix("\n")

    def request(self, method, path, payload=None, expression="."):
        if method != "GET" or payload is not None or expression != ".":
            raise AssertionError((method, path, expression))
        self.calls.append(path)
        kind, sha = OBJECT.fullmatch(path).groups()
        if sha in self.failures:
            raise AutomationError(f"GET {path}: exit status 1\nstderr: HTTP 404")
        if kind == "commits":
            body = self.git("cat-file", "commit", sha).decode()
            tree = re.search(r"^tree ([0-9a-f]{40})$", body, re.MULTILINE).group(1)
            parents = [
                {"sha": item}
                for item in re.findall(r"^parent ([0-9a-f]{40})$", body, re.MULTILINE)
            ]
            value = {"sha": sha, "tree": {"sha": tree, "url": "u"}, "parents": parents}
        elif kind == "trees":
            entries = []
            for record in self.git("ls-tree", "-z", "-l", sha).split(b"\0")[:-1]:
                meta, name = record.decode().split("\t", 1)
                mode, kind_name, object_sha, size = meta.split()
                entry = {
                    "path": name,
                    "mode": mode,
                    "type": kind_name,
                    "sha": object_sha,
                    "url": "u",
                }
                if kind_name == "blob":
                    entry["size"] = int(size)
                entries.append(entry)
            value = {"sha": sha, "url": "u", "tree": entries, "truncated": False}
        else:
            data = self.git("cat-file", "blob", sha)
            encoded = base64.b64encode(data).decode()
            wrapped = "".join(
                encoded[index : index + 60] + "\n"
                for index in range(0, len(encoded), 60)
            )
            value = {
                "sha": sha,
                "node_id": "n",
                "size": len(data),
                "url": "u",
                "content": wrapped,
                "encoding": "base64",
            }
        edit = self.edits.get(sha)
        return edit(value) if edit else value

    def blob_sha(self, commit, path):
        return self.git("rev-parse", f"{commit}:{path}").decode().strip()

    def tree_sha(self, commit, path=""):
        return (
            self.git(
                "rev-parse", f"{commit}^{{tree}}" if not path else f"{commit}:{path}"
            )
            .decode()
            .strip()
        )


def git_apply(old, patch, path="f"):
    """Independent oracle: apply trusted test patches with Git itself."""
    with tempfile.TemporaryDirectory() as directory:
        target = os.path.join(directory, path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(old)
        subprocess.run(
            ["git", "apply", "-"],
            cwd=directory,
            input=f"--- a/{path}\n+++ b/{path}\n{patch}\n".encode(),
            capture_output=True,
            check=True,
        )
        with open(target, "rb") as handle:
            return handle.read()


def row(path, status="modified", patch=None, previous=None):
    item = {"filename": path, "status": status, "additions": 0, "deletions": 0}
    if patch is not None:
        item["patch"] = patch
    if previous:
        item["previous_filename"] = previous
    return item


class SourceTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        subprocess.run(["git", "init", "-q", self.temp.name], check=True, env=ENV)
        self.api = GitAPI(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def assertBlocked(self, code, call, *args):
        with self.assertRaises(ReviewBlocked) as raised:
            call(*args)
        self.assertEqual(raised.exception.code, code, str(raised.exception))
        return raised.exception


class ReadTextTests(SourceTestCase):
    def test_returns_exact_text_preserving_line_endings_and_separators(self):
        text = b"name: x\r\nruns: \xe2\x80\xa8node\x0c\nlast"
        commit = self.api.commit({"actions/init/action.yml": ("100755", text)})

        self.assertEqual(
            sources.read_text(self.api, REPO, commit, "actions/init/action.yml"),
            text.decode(),
        )

    def test_none_only_for_proven_absence_so_callers_can_try_action_yaml(self):
        commit = self.api.commit({"init/action.yaml": b"a: 1\n", "file": b"x"})

        self.assertIsNone(sources.read_text(self.api, REPO, commit, "init/action.yml"))
        self.assertEqual(
            sources.read_text(self.api, REPO, commit, "init/action.yaml"), "a: 1\n"
        )
        self.assertIsNone(sources.read_text(self.api, REPO, commit, "Init/action.yaml"))
        self.assertIsNone(sources.read_text(self.api, REPO, commit, "file/action.yml"))
        self.assertIsNone(
            sources.read_text(self.api, REPO, commit, "missing/action.yml")
        )

    def test_api_failures_and_missing_objects_hold_instead_of_returning_absent(self):
        commit = self.api.commit({"init/action.yml": b"a: 1\n"})
        self.api.failures.add(self.api.tree_sha(commit, "init"))
        self.assertBlocked(
            "source_unavailable",
            sources.read_text,
            self.api,
            REPO,
            commit,
            "init/action.yml",
        )
        self.api.failures = {self.api.blob_sha(commit, "init/action.yml")}
        self.assertBlocked(
            "source_unavailable",
            sources.read_text,
            self.api,
            REPO,
            commit,
            "init/action.yml",
        )
        self.api.failures = {commit}
        self.assertBlocked(
            "source_unavailable",
            sources.read_text,
            self.api,
            REPO,
            commit,
            "init/action.yml",
        )

    def test_non_regular_paths_and_unreviewable_content_hold(self):
        target = self.api.commit({"x": b"y"})
        commit = self.api.commit(
            {
                "link": ("120000", b"real"),
                "linkdir/action.yml": b"a",
                "sub": ("160000", target),
                "dir/file": b"x",
                "binary": b"a\0b",
                "latin": b"caf\xe9",
            }
        )
        for path in ("link", "sub", "sub/action.yml", "dir", "binary", "latin"):
            with self.subTest(path=path):
                self.assertBlocked(
                    "source_incomplete", sources.read_text, self.api, REPO, commit, path
                )

    def test_invalid_paths_are_rejected_before_any_request(self):
        for path in ("", "/a", "a//b", "./a", "a/../b", "a\0b", "/".join("a" * 33)):
            with self.subTest(path=path):
                self.assertBlocked(
                    "reference_unsupported",
                    sources.read_text,
                    self.api,
                    REPO,
                    "a" * 40,
                    path,
                )
        self.assertEqual(self.api.calls, [])

    def test_oversized_blob_holds_from_tree_metadata_without_fetching_it(self):
        commit = self.api.commit({"big": b"x" * (sources.MAX_BLOB_BYTES + 1)})

        self.assertBlocked(
            "large_review_required", sources.read_text, self.api, REPO, commit, "big"
        )
        self.assertFalse(any("/git/blobs/" in call for call in self.api.calls))

    def test_tampered_commit_tree_and_blob_responses_hold(self):
        commit = self.api.commit({"a.yml": b"value: 1\n", "b.yml": b"other\n"})
        root = self.api.tree_sha(commit)
        blob = self.api.blob_sha(commit, "a.yml")

        def tree_edit(change):
            def edit(value):
                change(value)
                return value

            return {root: edit}

        def blob_edit(change):
            def edit(value):
                change(value)
                return value

            return {blob: edit}

        cases = {
            "commit id": {commit: lambda value: {**value, "sha": "e" * 40}},
            "commit tree": {commit: lambda value: {**value, "tree": {}}},
            "non-object": {commit: lambda value: []},
            "truncated tree": tree_edit(lambda value: value.update(truncated=True)),
            "missing truncated flag": tree_edit(lambda value: value.pop("truncated")),
            "tree id": tree_edit(lambda value: value.update(sha="e" * 40)),
            "omitted entry": tree_edit(lambda value: value["tree"].pop()),
            "duplicate entry": tree_edit(
                lambda value: value["tree"].append(dict(value["tree"][0]))
            ),
            "renamed entry": tree_edit(
                lambda value: value["tree"][0].update(path="A.yml")
            ),
            "missing size": tree_edit(lambda value: value["tree"][0].pop("size")),
            "boolean size": tree_edit(lambda value: value["tree"][0].update(size=True)),
            "wrong type": tree_edit(lambda value: value["tree"][0].update(type="tree")),
            "unknown mode": tree_edit(
                lambda value: value["tree"][0].update(mode="100664")
            ),
            "traversal name": tree_edit(
                lambda value: value["tree"][0].update(path="..")
            ),
            "blob id": blob_edit(lambda value: value.update(sha="e" * 40)),
            "blob size": blob_edit(lambda value: value.update(size=value["size"] + 1)),
            "blob encoding": blob_edit(lambda value: value.update(encoding="utf-8")),
            "non-base64": blob_edit(lambda value: value.update(content="dmFs*dWU=")),
            "non-canonical base64": blob_edit(
                lambda value: value.update(
                    content=base64.b64encode(b"value: 1\n").decode()[:-1] + "B"
                )
            ),
            "altered bytes": blob_edit(
                lambda value: value.update(
                    content=base64.b64encode(b"value: 2\n").decode()
                )
            ),
            "oversized encoding": blob_edit(
                lambda value: value.update(content=value["content"] + "\n" * 64)
            ),
        }
        for name, edits in cases.items():
            with self.subTest(name):
                self.api.edits = edits
                self.assertBlocked(
                    "source_unavailable",
                    sources.read_text,
                    self.api,
                    REPO,
                    commit,
                    "a.yml",
                )


class CollectPatchesTests(SourceTestCase):
    def states(self, old, new):
        return self.api.commit(old), self.api.commit(new)

    def test_recovers_omitted_patch_with_exact_bytes_and_identity(self):
        old = b"keep\r\nsep \xe2\x80\xa8 here\nchange me\x0c\nno newline"
        new = b"keep\r\nsep \xe2\x80\xa8 here\nchanged\r\nno newline\n"
        before, after = self.states({"dist/index.mjs": old}, {"dist/index.mjs": new})

        [patch] = sources.collect_patches(
            self.api, REPO, before, after, [row("dist/index.mjs")], expected=1
        )

        self.assertEqual(patch["patch_source"], "recovered")
        self.assertIn(sources.NO_NEWLINE, patch["patch"])
        self.assertEqual(sources.apply_patch(old, patch["patch"]), new)
        self.assertEqual(git_apply(old, patch["patch"]), new)
        dependency_review.validate_hunks(patch["patch"])
        self.assertEqual(
            {
                key: patch[key]
                for key in ("old_blob", "new_blob", "old_size", "new_size")
            },
            {
                "old_blob": self.api.blob_sha(before, "dist/index.mjs"),
                "new_blob": self.api.blob_sha(after, "dist/index.mjs"),
                "old_size": len(old),
                "new_size": len(new),
            },
        )
        self.assertEqual((patch["old_mode"], patch["new_mode"]), ("100644", "100644"))

    def test_keeps_verified_supplied_patch_and_replaces_untrustworthy_ones(self):
        old = b"".join(f"line {n}\n".encode() for n in range(20))
        new = old.replace(b"line 4\n", b"line four\n").replace(b"line 15\n", b"")
        before, after = self.states({"m.py": old}, {"m.py": new})
        real = self.api.diff(before, after, "m.py")

        [kept] = sources.collect_patches(
            self.api, REPO, before, after, [row("m.py", patch=real)]
        )
        self.assertEqual((kept["patch"], kept["patch_source"]), (real, "compare"))

        first_hunk = real[: real.index("\n@@", 1)]
        for name, supplied in {
            "truncated": first_hunk,
            "altered": real.replace("+line four", "+line 4!"),
            "wrong context": real.replace(" line 2", " line X"),
            "summary only": "@@ -1 +1 @@\n-sha256:abc\n+sha256:def",
        }.items():
            with self.subTest(name):
                [patch] = sources.collect_patches(
                    self.api, REPO, before, after, [row("m.py", patch=supplied)]
                )
                self.assertEqual(patch["patch_source"], "recovered")
                self.assertEqual(sources.apply_patch(old, patch["patch"]), new)

    def test_additions_deletions_and_renames_cover_both_paths(self):
        before, after = self.states(
            {"gone.js": b"bye\n", "old/name.js": b"a\nb\n", "same/name.js": b"s\n"},
            {"new.js": b"hi", "renamed/name.js": b"a\nB\n", "moved.js": b"s\n"},
        )
        files = [
            row("gone.js", "removed"),
            row("new.js", "added"),
            row("renamed/name.js", "renamed", previous="old/name.js"),
            row("moved.js", "renamed", previous="same/name.js"),
        ]

        patches = {
            p["path"]: p
            for p in sources.collect_patches(self.api, REPO, before, after, files)
        }

        self.assertEqual(patches["gone.js"]["patch"], "@@ -1,1 +0,0 @@\n-bye")
        self.assertIsNone(patches["gone.js"]["new_blob"])
        self.assertEqual(
            patches["new.js"]["patch"], f"@@ -0,0 +1,1 @@\n+hi\n{sources.NO_NEWLINE}"
        )
        self.assertIsNone(patches["new.js"]["old_mode"])
        self.assertEqual(patches["renamed/name.js"]["previous_path"], "old/name.js")
        self.assertEqual(
            sources.apply_patch(b"a\nb\n", patches["renamed/name.js"]["patch"]),
            b"a\nB\n",
        )
        self.assertEqual(patches["moved.js"]["patch"], "")
        self.assertEqual(
            patches["moved.js"]["old_blob"], patches["moved.js"]["new_blob"]
        )

    def test_compare_inventory_must_match_immutable_changed_paths(self):
        before, after = self.states(
            {"a.py": b"1\n", "b.py": b"1\n", "c.py": b"1\n"},
            {"a.py": b"2\n", "b.py": b"2\n", "c.py": b"1\n", "d.py": b"new\n"},
        )
        complete = [row("a.py"), row("b.py"), row("d.py", "added")]
        self.assertEqual(
            len(sources.collect_patches(self.api, REPO, before, after, complete)), 3
        )
        cases = {
            "omitted row": complete[:2],
            "unchanged path": complete + [row("c.py")],
            "wrong case": [row("A.py"), row("b.py"), row("d.py", "added")],
            "status contradiction": [row("a.py"), row("b.py"), row("d.py")],
            "rename of a kept file": [
                row("a.py"),
                row("b.py"),
                row("d.py", "renamed", previous="c.py"),
            ],
            "duplicate row": complete + [row("a.py")],
            "unsupported status": [row("a.py", "copied")] + complete[1:],
            "previous on non-rename": [row("a.py", previous="c.py")] + complete[1:],
            "empty": [],
        }
        for name, files in cases.items():
            with self.subTest(name):
                self.assertBlocked(
                    "source_incomplete",
                    sources.collect_patches,
                    self.api,
                    REPO,
                    before,
                    after,
                    files,
                )
        self.assertBlocked(
            "source_incomplete",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            complete,
            4,
        )
        self.assertBlocked(
            "source_incomplete",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            [row(f"f{n}") for n in range(sources.MAX_COMPARE_FILES)],
        )

    def test_unchanged_subtrees_are_pruned(self):
        vendor = {f"vendor/{n}/x.js": b"v\n" for n in range(5)}
        before, after = self.states(
            {**vendor, "src/a.js": b"1\n"}, {**vendor, "src/a.js": b"2\n"}
        )

        sources.collect_patches(self.api, REPO, before, after, [row("src/a.js")])

        fetched = {
            call.rsplit("/", 1)[1] for call in self.api.calls if "/git/trees/" in call
        }
        self.assertNotIn(self.api.tree_sha(before, "vendor"), fetched)
        self.assertIn(self.api.tree_sha(after, "src"), fetched)

    def test_modes_symlinks_submodules_and_binary_files_hold(self):
        target = self.api.commit({"x": b"y"})
        cases = {
            "mode change": ({"run": b"x\n"}, {"run": ("100755", b"x\n")}, [row("run")]),
            "symlink": (
                {"a": b"x"},
                {"a": b"x", "l": ("120000", b"a")},
                [row("l", "added")],
            ),
            "submodule": (
                {"a": b"x"},
                {"a": b"x", "s": ("160000", target)},
                [row("s", "added")],
            ),
            "file to symlink": ({"l": b"a"}, {"l": ("120000", b"a")}, [row("l")]),
            "binary": ({"b": b"a\0"}, {"b": b"b\0"}, [row("b")]),
            "invalid utf-8": ({"t": b"ok\n"}, {"t": b"\xff\n"}, [row("t")]),
        }
        for name, (old, new, files) in cases.items():
            with self.subTest(name):
                before, after = self.states(old, new)
                self.assertBlocked(
                    "source_incomplete",
                    sources.collect_patches,
                    self.api,
                    REPO,
                    before,
                    after,
                    files,
                )

    def test_missing_objects_are_never_treated_as_additions_or_deletions(self):
        before, after = self.states({"a.py": b"1\n"}, {"a.py": b"2\n"})
        self.api.failures.add(self.api.blob_sha(before, "a.py"))

        self.assertBlocked(
            "source_unavailable",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            [row("a.py")],
        )

    def test_size_and_count_budgets_hold_before_fetching_blobs(self):
        big = b"x\n" * (sources.MAX_BLOB_BYTES // 2 + 1)
        before, after = self.states({"big.js": b"x\n"}, {"big.js": big})
        self.assertBlocked(
            "large_review_required",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            [row("big.js")],
        )
        self.assertFalse(any("/git/blobs/" in call for call in self.api.calls))

        before, after = self.states(
            {"a": b"1\n", "b": b"1\n"}, {"a": b"2\n", "b": b"2\n"}
        )
        for limit, value in (("MAX_BLOBS", 3), ("MAX_FETCH_BYTES", 7)):
            with self.subTest(limit), mock.patch.object(sources, limit, value):
                self.api.calls.clear()
                self.assertBlocked(
                    "large_review_required",
                    sources.collect_patches,
                    self.api,
                    REPO,
                    before,
                    after,
                    [row("a"), row("b")],
                )
                self.assertFalse(any("/git/blobs/" in call for call in self.api.calls))
        with mock.patch.object(sources, "MAX_TREES", 1):
            self.assertBlocked(
                "large_review_required",
                sources.collect_patches,
                self.api,
                REPO,
                before,
                after,
                [row("a"), row("b")],
            )

    @staticmethod
    def bundle(size, tail):
        """Build minified-bundle-like text of about `size` bytes ending in `tail`."""
        line = "module.exports[{0}]=function(){{return {0}*{0};}};\n"
        text = "".join(line.format(index) for index in range(size // 50))
        return (text[: size - len(tail)].ljust(size - len(tail), "/") + tail).encode()

    def test_large_bundle_with_a_small_change_is_collected(self):
        # setup-ruby ships a 3.3 MB dist/index.js whose
        # complete change is a few lines.
        old, new = self.bundle(3_300_000, "v1\n"), self.bundle(3_300_000, "v2\n")
        before, after = self.states({"dist/index.js": old}, {"dist/index.js": new})

        [patch] = sources.collect_patches(
            self.api, REPO, before, after, [row("dist/index.js")], expected=1
        )

        self.assertEqual(sources.apply_patch(old, patch["patch"]), new)
        self.assertLess(len(patch["patch"]), 1000)

    def test_scattered_edits_in_a_large_bundle_hold_once_the_patch_is_large(self):
        # Edits spread through the file defeat the prefix/suffix trim, so the
        # diff search runs. Both limits bind near 250 single-line edits: the
        # 100 KB complete-patch cap, and about 188,000 of the 200,000 diff
        # steps. Either way the file is held, never partly reviewed.
        lines = self.bundle(3_300_000, "end\n").decode().splitlines(keepends=True)

        def edited(count):
            changed = list(lines)
            for index in range(count):
                changed[(index * len(lines)) // count + 1] = f"changed {index}\n"
            return "".join(changed).encode()

        before = self.api.commit({"dist/index.js": "".join(lines).encode()})
        small = self.api.commit({"dist/index.js": edited(50)})
        large = self.api.commit({"dist/index.js": edited(400)})

        [patch] = sources.collect_patches(
            self.api, REPO, before, small, [row("dist/index.js")], expected=1
        )
        self.assertEqual("recovered", patch["patch_source"])
        self.assertLess(len(patch["patch"]), sources.MAX_PATCH_BYTES)
        error = self.assertBlocked(
            "large_review_required",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            large,
            [row("dist/index.js")],
        )
        self.assertIn("complete patch exceeds", str(error))

    def test_read_text_shares_the_four_megabyte_cap(self):
        # Action metadata and workflow files reach review through read_text,
        # which applies the same per-file limit as patch collection.
        size = 4_000_000
        self.assertEqual(size, sources.MAX_BLOB_BYTES)
        commit = self.api.commit(
            {"fits/action.yml": b"#" * size, "over/action.yml": b"#" * (size + 1)}
        )

        text = sources.read_text(self.api, REPO, commit, "fits/action.yml")
        self.assertEqual(size, len(text))
        self.assertBlocked(
            "large_review_required",
            sources.read_text,
            self.api,
            REPO,
            commit,
            "over/action.yml",
        )

    def test_blob_cap_is_inclusive_at_four_megabytes(self):
        size = 4_000_000
        self.assertEqual(size, sources.MAX_BLOB_BYTES)
        old, new = self.bundle(size, "v1\n"), self.bundle(size, "v2\n")
        before, after = self.states({"a.js": old}, {"a.js": new})
        [patch] = sources.collect_patches(
            self.api, REPO, before, after, [row("a.js")], expected=1
        )
        self.assertEqual(sources.apply_patch(old, patch["patch"]), new)

        self.api.calls.clear()
        before, after = self.states(
            {"a.js": old}, {"a.js": self.bundle(size + 1, "v2\n")}
        )
        self.assertBlocked(
            "large_review_required",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            [row("a.js")],
        )
        self.assertFalse(any("/git/blobs/" in call for call in self.api.calls))

    def test_codeql_sized_bundle_and_oversized_pairs_hold_without_fetching(self):
        # codeql-action's lib/entry-points.js is 7.5 MB; three 3 MB pairs
        # fit the per-file cap but together (18 MB) exceed the 16 MB fetch budget.
        cases = {
            "7.5 MB file": (
                {"lib/entry-points.js": self.bundle(7_500_000, "v1\n")},
                {"lib/entry-points.js": self.bundle(7_500_000, "v2\n")},
                [row("lib/entry-points.js")],
            ),
            "pairs over 16 MB": (
                {f"{n}.js": self.bundle(3_000_000, "v1\n") for n in "abc"},
                {f"{n}.js": self.bundle(3_000_000, "v2\n") for n in "abc"},
                [row(f"{n}.js") for n in "abc"],
            ),
        }
        for name, (old, new, files) in cases.items():
            with self.subTest(name):
                self.api.calls.clear()
                before, after = self.states(old, new)
                self.assertBlocked(
                    "large_review_required",
                    sources.collect_patches,
                    self.api,
                    REPO,
                    before,
                    after,
                    files,
                )
                self.assertFalse(any("/git/blobs/" in call for call in self.api.calls))

    def test_largest_allowed_blob_fits_the_transport_output_cap(self):
        # The transport base64-encodes the JSON body, whose content is already base64.
        commit = self.api.commit({"big": self.bundle(sources.MAX_BLOB_BYTES, "x\n")})
        value = self.api.request(
            "GET", f"/repos/owner/repo/git/blobs/{self.api.blob_sha(commit, 'big')}"
        )

        wire = len(base64.b64encode(json.dumps(value).encode()))

        self.assertLess(wire, MAX_GET_OUTPUT_BYTES)

    def test_complete_patch_above_inline_limit_requires_large_review(self):
        line = b"y" * 999 + b"\n"
        before, after = self.states({"a.js": b""}, {"a.js": line * 101})

        self.assertBlocked(
            "large_review_required",
            sources.collect_patches,
            self.api,
            REPO,
            before,
            after,
            [row("a.js")],
        )

    def test_tree_patches_derive_every_change_from_immutable_trees(self):
        before, after = self.states(
            {"src/app.py": b"old()\n", "gone.py": b"x\n", "same.py": b"s\n"},
            {"src/app.py": b"new()\n", "tests/test_new.py": b"t\n", "same.py": b"s\n"},
        )

        patches = {
            p["path"]: p for p in sources.tree_patches(self.api, REPO, before, after)
        }

        self.assertEqual(
            {
                "src/app.py": "modified",
                "tests/test_new.py": "added",
                "gone.py": "removed",
            },
            {path: p["status"] for path, p in patches.items()},
        )
        self.assertEqual(
            self.api.blob_sha(after, "src/app.py"), patches["src/app.py"]["new_blob"]
        )
        self.assertEqual(
            "@@ -1,1 +1,1 @@\n-old()\n+new()", patches["src/app.py"]["patch"]
        )
        self.api.edits[self.api.blob_sha(after, "src/app.py")] = lambda value: {
            **value,
            "content": base64.b64encode(b"tampered()\n").decode(),
        }
        self.assertBlocked(
            "source_unavailable", sources.tree_patches, self.api, REPO, before, after
        )


class PackagePatchesTests(SourceTestCase):
    """A typeshed stub package is exactly its own folder."""

    META = b'version = "1.0.*"\n'

    def stubs(self, files, **extra):
        return {
            "stubs/pytz/METADATA.toml": self.META,
            **{f"stubs/pytz/{name}": data for name, data in files.items()},
            **extra,
        }

    def states(self, old, new):
        return self.api.commit(old), self.api.commit(new)

    def collect(self, before, after, name="types-pytz", folder="pytz", files=None):
        # By default the list shows every changed file in the folder, as GitHub's does.
        if files is None:
            names = self.api.git(
                "diff", "--no-renames", "--name-status", before, after,
                "--", f"stubs/{folder}/",
            ).decode().split("\n")
            kinds = {"A": "added", "D": "removed", "M": "modified"}
            files = [
                {"filename": path, "status": kinds[code], "patch": "@@"}
                for code, path in (line.split("\t") for line in names if line)
            ]
        return sources.package_patches(
            self.api, REPO, before, after, name, folder, files
        )

    def test_reviews_every_file_in_the_folder_and_ignores_everything_else(self):
        outside = {f"stdlib/m{n}.pyi": b"a\n" for n in range(20)}
        before, after = self.states(
            self.stubs({"a.pyi": b"x\n", "sub/b.pyi": b"y\n"}, **outside),
            self.stubs(
                {"a.pyi": b"x2\n", "sub/b.pyi": b"y2\n", "c.pyi": b"z\n"},
                **{k: b"changed\n" for k in outside},
                **{"stubs/other/METADATA.toml": b"v\n"},
            ),
        )

        scope, patches = self.collect(before, after)

        self.assertEqual("stubs/pytz/", scope)
        self.assertEqual(
            ["stubs/pytz/a.pyi", "stubs/pytz/c.pyi", "stubs/pytz/sub/b.pyi"],
            [item["path"] for item in patches],
        )
        self.assertEqual(
            ["+x2", "+z", "+y2"],
            [line for item in patches for line in item["patch"].split("\n") if line.startswith("+")],
        )
        fetched = {
            call.rsplit("/", 1)[1] for call in self.api.calls if "/git/blobs/" in call
        }
        self.assertNotIn(self.api.blob_sha(after, "stdlib/m0.pyi"), fetched)

    def test_folder_name_keeps_published_case(self):
        files = {"stubs/PyYAML/METADATA.toml": self.META, "stubs/PyYAML/a.pyi": b"1\n"}
        before = self.api.commit(files)
        after = self.api.commit({**files, "stubs/PyYAML/a.pyi": b"2\n"})

        scope, _ = self.collect(before, after, "types-PyYAML", "PyYAML")

        self.assertEqual("stubs/PyYAML/", scope)

    def test_renamed_distribution_is_followed_only_through_the_declared_folder(self):
        meta = b'version = "1"\nstub-distribution = "types-renamed"\n'
        base = {"stubs/pytz/METADATA.toml": meta}
        before = self.api.commit({**base, "stubs/pytz/a.pyi": b"1\n"})
        after = self.api.commit({**base, "stubs/pytz/a.pyi": b"2\n"})

        scope, _ = self.collect(before, after, "types-renamed")
        self.assertEqual("stubs/pytz/", scope)
        # The default name no longer matches what the folder says it publishes.
        self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_uncertain_package_scope_holds(self):
        good = self.stubs({"a.pyi": b"1\n"})
        changed = self.stubs({"a.pyi": b"2\n"})
        cases = {
            "folder missing": (good, {"stubs/other/METADATA.toml": b"v\n"}),
            "no stubs directory": (good, {"README": b"r\n"}),
            "metadata missing": (good, {"stubs/pytz/a.pyi": b"2\n"}),
            "metadata malformed": (
                good,
                {"stubs/pytz/METADATA.toml": b"= nope", "stubs/pytz/a.pyi": b"2\n"},
            ),
            "metadata without a version": (
                good,
                {"stubs/pytz/METADATA.toml": b"", "stubs/pytz/a.pyi": b"2\n"},
            ),
            "new package": ({"README": b"r\n"}, changed),
            "no change inside": (good, {**good, "stdlib/x.pyi": b"1\n"}),
            "folder is a symlink": (
                good,
                {"stubs/pytz": ("120000", b"elsewhere")},
            ),
            "symlink inside": (good, {**changed, "stubs/pytz/l": ("120000", b"a.pyi")}),
            "binary inside": (good, {**good, "stubs/pytz/b.bin": b"\0"}),
        }
        for name, (old, new) in cases.items():
            with self.subTest(name):
                before, after = self.states(old, new)
                with self.assertRaises(ReviewBlocked):
                    self.collect(before, after)

    def test_an_unchanged_symlink_or_submodule_anywhere_in_the_folder_holds(self):
        # The link is equal at both commits, so only a walk of the whole folder
        # sees it; one regular file changes, as in a normal release.
        target = "a" * 40
        cases = {
            "symlink at the top": {"shared.pyi": ("120000", b"../shared/x.pyi")},
            "symlink in a subfolder": {"sub/deep/l.pyi": ("120000", b"../../a.pyi")},
            "submodule": {"vendor": ("160000", target)},
        }
        for name, extra in cases.items():
            with self.subTest(name):
                before = self.api.commit(self.stubs({"a.pyi": b"1\n", **extra}))
                after = self.api.commit(self.stubs({"a.pyi": b"2\n", **extra}))

                self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_an_unchanged_symlinked_metadata_file_holds(self):
        # TOML-valid link bytes, unchanged at both commits, and a changed stub.
        # The folder link walk would also hold this later, so the message
        # shows the metadata check refused it first.
        link = {"stubs/pytz/METADATA.toml": ("120000", self.META)}
        before = self.api.commit({**link, "stubs/pytz/a.pyi": b"1\n"})
        after = self.api.commit({**link, "stubs/pytz/a.pyi": b"2\n"})

        blocked = self.assertBlocked("source_incomplete", self.collect, before, after)
        self.assertIn("metadata is missing", str(blocked))

    def test_a_metadata_path_that_is_a_directory_holds(self):
        # The folder walk accepts a directory, so only the metadata check can
        # refuse one standing where the metadata file should be.
        files = {"stubs/pytz/METADATA.toml/inner": self.META}
        before = self.api.commit({**files, "stubs/pytz/a.pyi": b"1\n"})
        after = self.api.commit({**files, "stubs/pytz/a.pyi": b"2\n"})

        self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_the_old_commits_metadata_must_prove_the_same_distribution(self):
        # The new commit is fine; only the old one is wrong, so only the
        # before-side check can hold each case.
        new = self.stubs({"a.pyi": b"2\n"})
        cases = {
            "another distribution": b'version = "1"\nstub-distribution = "types-other"\n',
            "no version": b"",
            "malformed": b"= nope",
        }
        for name, meta in cases.items():
            with self.subTest(name):
                before = self.api.commit(
                    {"stubs/pytz/METADATA.toml": meta, "stubs/pytz/a.pyi": b"1\n"}
                )
                after = self.api.commit(new)

                self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_a_rename_that_changes_the_mode_holds(self):
        # Git sees a 73 percent rename plus a mode change; the trees see a
        # removal and an addition, and the executable addition must hold.
        body = b"one\ntwo\nthree\nfour\n"
        before = self.api.commit(self.stubs({"a.pyi": body}))
        after = self.api.commit(
            self.stubs({"b.pyi": ("100755", body.replace(b"four", b"five"))})
        )

        self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_a_removed_executable_file_holds(self):
        # A removal adds no code, but its mode still cannot be compared to a
        # rename partner, so the hold covers the old side too.
        before = self.api.commit(
            self.stubs({"a.pyi": ("100755", b"one\n"), "b.pyi": b"1\n"})
        )
        after = self.api.commit(self.stubs({"b.pyi": b"1\n"}))

        self.assertBlocked("source_incomplete", self.collect, before, after)

    def test_a_plain_rename_still_reviews_both_paths(self):
        body = b"one\ntwo\nthree\nfour\n"
        before = self.api.commit(self.stubs({"a.pyi": body}))
        after = self.api.commit(self.stubs({"b.pyi": body + b"five\n"}))

        _, patches = self.collect(before, after)

        self.assertEqual(
            ["stubs/pytz/a.pyi", "stubs/pytz/b.pyi"], [item["path"] for item in patches]
        )

    def test_an_in_folder_comparison_row_without_a_patch_holds(self):
        before = self.api.commit(self.stubs({"a.pyi": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"2\n"}))
        row = {"filename": "stubs/pytz/a.pyi", "status": "modified"}

        for patch in (None, ""):
            with self.subTest(patch=patch):
                self.assertBlocked(
                    "source_unavailable",
                    self.collect,
                    before,
                    after,
                    "types-pytz",
                    "pytz",
                    [{**row, "patch": patch}],
                )

    def test_comparison_rows_are_checked_only_inside_the_folder(self):
        before = self.api.commit(self.stubs({"a.pyi": b"1\n"}, **{"x/y.txt": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"2\n"}, **{"x/y.txt": b"2\n"}))
        files = [
            {"filename": "x/y.txt", "status": "modified"},
            {"filename": "stubs/pytz/a.pyi", "status": "modified", "patch": "@@"},
        ]

        scope, patches = self.collect(before, after, "types-pytz", "pytz", files)

        self.assertEqual(("stubs/pytz/", 1), (scope, len(patches)))

    def test_an_in_folder_comparison_row_the_trees_do_not_show_holds(self):
        before = self.api.commit(self.stubs({"a.pyi": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"2\n"}))
        files = [{"filename": "stubs/pytz/ghost.pyi", "status": "added", "patch": "@@"}]

        self.assertBlocked(
            "source_incomplete", self.collect, before, after, "types-pytz", "pytz", files
        )

    def test_a_missing_or_malformed_inventory_holds(self):
        before = self.api.commit(self.stubs({"a.pyi": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"2\n"}))
        row = {"filename": "other/x", "status": "modified", "patch": "@@"}

        for name, files in (
            ("none", None),
            ("empty", []),
            ("not a list", "files"),
            ("malformed row", [row, "x"]),
        ):
            with self.subTest(name):
                with self.assertRaises(ReviewBlocked):
                    sources.package_patches(
                        self.api, REPO, before, after, "types-pytz", "pytz", files
                    )

    def test_comparison_rows_that_cannot_come_from_the_api_hold(self):
        before = self.api.commit(self.stubs({"a.pyi": b"1\n", "b.pyi": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"2\n", "b.pyi": b"2\n"}))
        row_a = {"filename": "stubs/pytz/a.pyi", "status": "modified", "patch": "@@"}
        row_b = {"filename": "stubs/pytz/b.pyi", "status": "modified", "patch": "@@"}
        outside = {"filename": "other/x", "status": "modified", "patch": "@@"}
        cap = sources.MAX_COMPARE_FILES

        renamed = {
            "filename": "stubs/pytz/a.pyi",
            "previous_filename": "stubs/pytz/b.pyi",
            "status": "renamed",
            "patch": "@@",
        }
        cases = {
            "a rename whose old file only changed in place": [renamed],
            "300 empty objects": [{}] * cap,
            "a row without a filename": [outside, {"status": "modified"}, row_a, row_b],
            "more rows than the API sends": [outside] * cap + [row_a, row_b],
            "duplicate in-folder rows": [row_a, row_a, row_b],
            # A modified row naming another changed file as its old name would
            # otherwise stand in for that file's own missing row.
            "an old name on a modified row": [dict(row_a, previous_filename="stubs/pytz/b.pyi")],
        }
        for name, files in cases.items():
            with self.subTest(name):
                with self.assertRaises(ReviewBlocked):
                    sources.package_patches(
                        self.api, REPO, before, after, "types-pytz", "pytz", files
                    )

    def test_a_rename_row_whose_new_file_was_added_holds_when_the_old_one_only_changed(self):
        before = self.api.commit(self.stubs({"b.pyi": b"1\n"}))
        after = self.api.commit(self.stubs({"a.pyi": b"1\n", "b.pyi": b"2\n"}))
        renamed = {
            "filename": "stubs/pytz/a.pyi",
            "previous_filename": "stubs/pytz/b.pyi",
            "status": "renamed",
            "patch": "@@",
        }
        with self.assertRaisesRegex(ReviewBlocked, "does not match immutable trees"):
            self.collect(before, after, files=[renamed])

    def test_a_real_rename_still_reviews(self):
        body = b"one\ntwo\nthree\nfour\n"
        before = self.api.commit(self.stubs({"a.pyi": body}))
        after = self.api.commit(self.stubs({"b.pyi": body}))
        renamed = {
            "filename": "stubs/pytz/b.pyi",
            "previous_filename": "stubs/pytz/a.pyi",
            "status": "renamed",
            "patch": "@@",
        }
        _, patches = self.collect(before, after, files=[renamed])
        self.assertEqual(
            sorted(p["path"] for p in patches), ["stubs/pytz/a.pyi", "stubs/pytz/b.pyi"]
        )

    def test_below_the_cap_the_inventory_must_list_every_changed_path(self):
        body = b"one\ntwo\nthree\nfour\n"
        before = self.api.commit(self.stubs({"a.pyi": body}))
        after = self.api.commit(self.stubs({"b.pyi": body + b"five\n"}))
        unrelated = {"filename": "other/x", "status": "modified", "patch": "@@"}
        rename = {
            "filename": "stubs/pytz/b.pyi",
            "previous_filename": "stubs/pytz/a.pyi",
            "status": "renamed",
            "patch": "@@",
        }
        added = {"filename": "stubs/pytz/b.pyi", "status": "added", "patch": "@@"}

        # Both names of a rename must appear, so the new name alone holds.
        for files in ([unrelated], [unrelated, added]):
            with self.subTest(files=files):
                self.assertBlocked(
                    "source_unavailable",
                    self.collect,
                    before,
                    after,
                    "types-pytz",
                    "pytz",
                    files,
                )
        scope, patches = self.collect(
            before, after, "types-pytz", "pytz", [unrelated, rename]
        )
        self.assertEqual(("stubs/pytz/", 2), (scope, len(patches)))

    def test_a_declared_folder_that_is_not_one_directory_holds(self):
        before, after = self.states(self.stubs({"a": b"1\n"}), self.stubs({"a": b"2\n"}))
        for folder in ("pytz/sub", "", "..", "other"):
            with self.subTest(folder), self.assertRaises(ReviewBlocked):
                self.collect(before, after, "types-pytz", folder)

    def test_non_stub_distribution_names_hold(self):
        before, after = self.states(self.stubs({"a": b"1\n"}), self.stubs({"a": b"2\n"}))
        for name in ("pytz", "types-", "types"):
            with self.subTest(name), self.assertRaisesRegex(
                ReviewBlocked, "not a stub package"
            ):
                self.collect(before, after, name)

    def test_an_added_or_removed_empty_file_holds_listed_or_not(self):
        old, new = self.stubs({"a.pyi": b"1\n"}), self.stubs(
            {"a.pyi": b"2\n", "empty.pyi": b""}
        )
        before, after = self.states(old, new)
        listed = [
            {"filename": "stubs/pytz/a.pyi", "status": "modified", "patch": "@@"},
            {"filename": "stubs/pytz/empty.pyi", "status": "added"},
        ]
        with self.assertRaisesRegex(ReviewBlocked, "patch unavailable"):
            self.collect(before, after, files=listed)

        # An empty file has no patch from GitHub, so omitting it holds too, even from a full-size list.
        padding = [
            {"filename": f"other/{n}", "status": "modified", "patch": "@@"}
            for n in range(sources.MAX_COMPARE_FILES - 1)
        ]
        for name, (old, new) in {"addition": (old, new), "removal": (new, old)}.items():
            with self.subTest(name):
                before, after = self.states(old, new)
                with self.assertRaisesRegex(ReviewBlocked, "patch unavailable: stubs/pytz/empty.pyi"):
                    self.collect(before, after, files=[listed[0]] + padding)

    def test_a_nonempty_listed_patch_cannot_stand_in_for_an_empty_file(self):
        # GitHub never sends a patch for an empty file, so a row claiming one
        # contradicts the trees; the rebuilt empty patch must still hold.
        with_empty = self.stubs({"a.pyi": b"2\n", "empty.pyi": b""})
        without = self.stubs({"a.pyi": b"1\n"})
        listed = [
            {"filename": "stubs/pytz/a.pyi", "status": "modified", "patch": "@@"},
            {"filename": "stubs/pytz/empty.pyi", "status": "added", "patch": "@@"},
        ]
        for name, (old, new, status) in {
            "addition": (without, with_empty, "added"),
            "removal": (with_empty, self.stubs({"a.pyi": b"1\n"}), "removed"),
        }.items():
            with self.subTest(name):
                before, after = self.states(old, new)
                rows = [dict(listed[0]), dict(listed[1], status=status)]
                if name == "removal":
                    rows[0]["status"] = "modified"
                with self.assertRaisesRegex(
                    ReviewBlocked, "patch unavailable: stubs/pytz/empty.pyi"
                ):
                    self.collect(before, after, files=rows)

    def test_a_list_that_omits_a_changed_path_holds_at_any_size(self):
        before, after = self.states(
            self.stubs({"a.pyi": b"1\n", "b.pyi": b"1\n"}),
            self.stubs({"a.pyi": b"2\n", "b.pyi": b"2\n"}),
        )
        shown = {"filename": "stubs/pytz/a.pyi", "status": "modified", "patch": "@@"}
        for size in (1, sources.MAX_COMPARE_FILES - 1, sources.MAX_COMPARE_FILES):
            rows = [shown] + [
                {"filename": f"other/{n}", "status": "modified", "patch": "@@"}
                for n in range(size - 1)
            ]
            with self.subTest(rows=len(rows)):
                with self.assertRaisesRegex(
                    ReviewBlocked, "patch unavailable: stubs/pytz/b.pyi"
                ):
                    self.collect(before, after, files=rows)

    def test_a_full_size_list_that_names_every_folder_file_reviews(self):
        before, after = self.states(
            self.stubs({"a.pyi": b"1\n", "b.pyi": b"1\n"}),
            self.stubs({"a.pyi": b"2\n", "b.pyi": b"2\n"}),
        )
        rows = [
            {"filename": f"stubs/pytz/{n}.pyi", "status": "modified", "patch": "@@"}
            for n in "ab"
        ] + [
            {"filename": f"other/{n}", "status": "modified", "patch": "@@"}
            for n in range(sources.MAX_COMPARE_FILES - 2)
        ]
        self.assertEqual(len(rows), sources.MAX_COMPARE_FILES)

        _, patches = self.collect(before, after, files=rows)

        self.assertEqual(
            ["stubs/pytz/a.pyi", "stubs/pytz/b.pyi"], [p["path"] for p in patches]
        )

    def test_oversized_in_package_change_still_holds(self):
        before, after = self.states(
            self.stubs({"a.pyi": b"1\n"}),
            self.stubs({"a.pyi": b"x" * (sources.MAX_BLOB_BYTES + 1)}),
        )

        self.assertBlocked("large_review_required", self.collect, before, after)


class PatchRepresentationTests(unittest.TestCase):
    def test_round_trip_matches_git_for_line_ending_and_newline_edges(self):
        cases = [
            (b"a\r\nb\r\n", b"a\r\nb\n"),
            (b"a\nb", b"a\nb\n"),
            (b"a\nb\n", b"a\nb"),
            (b"", b"x"),
            (b"x\n", b""),
            (b"\xe2\x80\xa8\n\xc2\x85\rmid\n", b"\xe2\x80\xa8\n\xc2\x85\rMID\n"),
            (
                b"".join(b"%d\n" % n for n in range(30)),
                b"".join(b"%d\n" % n for n in range(1, 31)),
            ),
        ]
        for old, new in cases:
            with self.subTest(old=old, new=new):
                patch = sources.unified_patch(old, new)
                self.assertEqual(sources.apply_patch(old, patch), new)
                self.assertEqual(git_apply(old, patch), new)

    def test_identical_bytes_produce_an_empty_patch(self):
        self.assertEqual(sources.unified_patch(b"a\nb", b"a\nb"), "")

    def test_apply_rejects_inconsistent_hunks(self):
        cases = {
            "count too small": "@@ -1,1 +1,1 @@\n-a\n+b\n+c",
            "count too large": "@@ -1,2 +1,1 @@\n-a\n+b",
            "context mismatch": "@@ -1,1 +1,1 @@\n z\n",
            "position beyond file": "@@ -5,1 +5,1 @@\n-a\n+b",
            "new position mismatch": "@@ -1,1 +3,1 @@\n-a\n+b",
            "overlapping hunks": "@@ -2,1 +2,1 @@\n-b\n+B\n@@ -1,1 +1,1 @@\n-a\n+A",
            "empty hunk": "@@ -1,0 +1,0 @@",
            "bare text": "-a\n+b",
        }
        for name, patch in cases.items():
            with self.subTest(name):
                with self.assertRaises(ReviewBlocked):
                    sources.apply_patch(b"a\nb\n", patch)

    def test_diff_budget_falls_back_to_complete_replacement(self):
        old = b"".join(b"%d\n" % n for n in range(400))
        new = b"".join(b"x%d\n" % n for n in range(400))

        with mock.patch.object(sources, "MAX_DIFF_STEPS", 50):
            patch = sources.unified_patch(old, new)

        self.assertTrue(patch.startswith("@@ -1,400 +1,400 @@\n-0\n-1\n"))
        self.assertEqual(sources.apply_patch(old, patch), new)


if __name__ == "__main__":
    unittest.main()

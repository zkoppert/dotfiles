import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import dependency_actions
from dependency_failures import ReviewBlocked

OLD = "a" * 40
NEW = "b" * 40
OTHER_OLD = "c" * 40
OTHER_NEW = "d" * 40
REPO = "example/source"
SUBPATH_REPO = "example/tooling"


class FakeClient:
    def __init__(self):
        self.tag_refs = {}
        self.annotated = {}

    def request(self, method, path, expression="."):
        self.last = (method, path, expression)
        if "/tags?" in path:
            parts = path.split("/repos/", 1)[1]
            repo = parts.split("/tags?", 1)[0]
            query = parse_qs(urlsplit(path).query)
            page = int(query.get("page", ["1"])[0])
            return self.tag_refs.get(repo, {}).get(page, [])
        if "/git/tags/" in path:
            sha = path.rsplit("/", 1)[-1]
            return {"object": self.annotated[sha]}
        if "/git/matching-refs/tags/" in path:
            repo, tag = path.split("/repos/", 1)[1].split("/git/matching-refs/tags/", 1)
            return [
                {
                    "ref": "refs/tags/" + entry["name"],
                    "object": {"type": "commit", "sha": entry["commit"]["sha"]},
                }
                for entry in self.tag_refs.get(repo, {}).get(1, [])
                if entry["name"] == tag
            ]
        if path.startswith("/repos/") and len(path.split("/")) == 4:
            return {"id": 1234, "full_name": path.removeprefix("/repos/")}
        raise AssertionError(path)


class DependencyActionsTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient()
        self.source_store = {}
        source = mock.patch.object(
            dependency_actions.dependency_sources,
            "read_text",
            side_effect=self.read_text,
        )
        source.start()
        self.addCleanup(source.stop)
        entries = mock.patch.object(
            dependency_actions.dependency_sources,
            "file_info",
            side_effect=self.file_info,
        )
        entries.start()
        self.addCleanup(entries.stop)
        self._add_tags(REPO, "v1.2.3", OLD)
        self._add_tags(REPO, "v1.2.4", NEW)
        self._add_tags(SUBPATH_REPO, "v2.0.0", OTHER_OLD)
        self._add_tags(SUBPATH_REPO, "v2.0.1", OTHER_NEW)

    def _add_tags(self, repo, version, commit):
        page = self.client.tag_refs.setdefault(repo, {}).setdefault(1, [])
        page.append({"name": version, "commit": {"sha": commit}})
        self.client.tag_refs.setdefault(repo, {}).setdefault(2, [])

    def read_text(self, client, repo, commit, path):
        return self.source_store.get((repo, commit, path))

    def file_info(self, client, repo, commit, path):
        text = self.read_text(client, repo, commit, path)
        return (
            {"mode": "100644", "size": len(text.encode())} if text is not None else None
        )

    def set_workflow(self, path, old_text, new_text):
        self.source_store[("owner/repo", "before", path)] = old_text
        self.source_store[("owner/repo", "after", path)] = new_text

    def set_metadata(self, action_repo, old_sha, new_sha, subpath="", text=None):
        body = text or "name: action\nruns:\n  using: node20\n  main: dist/index.js\n"
        prefix = f"{subpath}/" if subpath else ""
        path = f"{prefix}action.yml"
        self.source_store[(action_repo, old_sha, path)] = body
        self.source_store[(action_repo, new_sha, path)] = body
        self.source_store[(action_repo, old_sha, prefix + "dist/index.js")] = (
            "module.exports = {};\n"
        )
        self.source_store[(action_repo, new_sha, prefix + "dist/index.js")] = (
            "module.exports = {};\n"
        )

    def workflow_patch(self, path=".github/workflows/test.yml"):
        return {"path": path, "previous_path": "", "patch": "@@ -1 +1 @@"}

    def graph_row(self, manifest, repo, old_sha, new_sha, vulnerabilities=None):
        source = f"https://github.com/{repo}"
        old = {
            "change_type": "removed",
            "ecosystem": "actions",
            "name": repo,
            "manifest": manifest,
            "version": old_sha,
            "source_repository_url": source,
            "vulnerabilities": [],
        }
        new = {
            **old,
            "change_type": "added",
            "version": new_sha,
            "vulnerabilities": vulnerabilities or [],
        }
        return [old, new]

    def resolve(self, graph_changes, consumer):
        return dependency_actions.resolve(
            self.client,
            "owner/repo",
            "before",
            "after",
            graph_changes,
            consumer,
        )

    def test_resolve_deduplicates_pair_and_preserves_subpath_provenance(self):
        path_one = ".github/workflows/a.yml"
        path_two = ".github/workflows/b.yml"
        old_one = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{OLD}\n"
        new_one = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{NEW}\n"
        old_two = (
            "jobs:\n"
            "  test:\n"
            "    steps:\n"
            f"      - uses: {REPO}/sub/action@{OLD} # v1.2.3\n"
        )
        new_two = (
            "jobs:\n"
            "  test:\n"
            "    steps:\n"
            f"      - uses: {REPO}/sub/action@{NEW} # v1.2.4\n"
        )
        self.set_workflow(path_one, old_one, new_one)
        self.set_workflow(path_two, old_two, new_two)
        self.set_metadata(REPO, OLD, NEW)
        self.set_metadata(REPO, OLD, NEW, subpath="sub/action")
        graph = self.graph_row(path_one, REPO, OLD, NEW) + self.graph_row(
            path_two, REPO, OLD, NEW
        )
        pairs, manifests = self.resolve(
            graph, [self.workflow_patch(path_one), self.workflow_patch(path_two)]
        )
        self.assertEqual({path_one, path_two}, manifests)
        self.assertEqual(1, len(pairs))
        old, new = pairs[0]
        self.assertEqual("v1.2.3", old["version"])
        self.assertEqual("v1.2.4", new["version"])
        self.assertEqual(["", "sub/action"], new["action_paths"])
        self.assertEqual("complete", new["graph_coverage"])
        self.assertEqual(2, len(new["references"]))

    def test_resolve_accepts_graph_gaps_as_unknown_vulnerability_status(self):
        path = ".github/workflows/test.yml"
        old_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            f"      - uses: {SUBPATH_REPO}/nested/action@{OTHER_OLD}\n"
        )
        new_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            f"      - uses: {SUBPATH_REPO}/nested/action@{OTHER_NEW}\n"
        )
        self.set_workflow(path, old_text, new_text)
        self.set_metadata(SUBPATH_REPO, OTHER_OLD, OTHER_NEW, subpath="nested/action")
        pairs, _ = self.resolve([], [self.workflow_patch(path)])
        old, new = pairs[0]
        self.assertIsNone(old["vulnerabilities"])
        self.assertIsNone(new["vulnerabilities"])
        self.assertEqual("partial", new["graph_coverage"])

    def test_blocks_comment_sha_mismatch(self):
        path = ".github/workflows/test.yml"
        old_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            f"      - uses: {REPO}@{OLD} # v1.2.3\n"
        )
        new_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            f"      - uses: {REPO}@{NEW} # v9.9.9\n"
        )
        self.set_workflow(path, old_text, new_text)
        self.set_metadata(REPO, OLD, NEW)
        with self.assertRaises(ReviewBlocked) as context:
            self.resolve(
                self.graph_row(path, REPO, OLD, NEW), [self.workflow_patch(path)]
            )
        self.assertEqual("identity_unresolved", context.exception.code)

    def test_blocks_fake_uses_inside_block_scalars(self):
        path = ".github/workflows/test.yml"
        old_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - run: |\n"
            f"          echo uses: {REPO}@{OLD}\n"
        )
        new_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - run: |\n"
            f"          echo uses: {REPO}@{NEW}\n"
        )
        self.set_workflow(path, old_text, new_text)
        with self.assertRaises(ReviewBlocked) as context:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("reference_unsupported", context.exception.code)

    def test_blocks_workflow_reorders_and_extra_edits(self):
        path = ".github/workflows/test.yml"
        old_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            f"      - uses: {REPO}@{OLD}\n"
            "      - name: lint\n"
            "        run: make lint\n"
        )
        new_text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - name: lint\n"
            "        run: make lint\n"
            f"      - uses: {REPO}@{NEW}\n"
        )
        self.set_workflow(path, old_text, new_text)
        self.set_metadata(REPO, OLD, NEW)
        with self.assertRaises(ReviewBlocked) as context:
            self.resolve(
                self.graph_row(path, REPO, OLD, NEW), [self.workflow_patch(path)]
            )
        self.assertEqual("reference_unsupported", context.exception.code)

    def test_blocks_aliases_duplicate_keys_and_unknown_tags(self):
        alias_path = ".github/workflows/alias.yml"
        self.set_workflow(
            alias_path,
            (
                "jobs:\n"
                "  build: &job\n"
                "    steps:\n"
                f"      - uses: {REPO}@{OLD}\n"
            ),
            (
                "jobs:\n"
                "  build:\n"
                "    steps:\n"
                "      - <<: *job\n"
                f"      - uses: {REPO}@{NEW}\n"
            ),
        )
        self.set_metadata(REPO, OLD, NEW)
        with self.assertRaises(ReviewBlocked) as alias_error:
            self.resolve(
                self.graph_row(alias_path, REPO, OLD, NEW),
                [self.workflow_patch(alias_path)],
            )
        self.assertEqual("reference_unsupported", alias_error.exception.code)

        duplicate_path = ".github/workflows/duplicate.yml"
        self.set_workflow(
            duplicate_path,
            ("jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{OLD}\n"),
            (
                "jobs:\n"
                "  build:\n"
                "    steps:\n"
                f"      - uses: {REPO}@{NEW}\n"
                f"      - uses: {REPO}@{NEW}\n"
            ),
        )
        with self.assertRaises(ReviewBlocked) as duplicate_error:
            self.resolve(
                self.graph_row(duplicate_path, REPO, OLD, NEW),
                [self.workflow_patch(duplicate_path)],
            )
        self.assertEqual("reference_unsupported", duplicate_error.exception.code)

        tag_path = ".github/workflows/tag.yml"
        self.set_workflow(
            tag_path,
            ("jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{OLD}\n"),
            ("jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{NEW}\n"),
        )
        self.set_metadata(
            REPO, OLD, NEW, text="name: action\nruns: !custom\n  using: node20\n"
        )
        with self.assertRaises(ReviewBlocked) as tag_error:
            self.resolve(
                self.graph_row(tag_path, REPO, OLD, NEW),
                [self.workflow_patch(tag_path)],
            )
        self.assertEqual("reference_unsupported", tag_error.exception.code)

    def test_blocks_graph_conflicts_unmatched_rows_and_duplicate_inconsistency(self):
        path = ".github/workflows/test.yml"
        old_text = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{OLD}\n"
        new_text = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{NEW}\n"
        self.set_workflow(path, old_text, new_text)
        self.set_metadata(REPO, OLD, NEW)

        conflict = self.graph_row(path, REPO, OLD, "e" * 40)
        with self.assertRaises(ReviewBlocked) as conflict_error:
            self.resolve(conflict, [self.workflow_patch(path)])
        self.assertEqual("graph_conflict", conflict_error.exception.code)

        unmatched = self.graph_row(path, REPO, OLD, NEW) + self.graph_row(
            ".github/workflows/other.yml", REPO, OLD, NEW
        )
        with self.assertRaises(ReviewBlocked) as unmatched_error:
            self.resolve(unmatched, [self.workflow_patch(path)])
        self.assertEqual("graph_conflict", unmatched_error.exception.code)

        inconsistent_dup = self.graph_row(path, REPO, OLD, NEW)
        inconsistent_dup.append(
            {
                **inconsistent_dup[1],
                "change_type": "added",
                "source_repository_url": "https://github.com/example/other",
            }
        )
        with self.assertRaises(ReviewBlocked) as duplicate_error:
            self.resolve(inconsistent_dup, [self.workflow_patch(path)])
        self.assertEqual("graph_conflict", duplicate_error.exception.code)

    def test_blocks_target_vulnerability_flags_and_external_metadata_execution(self):
        path = ".github/workflows/test.yml"
        old_text = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{OLD}\n"
        new_text = "jobs:\n" "  build:\n" "    steps:\n" f"      - uses: {REPO}@{NEW}\n"
        self.set_workflow(path, old_text, new_text)
        self.set_metadata(REPO, OLD, NEW)
        with self.assertRaises(ReviewBlocked) as advisory_error:
            self.resolve(
                self.graph_row(
                    path, REPO, OLD, NEW, vulnerabilities=[{"ghsa_id": "GHSA-123"}]
                ),
                [self.workflow_patch(path)],
            )
        self.assertEqual("advisory_found", advisory_error.exception.code)

        self.set_metadata(
            REPO,
            OLD,
            NEW,
            text="name: action\nruns:\n  using: docker\n  image: docker://ghcr.io/ossf/scorecard-action:v2.6.0\n",
        )
        with self.assertRaises(ReviewBlocked) as metadata_error:
            self.resolve(
                self.graph_row(path, REPO, OLD, NEW), [self.workflow_patch(path)]
            )
        self.assertEqual("external_execution", metadata_error.exception.code)

    def test_metadata_ambiguity_and_missing_node_entrypoint_hold(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD}\n"
        self.set_workflow(path, old, old.replace(OLD, NEW))
        self.set_metadata(REPO, OLD, NEW)
        self.source_store[(REPO, NEW, "action.yaml")] = self.source_store[
            (REPO, NEW, "action.yml")
        ]
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("reference_unsupported", caught.exception.code)
        del self.source_store[(REPO, NEW, "action.yaml")]
        del self.source_store[(REPO, NEW, "dist/index.js")]
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("source_incomplete", caught.exception.code)

    def test_parent_relative_entrypoints_stay_inside_the_repository(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}/init@{OLD} # v1.2.3\n"
        self.set_workflow(path, old, old.replace(OLD, NEW).replace("v1.2.3", "v1.2.4"))
        for sha in (OLD, NEW):
            self.source_store[(REPO, sha, "init/action.yml")] = (
                'runs:\n  using: node24\n  main: "../lib/init.js"\n'
            )
            self.source_store[(REPO, sha, "lib/init.js")] = "module.exports = {};\n"
        pairs, _ = self.resolve([], [self.workflow_patch(path)])
        self.assertEqual(["init"], pairs[0][1]["action_paths"])
        self.source_store[(REPO, NEW, "init/action.yml")] = (
            'runs:\n  using: node24\n  main: "../../outside.js"\n'
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("source_incomplete", caught.exception.code)

    def test_target_flags_are_checked_before_duplicate_collapse_in_any_order(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD}\n"
        self.set_workflow(path, old, old.replace(OLD, NEW))
        self.set_metadata(REPO, OLD, NEW)
        clean = self.graph_row(path, REPO, OLD, NEW)
        flagged = {**clean[1], "vulnerabilities": [{"ghsa_id": "GHSA-target"}]}
        for graph in (clean + [flagged], [flagged] + clean):
            with self.assertRaises(ReviewBlocked) as caught:
                self.resolve(graph, [self.workflow_patch(path)])
            self.assertEqual("advisory_found", caught.exception.code)
        clean[0]["vulnerabilities"] = [{"ghsa_id": "GHSA-old-only"}]
        pairs, _ = self.resolve(clean, [self.workflow_patch(path)])
        self.assertEqual([], pairs[0][1]["vulnerabilities"])

    def test_duplicate_mapping_keys_are_not_normalized_away(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD}\n"
        self.set_workflow(
            path,
            old,
            old.replace(OLD, NEW) + "        uses: other/action@" + NEW + "\n",
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("reference_unsupported", caught.exception.code)

    def test_yaml_line_break_marks_use_actual_scalar_offsets(self):
        path = ".github/workflows/test.yml"
        old = f"# comment with another YAML break\u2028\njobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD} # v1.2.3\n"
        self.set_workflow(path, old, old.replace(OLD, NEW).replace("v1.2.3", "v1.2.4"))
        self.set_metadata(REPO, OLD, NEW)
        pairs, _ = self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("v1.2.4", pairs[0][1]["version"])

    def test_matching_refs_malformed_objects_are_typed_identity_holds(self):
        for response in (
            None,
            {},
            [None],
            [{"ref": "refs/tags/v1.2.3"}],
            [{"ref": "refs/tags/v1.2.3", "object": None}],
            [{"ref": "refs/tags/v1.2.3", "object": {"type": "commit", "sha": "bad"}}],
        ):
            with self.subTest(response=response), mock.patch.object(
                self.client, "request", return_value=response
            ):
                with self.assertRaises(ReviewBlocked) as caught:
                    dependency_actions._tag_refs(self.client, REPO, "v1.2.3")
                self.assertEqual("identity_unresolved", caught.exception.code)

    def test_permissions_edit_cannot_hide_behind_a_valid_pin_update(self):
        path = ".github/workflows/test.yml"
        old = f"permissions:\n  contents: read\njobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD}\n"
        self.set_workflow(
            path,
            old,
            old.replace(OLD, NEW).replace("contents: read", "contents: write"),
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve([], [self.workflow_patch(path)])
        self.assertEqual("reference_unsupported", caught.exception.code)

    def test_graph_qualified_subpath_matches_only_the_observed_reference(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}/sub/action@{OLD}\n"
        self.set_workflow(path, old, old.replace(OLD, NEW))
        self.set_metadata(REPO, OLD, NEW, subpath="sub/action")
        graph = self.graph_row(path, REPO, OLD, NEW)
        for entry in graph:
            entry["name"] += "/sub/action"
        pairs, _ = self.resolve(graph, [self.workflow_patch(path)])
        self.assertEqual("complete", pairs[0][1]["graph_coverage"])
        for entry in graph:
            entry["name"] = REPO + "/another/path"
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve(graph, [self.workflow_patch(path)])
        self.assertEqual("graph_conflict", caught.exception.code)

    def test_repository_case_does_not_change_graph_identity(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO.upper()}@{OLD}\n"
        self.set_workflow(path, old, old.replace(OLD, NEW))
        self.set_metadata(REPO, OLD, NEW)
        pairs, _ = self.resolve(
            self.graph_row(path, REPO, OLD, NEW), [self.workflow_patch(path)]
        )
        self.assertEqual(REPO, pairs[0][1]["name"])
        self.assertEqual("complete", pairs[0][1]["graph_coverage"])

    CALLED = ".github/workflows/reusable.yml"
    NESTED = "example/nested"
    NESTED_SHA = "e" * 40

    def caller(self, sha, secrets="", comment=""):
        return (
            "jobs:\n"
            "  call:\n"
            f"    uses: {REPO}/{self.CALLED}@{sha}{comment}\n"
            f"{secrets}"
        )

    def set_called(self, old_text=None, new_text=None):
        body = (
            "on: workflow_call\n"
            "jobs:\n"
            "  run:\n"
            "    steps:\n"
            f"      - uses: {self.NESTED}@{self.NESTED_SHA}\n"
        )
        self.source_store[(REPO, OLD, self.CALLED)] = old_text or body
        self.source_store[(REPO, NEW, self.CALLED)] = new_text or body

    def resolve_caller(self, old, new):
        path = ".github/workflows/test.yml"
        self.set_workflow(path, old, new)
        graph = self.graph_row(path, REPO, OLD, NEW)
        for entry in graph:
            entry["name"] += "/" + self.CALLED
        return self.resolve(graph, [self.workflow_patch(path)])

    def test_job_level_reusable_workflow_pin_update_is_reviewable(self):
        self.set_called()
        pairs, manifests = self.resolve_caller(
            self.caller(OLD, comment=" # v1.2.3"), self.caller(NEW, comment=" # v1.2.4")
        )
        old, new = pairs[0]
        self.assertEqual({".github/workflows/test.yml"}, manifests)
        self.assertEqual([self.CALLED], new["action_paths"])
        self.assertEqual("v1.2.4", new["version"])
        self.assertEqual("complete", new["graph_coverage"])
        self.assertEqual("jobs.call.uses", new["references"][0]["selector"])

    def test_reusable_workflow_without_comment_needs_a_unique_stable_tag(self):
        self.set_called()
        pairs, _ = self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("v1.2.3", pairs[0][0]["version"])
        self.client.tag_refs[REPO][1] = [
            entry
            for entry in self.client.tag_refs[REPO][1]
            if entry["commit"]["sha"] != NEW
        ]
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("identity_unresolved", caught.exception.code)

    def test_reusable_workflow_caller_edits_beyond_the_pin_still_hold(self):
        self.set_called()
        secrets = "    secrets:\n      token: ${{ secrets.TOKEN }}\n"
        broader = "    secrets: inherit\n"
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(
                self.caller(OLD, secrets), self.caller(NEW, broader)
            )
        self.assertEqual("reference_unsupported", caught.exception.code)

    NESTED_NEW = "f" * 40

    def called_with(self, nested_line):
        return (
            "on: workflow_call\njobs:\n  run:\n    steps:\n"
            f"      - uses: {nested_line}\n"
        )

    def test_reusable_workflow_nested_references_must_be_pinned(self):
        for name, new_body in {
            "unpinned": self.called_with(f"{self.NESTED}@v4"),
            "local": self.called_with("./local-action"),
        }.items():
            with self.subTest(name=name):
                self.set_called(new_text=new_body)
                with self.assertRaises(ReviewBlocked) as caught:
                    self.resolve_caller(self.caller(OLD), self.caller(NEW))
                self.assertEqual("external_execution", caught.exception.code)

    def test_unchanged_unpinned_or_local_nested_reference_still_holds(self):
        moved = f"{self.NESTED}@{self.NESTED_NEW}"
        for name, line in {
            "unpinned": "example/tagged@v4",
            "local": "./local-action",
        }.items():
            with self.subTest(name=name):
                self.set_called(
                    old_text=self.called_with(line)
                    + f"      - uses: {self.NESTED}@{self.NESTED_SHA}\n",
                    new_text=self.called_with(line) + f"      - uses: {moved}\n",
                )
                with self.assertRaises(ReviewBlocked) as caught:
                    self.resolve_caller(self.caller(OLD), self.caller(NEW))
                self.assertEqual("external_execution", caught.exception.code)
                self.assertIn("unpinned or local reference", str(caught.exception))

    def test_moved_nested_pin_is_reviewed_as_its_own_action_update(self):
        self._add_tags(self.NESTED, "v4.0.0", self.NESTED_SHA)
        self._add_tags(self.NESTED, "v4.0.1", self.NESTED_NEW)
        self.set_metadata(self.NESTED, self.NESTED_SHA, self.NESTED_NEW)
        self.set_called(
            new_text=self.called_with(f"{self.NESTED}@{self.NESTED_NEW}")
        )
        pairs, _ = self.resolve_caller(self.caller(OLD), self.caller(NEW))
        by_name = {new["name"]: (old, new) for old, new in pairs}
        self.assertEqual({REPO, self.NESTED}, set(by_name))
        old, new = by_name[self.NESTED]
        self.assertEqual(
            (self.NESTED_SHA, self.NESTED_NEW), (old["pinned_sha"], new["pinned_sha"])
        )
        self.assertEqual(("v4.0.0", "v4.0.1"), (old["version"], new["version"]))
        self.assertEqual("partial", new["graph_coverage"])
        self.assertIsNone(new["vulnerabilities"])

    def test_moved_nested_pin_still_needs_a_stable_tag_and_safe_metadata(self):
        self._add_tags(self.NESTED, "v4.0.0", self.NESTED_SHA)
        self.set_metadata(self.NESTED, self.NESTED_SHA, self.NESTED_NEW)
        self.set_called(
            new_text=self.called_with(f"{self.NESTED}@{self.NESTED_NEW}")
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("identity_unresolved", caught.exception.code)
        self._add_tags(self.NESTED, "v4.0.1", self.NESTED_NEW)
        docker = "name: a\nruns:\n  using: docker\n  image: Dockerfile\n"
        self.set_metadata(self.NESTED, self.NESTED_SHA, self.NESTED_NEW, text=docker)
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("external_execution", caught.exception.code)

    def test_reusable_workflow_cannot_add_remove_or_move_nested_workflows(self):
        other = "example/other"
        for name, new_body in {
            "added": self.called_with(f"{self.NESTED}@{self.NESTED_SHA}")
            + f"      - uses: {other}@{self.NESTED_NEW}\n",
            "replaced": self.called_with(f"{other}@{self.NESTED_NEW}"),
            "nested-workflow": (
                "on: workflow_call\njobs:\n  run:\n"
                f"    uses: {other}/.github/workflows/x.yml@{self.NESTED_NEW}\n"
            ),
        }.items():
            with self.subTest(name=name):
                self.set_called(new_text=new_body)
                with self.assertRaises(ReviewBlocked) as caught:
                    self.resolve_caller(self.caller(OLD), self.caller(NEW))
                self.assertEqual("external_execution", caught.exception.code)

    def test_moved_nested_workflow_holds(self):
        workflow = "example/other/.github/workflows/x.yml"
        self.set_called(
            old_text=f"on: workflow_call\njobs:\n  run:\n    uses: {workflow}@{self.NESTED_SHA}\n",
            new_text=f"on: workflow_call\njobs:\n  run:\n    uses: {workflow}@{self.NESTED_NEW}\n",
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("external_execution", caught.exception.code)

    def moved(self, old_text, new_text):
        self.set_called(old_text=old_text, new_text=new_text)
        return dependency_actions._check_reusable_workflow(
            self, self.client, REPO, self.CALLED, OLD, NEW
        )

    @staticmethod
    def jobs(*rows):
        """Build a called workflow with one job per (job id, step uses) row."""
        body = "".join(
            f"  {job}:\n    steps:\n" + "".join(f"      - uses: {uses}\n" for uses in steps)
            for job, steps in rows
        )
        return "on: workflow_call\njobs:\n" + body

    def test_repeated_pin_moves_only_the_step_that_changed(self):
        a, b = f"{self.NESTED}@{self.NESTED_SHA}", f"{self.NESTED}@{self.NESTED_NEW}"
        result = self.moved(
            self.jobs(("run", (a, a, b))), self.jobs(("run", (a, b, b)))
        )
        self.assertEqual([(self.NESTED, "", self.NESTED_SHA, self.NESTED_NEW, 1)], result)

    def test_yaml_boolean_job_ids_cannot_hide_an_unpinned_nested_reference(self):
        # PyYAML loads yes and on as the same True key, so one job would vanish.
        hidden = (
            "on: workflow_call\njobs:\n"
            "  yes:\n    uses: ./local-workflow.yml\n"
            f"  on:\n    steps:\n      - uses: {self.NESTED}@{self.NESTED_SHA}\n"
        )
        self.set_called(old_text=hidden, new_text=hidden)
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("reference_unsupported", caught.exception.code)

    def test_moved_nested_occurrences_count_against_the_reference_budget(self):
        def body(sha):
            steps = f"      - uses: {self.NESTED}@{sha}\n" * 201
            return "on: workflow_call\njobs:\n  run:\n    steps:\n" + steps

        self.set_called(
            old_text=body(self.NESTED_SHA), new_text=body(self.NESTED_NEW)
        )
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("large_review_required", caught.exception.code)

    def test_changed_count_of_an_unchanged_nested_pin_holds_explicitly(self):
        def body(count):
            steps = f"      - uses: {self.NESTED}@{self.NESTED_SHA}\n" * count
            return "on: workflow_call\njobs:\n  run:\n    steps:\n" + steps

        self.set_called(old_text=body(2), new_text=body(1))
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("external_execution", caught.exception.code)

    def test_swapped_jobs_review_each_move_as_its_own_update(self):
        a, b = f"{self.NESTED}@{self.NESTED_SHA}", f"{self.NESTED}@{self.NESTED_NEW}"
        result = self.moved(
            self.jobs(("build", (a,)), ("publish", (b,))),
            self.jobs(("build", (b,)), ("publish", (a,))),
        )
        self.assertEqual(
            [
                (self.NESTED, "", self.NESTED_SHA, self.NESTED_NEW, 1),
                (self.NESTED, "", self.NESTED_NEW, self.NESTED_SHA, 1),
            ],
            result,
        )

    def test_reordered_jobs_keep_their_pins(self):
        a, b = f"{self.NESTED}@{self.NESTED_SHA}", f"{self.NESTED}@{self.NESTED_NEW}"
        result = self.moved(
            self.jobs(("build", (a,)), ("publish", (b,))),
            self.jobs(("publish", (b,)), ("build", (a,))),
        )
        self.assertEqual([], result)

    def test_unrelated_inserted_step_shifts_no_pairing(self):
        def body(*lines):
            return "on: workflow_call\njobs:\n  run:\n    steps:\n" + "".join(
                f"      - {line}\n" for line in lines
            )

        result = self.moved(
            body("run: echo one", f"uses: {self.NESTED}@{self.NESTED_SHA}"),
            body(
                "run: echo zero",
                "run: echo one",
                f"uses: {self.NESTED}@{self.NESTED_NEW}",
            ),
        )
        self.assertEqual(
            [(self.NESTED, "", self.NESTED_SHA, self.NESTED_NEW, 1)], result
        )

    def test_nested_changes_that_cannot_be_paired_hold(self):
        a, b = f"{self.NESTED}@{self.NESTED_SHA}", f"{self.NESTED}@{self.NESTED_NEW}"
        other = f"example/other@{self.NESTED_SHA}"
        cases = {
            "one to two": (self.jobs(("j0", (a,))), self.jobs(("j0", (b,)), ("j1", (b,)))),
            "one to many": (self.jobs(("j0", (a,))), self.jobs(("j0", (b,) * 201))),
            "job renamed": (self.jobs(("build", (a,))), self.jobs(("make", (a,)))),
            "moved to another job": (
                self.jobs(("build", (a,)), ("publish", (other,))),
                self.jobs(("build", (other,)), ("publish", (a,))),
            ),
            "action replaced": (self.jobs(("run", (a,))), self.jobs(("run", (other,)))),
        }
        for name, (old, new) in cases.items():
            with self.subTest(name=name):
                self.set_called(old_text=old, new_text=new)
                with self.assertRaises(ReviewBlocked) as caught:
                    self.resolve_caller(self.caller(OLD), self.caller(NEW))
                self.assertEqual("external_execution", caught.exception.code)

    def test_nested_pin_is_credited_to_the_caller_of_that_workflow(self):
        other = ".github/workflows/other.yml"
        quiet = "on: workflow_call\njobs:\n  run:\n    runs-on: x\n    steps: []\n"
        self._add_tags(self.NESTED, "v4.0.0", self.NESTED_SHA)
        self._add_tags(self.NESTED, "v4.0.1", self.NESTED_NEW)
        self.set_metadata(self.NESTED, self.NESTED_SHA, self.NESTED_NEW)
        self.set_called(new_text=self.called_with(f"{self.NESTED}@{self.NESTED_NEW}"))
        self.source_store[(REPO, OLD, other)] = quiet
        self.source_store[(REPO, NEW, other)] = quiet
        graph = []
        for manifest, called in (
            (".github/workflows/a.yml", other),
            (".github/workflows/b.yml", self.CALLED),
        ):
            self.set_workflow(
                manifest,
                f"jobs:\n  call:\n    uses: {REPO}/{called}@{OLD}\n",
                f"jobs:\n  call:\n    uses: {REPO}/{called}@{NEW}\n",
            )
            rows = self.graph_row(manifest, REPO, OLD, NEW)
            for entry in rows:
                entry["name"] += "/" + called
            graph += rows
        pairs, _ = self.resolve(
            graph,
            [
                self.workflow_patch(".github/workflows/a.yml"),
                self.workflow_patch(".github/workflows/b.yml"),
            ],
        )
        nested = next(new for _, new in pairs if new["name"] == self.NESTED)
        self.assertEqual(
            [".github/workflows/b.yml"],
            [ref["manifest"] for ref in nested["references"]],
        )
        self.assertEqual(".github/workflows/b.yml", nested["manifest"])

    def test_nested_pin_names_every_caller_of_that_workflow(self):
        self._add_tags(self.NESTED, "v4.0.0", self.NESTED_SHA)
        self._add_tags(self.NESTED, "v4.0.1", self.NESTED_NEW)
        self.set_metadata(self.NESTED, self.NESTED_SHA, self.NESTED_NEW)
        self.set_called(new_text=self.called_with(f"{self.NESTED}@{self.NESTED_NEW}"))
        graph = []
        manifests = (".github/workflows/a.yml", ".github/workflows/b.yml")
        for manifest in manifests:
            self.set_workflow(
                manifest,
                f"jobs:\n  call:\n    uses: {REPO}/{self.CALLED}@{OLD}\n",
                f"jobs:\n  call:\n    uses: {REPO}/{self.CALLED}@{NEW}\n",
            )
            rows = self.graph_row(manifest, REPO, OLD, NEW)
            for entry in rows:
                entry["name"] += "/" + self.CALLED
            graph += rows
        pairs, _ = self.resolve(graph, [self.workflow_patch(m) for m in manifests])
        nested = next(new for _, new in pairs if new["name"] == self.NESTED)
        self.assertEqual(
            list(manifests), sorted(ref["manifest"] for ref in nested["references"])
        )

    def test_missing_called_workflow_holds(self):
        self.set_called()
        del self.source_store[(REPO, NEW, self.CALLED)]
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(self.caller(OLD), self.caller(NEW))
        self.assertEqual("source_incomplete", caught.exception.code)

    def test_job_level_uses_must_name_a_workflow_file(self):
        old = f"jobs:\n  call:\n    uses: {REPO}/sub/action@{OLD}\n"
        with self.assertRaises(ReviewBlocked) as caught:
            self.resolve_caller(old, old.replace(OLD, NEW))
        self.assertEqual("reference_unsupported", caught.exception.code)

    def test_step_pin_still_uses_action_metadata_not_workflow_reads(self):
        path = ".github/workflows/test.yml"
        old = f"jobs:\n  build:\n    steps:\n      - uses: {REPO}@{OLD}\n"
        self.set_workflow(path, old, old.replace(OLD, NEW))
        self.set_metadata(REPO, OLD, NEW)
        pairs, _ = self.resolve(
            self.graph_row(path, REPO, OLD, NEW), [self.workflow_patch(path)]
        )
        self.assertEqual([""], pairs[0][1]["action_paths"])


if __name__ == "__main__":
    unittest.main()

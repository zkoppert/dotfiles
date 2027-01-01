# Automate selected Dependabot updates
Notification-based discovery can miss dependency updates after someone clears the notification.
The scheduled runner scans configured repositories directly and reuses the existing version parser.

## Configure the scope
Create `~/.config/dependabot-automerge/config.yml` outside Git:

```yaml
# Keep disabled until the preview and activation receive approval.
enabled: false
organizations: [example-org]  # Include current and future repositories.
repositories: [another-owner/tools]  # Include this exact repository only.
exclude_repositories: []  # Exclusions override both inclusion lists.
```

Missing, invalid, or empty scope stops processing.
The optional `copilot_review` section asks Copilot to review updates. See [Request Copilot reviews](#request-copilot-reviews).

## Understand the decisions
- Stable patch, minor, and major upgrades use the same checks, without a coverage-setting threshold.
- At least one check must succeed, and all reported checks must pass or have a neutral or skipped conclusion.
- Pending, missing, or failed checks prevent approval.
- Human comments and reviews, unknown versions (except Docker digest refreshes under the Docker digest rule and commit-id Action titles, which the review judges), prereleases, and existing deferred auto-merge prevent action.
- Your manual comments and reviews also stop automation; only marked machine-generated activity is exempt.
- The existing dependency exclusion still applies.
- The runner requests a Dependabot rebase once for each head revision that needs one.
- Rebase recovery takes precedence over stale CI failures; passing checks remain mandatory before approval or merge.
- Failed checks on an older base trigger one Dependabot rebase, even when GitHub reports a clean merge state.
- A failure on the current base remains blocked. The runner does not repeat rebases to hide a persistent failure.
- Checks from a different revision cannot trigger recovery or approval.
- Approvals reference the evaluated commit; merge requests require that same commit.
- The runner requires a clean merge state after approval and never requests a branch-policy bypass.
- Only a successful merge response counts as a completed merge.

Passing checks cannot prove compatibility that the tests don't cover.
The runner doesn't close PRs, change release labels, or modify GitHub notifications or the todo repository.
It edits code only through the optional repair lane below, which is off by default.
Merge queues and unsupported merge policies remain exceptions; the runner doesn't bypass them.

## Request Copilot reviews
Add this section to the private configuration to turn the requests on:

```yaml
copilot_review:
  organizations: [example-org]  # Ask only for updates in these organizations.
  effort: balanced              # adaptive, lite, balanced, or max
```

Without the section, the job asks nobody and reads nothing about Copilot.
Unknown keys or values stop the run. An installed release from before this setting also stops on it.
GitHub's `balanced` value is its normal depth. GitHub has no value with the name `standard`.
GitHub's [published average](https://docs.github.com/en/copilot/concepts/agents/code-review) is about $1.50 for a `balanced` review and $0.25 for a `lite` review.
GitHub Actions minutes cost extra.
A request isn't an approval. Copilot's review never counts as a required approval.

### Who gets a request?
The job asks for each open, non-draft Dependabot PR in a listed organization, inside the scan scope.
Held updates get a request too.
No request goes out while a rebase is due or somebody asked Dependabot for one.
A rebase comment with no new commit after two hours no longer holds the request back.
Each commit gets one request, whatever the number of scans. A request that a person made counts too.
A new commit gets one new request.
Just before the request, the job reads the head again.

| GitHub shows | The job does |
| --- | --- |
| A Copilot review of the current commit | Sends nothing |
| A Copilot request after the last commit, with no later Copilot review | Sends nothing |
| Copilot's error message as the review of the current commit | Asks a second and last time |
| Answer 201 or 409 to a request | Records that it asked |
| Answer 403, 422, 429, or 503 | Applies the usual gates in the same scan and alerts once |
| A timeout or any other answer | Writes nothing more for a passing update in this scan; the next scan reads first |

The job reads the request from the PR timeline, because `requested_reviewers` omits a pending Copilot request.

### What must happen before a merge?
The job waits for Copilot's review of the current commit before it runs the source review, approves, or merges.
The wait ends two hours after the first request for that commit.
When nobody asked since the last push, it counts from the newest unanswered request before the push.
A Copilot review comment on that commit holds the update for you.
Resolving the comment doesn't restart the job. Merge the update yourself, or wait for a new commit.
The job checks again before it approves and before it merges.

### How does the request change CI?
Each Copilot review adds a check run to the commit.
In listed organizations, every CI read leaves out check runs of the workflow `dynamic/agents/copilot-pull-request-reviewer`.
A repository's own job with the same name still counts.
GitHub's own merge state still includes Copilot's check. A failed Copilot check can leave a merge for you.

### What does the report show?
Each decision records `copilot_review` with `reviewed`, `pending`, `asked`, `unavailable`, or `uncertain`.
A dry run records `would_ask` and sends nothing.
When Copilot is unavailable, one alert covers every affected update until a later request succeeds.

## Review dependency security
The approval gate compares dependency graph snapshots and resolves old and new stable versions to upstream GitHub commits.
When both graph entries omit a Python source URL, it checks version-specific PyPI metadata for both releases.
Both releases must identify the same GitHub source repository and match the requested package and exact version.
The collector accepts the `GitHub` source label and checks it against other declared source links.
Typeshed packages use the exact source commit from each release's metadata instead of nonexistent version tags.
Both commit links must use the canonical typeshed repository and match their displayed full commit identities.
For these packages the review covers only the `stubs/<folder>/` directory that the release names as its source. It compares verified immutable trees between the two commits, so changes elsewhere in typeshed are not collected. Both releases must name the same single directory. Any other `stubs/` path in the release text holds, even for the same directory. So does a path that only the PyPI page shows, for example through a character reference, a comment inside the word or a split link. The release text must be Markdown. The `METADATA.toml` of the directory (with a version) at both commits must say it publishes the package, by default name or `stub-distribution`. Every changed file in the folder is reviewed through its complete patch. The comparison's file list must show every changed path in the folder, at any size, each with a patch and matching the trees. An omitted file, an empty or malformed list, or an added or removed empty file holds. Conflicting or missing directory or metadata evidence requires manual review. Manual review also covers a folder with no changes, a symlink or submodule anywhere in the folder (changed or not), a mode change or an added or removed executable file. It also covers a binary file and any blob or patch over the limits.
Missing, conflicting, redirected, oversized, or unavailable metadata still prevents approval.
The collector reads up to ten upstream comparison pages, covering at most 1,000 commits.
Every page must retain the same source history and supply the expected number of unique commits.
Divergent history, missing pages, and a mismatched final commit still prevent approval.
The first page supplies the file inventory. Reaching GitHub's 300-file limit requires manual review, except for typeshed packages, which skip only that limit and check the list's rows inside their folder.
Consumer patches also come from an immutable base/head comparison, not the live PR-files endpoint.
Immutable Git trees supply file modes. Mode changes, symlinks, submodules, and incomplete tree data require manual review.
It checks reviewed, unreviewed, and malware advisories for each target version, independently of CI.
[GitHub's advisory database](https://github.com/advisories) can lag behind the publisher, so it also reads the [published advisories](https://docs.github.com/en/rest/security-advisories/repository-advisories) of the dependency's source repository. See [Advisories from the source repository](#advisories-from-the-source-repository).
A tool-free Copilot reviewer examines the consuming PR patches and upstream code patches before approval.
It also receives selected consumer configuration, workflow files, and CI results for the evaluated revision.
The collector verifies each configuration file against its immutable Git blob identity.
Configuration context has a separate 600 KB limit.
The reviewer checks it twice: as the sum of selected file sizes, and as the complete JSON context.
The existing source-patch limit remains unchanged.
The reviewer checks that limit against the head's file tree after the advisory lookups and before it compares upstream source, so an oversized configuration holds without downloading upstream files.
The selected configuration is not a complete usage inventory.
Compatibility findings must identify a changed contract and a reachable consumer failure.
Patch breadth, expected diagnostic fixes, and hypothetical uses alone do not establish a breaking change.
Passing CI can support compatibility analysis, but it never overrides security findings or incomplete source evidence.
The context and policy enter the review hash, so earlier verdicts cannot authorize different evidence.
Approval and merge each recheck the normalized CI snapshot against the reviewed evidence.
That same snapshot must satisfy the CI gate. A separate passing observation cannot authorize a write.
A changed snapshot waits for another review, even when aggregate CI eligibility still passes.
All model tools, including shell, file, and network tools, are disabled through an explicit nonmatching catalog selector.
An empty `--available-tools=` restores this CLI's default catalog and must not replace the nonmatching selector.
The reviewer uses temporary configuration directories and an explicit environment allowlist, without approval-token environment variables.

Missing source links, new or removed packages, unresolved tags, divergent histories, incomplete patches, and oversized changes require manual review.
An upstream file can lack a patch only if it was renamed with the same content and mode at both commits. The review lists the old and new paths of each such file. This applies to updates other than Actions and typeshed stubs, which compare immutable trees.
Every consumer file must have matching dependency evidence. Mixed or partially mapped updates require manual review.
Exact dependency replacements in `pyproject.toml` can use the adjacent `uv.lock` graph entries.
A `package.json` edit can use the adjacent `package-lock.json` under the [npm match rule](#npm-manifest-edits).
Commit-pinned Actions use immutable workflow text and real step locations, including Action subdirectories.
The collector reconstructs the new workflow from permitted reference edits; other workflow changes still require manual review.
Version comments are verified tag hints. References without comments need a unique stable version from bounded canonical-repository tag lookup.
Tag lookups verify only candidates for the evaluated commits, not every unrelated annotated tag.
Every supplied graph row must match its own workflow evidence. Conflicts and target vulnerability flags still prevent approval.
Missing graph rows can use verified workflow-derived identities, but their vulnerability state stays unknown until fresh advisory queries succeed.
Repeated references share upstream collection while retaining their workflow and subpath coverage.
Both Action metadata paths and declared Node entrypoints are checked against immutable source.
Entrypoint presence uses verified regular-file tree entries, without fetching unchanged bundles merely to prove that they exist.
Every changed implementation file still requires complete verified source evidence.
Opaque Docker execution and unsupported nested execution remain explicit manual-review holds.

For Actions, the collector derives changed paths from verified immutable Git trees and reconciles them with the comparison inventory.
It verifies blob identity and byte lengths, then checks that supplied or recovered patches rebuild the exact target bytes.
This preserves CRLF, Unicode separators, and missing final newlines without executing dependency code.
Truncated trees, missing objects, unaccounted paths, mode changes, symlinks, submodules, and binary changes still prevent approval.
Each Action collection permits at most 400 uncached evidence requests and 200 changed references, with finite tree, object, byte and diff-work budgets. A blob above 4 MB or complete patches above 100 KB require manual review.
Automatic large-change review is not enabled. A checksum, filename or generated-file label never substitutes for source review.

The one exception is the Docker digest rule, which has no source to review because the dependency graph shows no change.
A PR qualifies only when its title has one of Dependabot's two digest-refresh shapes and every changed file is a modified `Dockerfile` with a complete patch.
The title names an image with no registry or namespace. Both sides keep the same tag (`Bump python from 3.15.2-slim to 3.15.2-slim`), or both give the start of a digest in backticks (`` chore(deps): bump python from `65a65fc` to `08a4c22` ``). A conventional-commit prefix is optional.
The title must describe every patch: the same image, and the same tag or digests that start with the title's ids.
Each patch must replace exactly one `FROM image:tag@sha256:...` line with the same line and a different digest.
Docker Hub's official library must serve the image, the tag must be a stable release, and the new digest must equal the registry's digest for that tag.
The registry answer is checked against the hash of the manifest bytes it returns.
CI must pass on the exact head and still match at approval and merge. Anything missing or ambiguous keeps the manual hold.
Stable tag-referenced Action updates and other package ecosystems (except typeshed stub packages) retain their existing version-based collection path.
The commit-pin recovery lane does not interpret mutable major aliases as verified SHA replacements.
The review reads job-level reusable-workflow pins (`jobs.<id>.uses` at a 40-character SHA) like step pins.
It reads the called workflow at both commits from immutable source. Every nested `uses:` must be SHA-pinned. A nested Action whose pin moved is reviewed as its own update, with stable-tag identity, metadata checks and its upstream diff, and its vulnerability state stays unknown until the advisory queries succeed. Nested pins are paired by job, Action and position among that Action's uses in the job, so a plain job reorder or an inserted `run:` step adds no hold, and each moved pin is reviewed as its own update. A pin moved to an older commit, such as one side of a swap between jobs, still holds because its upstream comparison is not ahead. Added, removed, relocated or replaced nested uses (including a renamed job, an Action moved to another job or a changed count), non-string job ids, and moved nested reusable workflows, need manual review. Each moved nested occurrence counts toward the 200-reference limit. The 100 KB complete-change cap still applies to the whole evidence.
Edits to the caller's `secrets:` block or other workflow fields still need manual review.
A Dependabot title that names only commit ids (`build(deps): bump owner/repo from <40-character id> to <40-character id>`, or short ids in backticks) reaches the review without a semver check. The review still holds it unless both pinned commits are the targets of stable `vX.Y.Z` tags. The prerelease check still applies to the title and body, with only the title's own ids masked: a body echo of a title id is masked only when it is followed by whitespace, the end of the text, or closing punctuation then either, so a joined suffix such as `+build`, `~1` or `.dev1` keeps it a version. Short ids may be bare or in backticks. A commit-id title, including a numeric-version or slash-named lookalike, is an actionable hold before the review, with no rebase request and no repair attempt, while its branch is behind, conflicted or failing. This is the exception to the rebase rules above. The stable-tag check therefore comes before any write. The review evidence must hold a direct Action pair for the named repository whose commits start with the title's ids.
The graph supplies dependency mappings; the model cross-checks the full covered manifest patch against that list.
This is not an independent deterministic parser for every manifest format.
Findings, invalid model responses, and reviewer failures also prevent approval.
Code verdicts use an evidence-bound cache; advisory queries still run before cached verdicts can authorize approval.
Cache directories and entries must belong to the current user and must not permit group or public writes.
On macOS, extended ACLs on cache directories or entries require manual repair before reuse.
Dry runs can query APIs, invoke Copilot, and populate this local cache, but cannot approve or merge.
Their API transport rejects write methods before invoking the GitHub CLI.
All GitHub GET subprocesses, in previews and normal runs, have an 8 MB combined output limit.
Exceeding it stops collection and kills the owned process group.
Oversized read responses do not retry.

The review adds evidence, not a security guarantee.
It doesn't verify published package archives, signatures, or package-to-source provenance.
It checks the PR author, but it doesn't verify who pushed each commit or validate commit signatures.
The base branch can advance after revalidation. GitHub's configured branch rules decide whether that requires new checks.
Source patches and selected consumer configuration enter the authenticated Copilot service.
A repository with large workflows can send up to 600 KB of private configuration to the service in each review.
Private JSON reports omit raw evidence payloads but retain reviewer summaries and findings verbatim.
Reviewer text can quote source or configuration, so the private report is not a redacted document.
Help gists use fixed reason summaries, not reviewer text or raw evidence.
Don't publish private reports or Copilot session logs.
The GitHub API adapter pins `gh-axi@0.1.35` through Central Feed Services (CFS).
Run `bin/triage-dependabot --prepare-runtime` once in each fixed release before activation.
Preparation installs Python dependencies and the GitHub CLI into the ignored `.dependabot-runtime` directory through CFS.
Scheduled runs use those installed executables without package resolution or CFS authentication.
A missing runtime stops the worker and requests help. Preparation does not approve or merge updates.
The standalone alert helper retains CFS-based CLI resolution when no prepared CLI exists.

## Repair failed CI (optional)
Some updates hold because the new dependency version breaks a test or a call site.
The optional repair lane can fix that kind of failure, including a production compatibility change.
Every repair goes through the strict change workflow: plan review, code review, tests, demo, and PR-description review.
It never approves or merges the repaired commit in the same scan.
The repaired commit must get its own passing CI and a fresh full security review on a later scan.

The lane is off by default. Add a `repair` section to the private configuration to opt in:

```yaml
repair:
  enabled: false        # Set true only after a reviewed dry run.
  max_per_scan: 1       # Repairs that start in one scan (1-3). Each PR gets one attempt.
  repositories:         # Only these repositories are eligible; each must be in scope.
    example-org/tools:
      machine: basicLinux32gb
      # Required. An operator-owned local clone. Publication leases a Treehouse slot from it.
      checkout: /Users/example/repos/tools
      # Trusted, operator-built image. The digest pin is required. Without
      # `packages`, it must already contain the updated dependency.
      image: ghcr.io/example-org/ci-python@sha256:<64 hex characters>
      # Required (1-8). Runs offline against read-only source. Cover tests, lint, type checks, and build.
      commands:
        - python -m pytest -p no:cacheprovider
        - python -m ruff check --no-cache .
      # Required. {tests} becomes the new regression test files and {report} the JUnit XML path.
      regression: python -m pytest -p no:cacheprovider --junitxml={report} {tests}
      # Optional. Supplies the updated Python packages as an offline bundle.
      packages:
        format: pip-requirements-hashes
        lock: requirements.txt   # Hash-pinned lock at the PR head.
        python: "3.13"           # The image's Python version.
```

Validation never uses the network.
Without `packages`, build and push the image yourself, then update its digest when Dependabot proposes a new version.
The lane has no `setup` or `devcontainer_path` settings, and it rejects them.

### Supply updated Python packages (optional)
Rebuilding the image for every update is slow. With `packages`, the image needs only Python, pip, and the test tools.
The lane then gives every container the exact upgraded packages from the PR's lock, without network access.

The lock must be a complete, hash-pinned pip requirements file:

```text
demo-lib==2.0 \
    --hash=sha256:<64 hex characters>
helper==1.0 \
    --hash=sha256:<64 hex characters>
```

1. The lane reads the lock at the exact PR head. Every line must be `name==version` with at least one `--hash=sha256:`.
   It rejects options such as `--index-url`, URLs, `@` references, paths, extras, environment markers, and duplicates.
   The lane makes no attempt and downloads nothing for a lock that it rejects.
2. After the execution gate allows the update, every dependency in the evidence must be a pip package that the lock pins at its new version.
3. The worker runs `gh cfs -- pip download` against the fixed GitHub Central Feed Services (CFS) Python feed.
   It uses `--only-binary=:all:`, `--no-deps`, `--require-hashes`, and the `any` platform. It never installs, builds, or imports a package.
   pip gets a minimal environment with no GitHub token and no pip configuration. The lock file itself never reaches pip; the lane writes a sanitized copy.
4. The worker inspects each wheel without extracting it. The file must be a pure `py3-none-any` or `py2.py3-none-any` wheel.
   The name, version, SHA-256, `WHEEL` tags, `Root-Is-Purelib`, and `METADATA` must match the lock, and every member path must be safe.
5. The bundle manifest records the lock blob, Python version, feed, every wheel hash and size, and the install command. Its SHA-256 digest binds the attempt.
   The plan and code reviewers see the manifest. The bundle reaches the Codespace as data, and the supervisor checks every file hash there before use.
6. Every container mounts the bundle read-only, installs it with `pip install --no-index --require-hashes` into its own temporary directory, and checks each version.
   This happens in the baseline, check, regression, and probe phases, and again in the `pr-marker run-tests` session. A failed install exits with status 125, which can never pass as the probe's expected failure.
   Commands must use the image's `python3` without `-I` or `-E`, because the bundle reaches them through `PYTHONPATH`.

Limits: 200 requirements, 16 MiB for each wheel, 32 MiB for the bundle, and a 600-second download.
Each wheel can have 5,000 archive members and 512 MiB of unpacked content.
The worker needs `gh` with the CFS extension and an authenticated Azure CLI session, plus `/opt/homebrew/bin/pip` or another `pip` on the fixed tool path.
A missing tool, an unavailable feed, or a missing wheel holds with `packages_unavailable`. A hash mismatch holds with `packages_rejected`.
An update that isn't in the lock, or a lock that's absent, holds with `packages_unsupported`. A failed offline install holds with `packages_failed`.
Remove the `packages` key to roll back to the image-only mode.

### Supply packages from a uv lock (optional)
Projects that lock with uv can use `format: uv-lock`. The lane lets uv itself project the lock, so it never guesses marker or group rules.
Name the exact Linux target of the validation image, because the wheels are chosen for that target and not for the worker's Mac:

```yaml
      packages:
        format: uv-lock
        lock: uv.lock          # pyproject.toml must sit in the same directory.
        python: "3.13.18"      # The image's full Python version.
        machine: x86_64        # x86_64 or aarch64, matching the Codespace architecture.
        glibc: "2.41"          # The image's glibc version.
        groups: [dev]          # Dependency groups that the commands need. Use [] for none.
```

Read the target from the image itself: `docker run --rm --network none --entrypoint python3 IMAGE -c "import platform; print(platform.python_version(), platform.machine(), platform.libc_ver())"`.

1. The lane reads `uv.lock` and `pyproject.toml` at the exact PR head. Before uv runs, it rejects a project with `build-system`, any `tool.uv` table, dynamic metadata, or an undeclared group.
   The lock must have one virtual project root, and every other package must come from the PyPI registry. Git, URL, path, directory, and editable sources, other indexes, workspace manifests, and lock options hold.
2. The worker copies only those two files into a fresh private directory. It runs `uv export --locked --offline --no-config --no-python-downloads --format pylock.toml --no-default-groups` with the configured groups.
   uv gets an empty environment with no network, no configuration, and no credentials, and runs no build. A lock that doesn't match the project holds. The lock must not change.
3. The lane evaluates each exported marker against the configured target, with every marker value fixed. Markers on the kernel release, kernel version, or extras hold, and two entries for one package hold.
4. For each selected package, the lane chooses the most specific wheel whose tags the target supports. The tag list matches the pinned image's `sys_tags()` for that Python, architecture, and glibc.
   The wheel needs a SHA-256 and a size, a `files.pythonhosted.org` URL, and a name and version that match the entry. A package with only a source distribution holds with `packages_unsupported`.
5. The worker downloads each chosen wheel through `gh cfs -- pip download` with `--no-deps`, `--require-hashes`, and only that wheel's own ABI and platform. It then checks the exact file name, size, hash, and `WHEEL` tags.
6. The manifest also binds the project blob, the lock blob, the groups, the full target, the uv version, the export digest, and every chosen file.
   After the offline install and before any command, each container checks its Python version, architecture, and glibc against the target.
   It also checks that the image supports a tag of every wheel and that its own markers select the same packages. A mismatch exits with status 125.

Limits: 32 MiB for each wheel, 96 MiB for the bundle, a 120-second export, and a 900-second download.
Each wheel can have 20,000 archive members and 512 MiB of unpacked content.
The lane uses `/opt/homebrew/bin/uv` or another `uv` on the fixed tool path, and the `packaging` library from the job's runtime. Without them it holds with `packages_unavailable`.
The lane also blocks repairs that edit `pyproject.toml` or the lock.

### When does a PR enter the lane?
A PR enters the lane only when the runner would otherwise hold it with `CI checks failing`.
All earlier gates still apply first: identity, scope, human activity, prereleases, and the stale-base rebase.
Pending, absent, or inconsistent checks don't enter the lane.
The lane then requires all of these:
- Each failed check is a completed GitHub Actions job on the current head. No more than three jobs fail.
- The PR head branch is in the target repository, not a fork.
- Every commit status passed, and every other check passed or was neutral or skipped.
- Every commit on the branch is from Dependabot.
- The repository has no `.no-mistakes.yaml` file and no local native pipeline gate. Native pipelines keep custody, so the lane holds.
- The PR has never had a repair attempt. The lane makes at most one attempt for each PR.
- The operator checkout's `origin` has exactly one fetch URL and one push URL, both for the target repository.
- The operator checkout has no repository-local hooks, filters, or includes.
- The base branch defines no dev container (`.devcontainer.json` or `.devcontainer/**/devcontainer.json`).

The last two checks run before the lane spends the attempt, so a configuration problem holds without using it.

The lane records the repository quality profile but doesn't relax anything for it.
A `relaxed`, `standard`, missing, or unknown profile gets the same strict gates.

### How does a repair work?
1. The lane takes an owner-only lock for the PR and records the attempt before any model, cloud, or write work.
   Two workers with different report paths share the same lock and the same attempt record.
2. It saves the failed jobs (check-run ID, name, suite, and workflow file path) and the full expected CI inventory.
   The inventory binds each check run to its name, app, and workflow file path, and each status context to the account that created it.
3. A tool-free **execution gate** reviews the complete dependency evidence: upstream patches, consumer patches, and fresh advisories.
   It decides only whether the update may run in a disposable container. Its verdict word is `execute`, and it uses its own policy and cache namespace.
   It can't serve as a merge approval. Incomplete evidence or any decision other than `execute` holds.
4. It collects failed-step log tails, limited to 20,000 characters for each job, and up to eight source files that the logs name.
5. A tool-free author model proposes complete file contents. It gets no credentials, tools, or repository access.
6. Deterministic rules check the proposal:
   - Production edits must change supplied files with a supported source extension.
   - The proposal must add at least one new test file with a name that a test runner discovers, in an existing directory.
   - Existing test files, including `tests.py`, can't change.
   - Hidden paths, build and CI files, manifests, lockfiles, test helpers such as `conftest.py`, and configuration files are rejected.
   - New lines can't skip tests or suppress checks.
7. Three fresh, tool-free reviewers on distinct non-Gemini models review the plan: the cause, the regression test, the validation commands, and unchanged safeguards.
   The author model isn't one of them. A failure or disagreement holds.
8. A new Codespace starts from the base branch, not from the PR, with `--default-permissions`.
   Before the lane relies on it, `gh codespace view` must report the target repository, no prebuild, and an empty dev container path.
   The base branch tip must also be unchanged since the pre-attempt check.
   The lane copies the release's own `bin/pr-marker`, `scripts/repo_guards.py`, test-quality checker, and demo scaffold into a separate directory. It never runs a candidate copy of them.
9. A trusted supervisor script fetches the exact head and builds the candidate tree from the reviewed edits. It runs each phase in a disposable Docker container.
   Containers use `--read-only`, `--cap-drop ALL`, `no-new-privileges`, a nobody user, and `--pull never` after one pull of the pinned image.
   They get no Codespace environment, home directory, Git credentials, or Docker socket.
   Every container runs with `--network none` and a read-only `/src`.
   - Each configured command first runs on the original head plus only the production edits. All must pass there, so a new test file can't hide a failure by patching code at import time.
   - Each command then runs on the full candidate, and the regression command runs on it with a writable `/report`.
   - A probe runs the regression command against the original head plus only the new tests. It must exit with a status from 1 to 124.
   - The release's own JUnit judge reads both reports outside the container. The same testcases must all pass on the candidate. On the probe, at least one must fail and none may error or skip.
     A probe failure that names an import, name, syntax, or collection error doesn't count, because it doesn't show that the test exercised the production change.
   - Reviewers and holds see the bounded regression output, with the judgement last.
   - After each phase the supervisor hashes the exported source again. Any change holds with `candidate_changed`.
10. Only after the checks pass does the supervisor create the commit. It has the authenticated account as author and committer, an attempt marker, and a `Signed-off-by` trailer.
    The supervisor checks the commit out on a new local branch and runs the real test-quality checker against the original head.
11. Three fresh code reviewers judge the committed diff with the test-quality result. Three more judge whether the unchanged PR title and description stay accurate.
    The lane never rewrites the description. An inaccurate description holds.
12. The supervisor writes the five strict markers with the real `pr-marker` tool:
    - `plan` and `code-review` hold the review syntheses. The code review is pinned to the candidate commit.
    - `tests` comes from `pr-marker run-tests`, which runs test-quality and the same container checks again on the committed candidate.
    - `demo` is a non-visual `N/A` marker from the real demo scaffold. The alternative aid is the captured original-versus-fixed regression output.
    - `pr-review` binds the reviewed title and description hash.
    Then `scaffold.py check` and `pr-marker check` must pass. The candidate must stay clean with the exact commit and tree after every gate.
13. The lane deletes the Codespace and parses only a complete gate sequence with a successful SSH exit status.
14. The lane leases a Treehouse slot from the operator checkout, rebuilds the same commit locally, and requires the same SHA and tree.
15. The lane fetches the PR again. The head, base, open state, description, failed jobs, expected CI inventory, custody, and human-activity checks must not change.
    It checks the push destination again before it saves the intent and again in the lease just before the push.
16. The lane saves a durable `publishing` intent. Then it runs one `git push` from the lease with `--force-with-lease=<branch>:<original head>`.
    The commit's only parent is the original head, so the push is a fast-forward. The lease makes the server reject it if the branch moved.
    The operator's global pre-push hooks run with the real destination and candidate SHA. The lane never retries the push.
    A lost or failed result leaves the intent, and a later scan resolves it from the branch head.

The receipt binds the candidate commit, tree, base, original head, changed blobs, reviewers, review hashes, gate markers, checks, and dependency evidence hash.
On later scans, the runner trusts a receipt only when GitHub's head commit matches it.
The tree must be the same, and the original head must be the only parent.
The security review then collects the complete original dependency evidence and fresh advisories.
It also derives the original-to-repaired file changes from immutable Git trees.
Those changes must equal the receipt's blobs exactly. Only then can the repaired files enter the full security review.
The receipt isn't a security verdict. Ordinary PRs, forged receipts, and stale receipts get no exemption.

### When can a repaired head merge?
The repaired head waits until every check name, app, and status context from the original inventory passes on the new head.
An early green check from another workflow doesn't count. A check with the same name from a different workflow file or app doesn't count either.
The runner checks the inventory and native pipeline custody again before approval and before merge.
If the repository gained a native pipeline, the repaired head holds.
A preview reports the next gate without calling models or priming the review cache.
If repair is later turned off or the repository leaves the repair list, the repaired head holds for manual review.
A repaired branch that falls behind its base holds for a manual rebase, because a Dependabot rebase would discard the repair.

### What makes the lane hold?
Unsupported CI, custody problems, native pipeline conflicts, and missing evidence hold the PR.
An execution-gate hold, an author decline, an edit-policy violation, and any reviewer hold also hold it.
So do a failed check, an unproven regression test, a test-quality failure, a missing marker, and a PR change.
Repository-level hooks, a different checkout origin, an unavailable Treehouse, or a rebuilt commit that differs hold before the push.
Help alerts use fixed text. Model output and logs stay in the private local report and repair records under `~/Library/Application Support/dependabot-automerge/repairs`.
A Codespace that can't be deleted stays in the record as `leftover`. Later non-preview scans try again to delete only that exact Codespace and report a failure without the repository name.
If a create response is lost and no Codespace with the recorded display name is listed, the record stays `unconfirmed`. It becomes `absent` only after three empty listings.
A failed delete followed by an empty listing counts as deleted.
A Treehouse lease that can't be returned stays as `leftover` too. Later scans return only that exact lease, without `--force`.

### Limitations
- Repositories with a native pipeline always hold. The lane doesn't produce native pipeline proof.
- The strict gates use real tools and three-model reviews, but the lane doesn't claim formal strict-profile compliance.
  No person reviews a repaired head before it merges. A later scan approves and merges it after the expected CI passes and the fresh full security review allows it.
- Without `packages`, the image must already contain the updated dependency. Without the dependency, the checks or the JUnit judge hold.
- The pip requirements route supports only pure universal wheels without markers or extras. The uv route supports PyPI wheels for one Linux glibc target. Poetry, other ecosystems, musl, Windows, macOS, extras, and source distributions hold.
  The lane doesn't confirm that a particular pilot repository uses a supported format.
- The uv route trusts the worker's `uv` executable, which isn't pinned. The manifest records its version. Configured commands must not call uv, because the bundle reaches them only through `PYTHONPATH`.
- The configured `machine` must match the Codespace's architecture. A mismatch fails the in-image check and holds with `packages_failed`.
- CFS availability was confirmed for one native Linux wheel. A wheel missing from CFS holds with `packages_unavailable`.
- Wheel bytes are verified against the lock hashes in the reviewed PR, not rebuilt from upstream source. The execution gate still reviews the upstream source changes.
- `gh cfs` uses the worker's Azure CLI session, which can do more than download. The lane passes no GitHub token, but it can't narrow that session.
- The worker's `pip` and `gh` executables are trusted and aren't pinned. The download size limit is checked while pip runs, so a download can briefly exceed it.
- A genuine `ImportError` caused by the update holds too, because the judge can't tell it from a test that never reached the production code.
- The lane can't run the regression against the pre-update dependency offline. Reviewers see only the original-versus-fixed output on the updated dependency.
- The default Codespace image, your Codespaces dotfiles setting, and the login profile that `bash -l` reads remain trusted. The lane doesn't verify them.
- The empty `devcontainerPath` and the status `creator.id` contracts come from documentation, not a live check. Verify both before activation.
- The default Codespace image must provide Docker and Python 3. Without them the lane holds.
- Checks must work with a read-only source directory and no network.
- Only one repair attempt is made for each PR. Action updates, deleted files, generated code, and failures outside Actions jobs aren't supported.
- Repository-local hooks, `core.hooksPath`, filters, or includes in the operator checkout hold publication. Only global hooks are supported.
- A required check that never reports again on the repaired head keeps the PR waiting.
- Rulesets that require signed commits reject the push, and the PR holds.
- The local rebuild must produce the same commit SHA as the Codespace. A different Git configuration that changes the commit holds safely.
- No live trial has used the package bundle. Local tests download from a synthetic feed and install offline in the pinned test image, including a native wheel chosen from a uv lock.
- One supervised synthetic trial in a default-image Codespace created, reached, and deleted its Codespace. It fetched a head that isn't on the default branch and built the candidate tree. That trial used the earlier networked setup route, which the lane no longer has. The offline gates, the bootstrap checks, and Treehouse publication aren't proven live.

### Activate and roll back
1. Install a release with `scripts/install_dependabot_release.py`. The release holds the lane's modules and every file in `TOOLS` in `scripts/dependabot_strict.py`.
   If one of those files is missing, the lane holds with `strict_unavailable`.
2. Grant the Codespace scope with `gh auth refresh -s codespace` for the account that runs the job.
3. Make sure `treehouse` is on the job's `PATH`. The `checkout` clone must have no repository-local hooks, and `origin` must fetch from and push to only the target repository.
4. Build the digest-pinned validation image. Install every dependency, or only Python, pip, and the test tools when you use `packages`.
   For `packages`, confirm that `gh cfs -- /opt/homebrew/bin/pip --version` works for the job's account. For `uv-lock`, also confirm `/opt/homebrew/bin/uv --version`, and set `python`, `machine`, and `glibc` from the image. Confirm that `gh codespace view --json devcontainerPath,prebuild,repository` reports an empty dev container path for a default Codespace in that repository.
5. Add the `repair` section with `enabled: false`, then run `bin/triage-dependabot --dry-run`.
6. With repair enabled, a dry run reports eligible PRs as `repair.eligible`. It doesn't call models, create Codespaces, write to GitHub, or spend attempts.
7. After approval, set `repair.enabled: true` for one repository.
8. Set `repair.enabled: false` to roll back. Repaired heads then hold for manual review.

## npm manifest edits
The graph names only the lock file for most npm updates, so the job checks the `package.json` edit against it.
It reads both files at the consumer's merge base and evaluated head, and it accepts the edit only when all of these are true:

- The graph changes one npm package, from one old version to one new version.
- Every changed line in `package.json` replaces only that version. The range operator (none, `^` or `~`) doesn't change.
- The edit is in `dependencies`, `devDependencies`, `optionalDependencies` or `peerDependencies`, and the lock's root entry carries the same ranges.
- The lock uses `lockfileVersion` 3. The `node_modules/<name>` entry moves from the old version to the new one.
- The entry's tarball address keeps the same registry, and it names that package and version.
- The entry has a `sha512` integrity value at both commits, and the value changes.
- Every other field in both files is the same, in the same order.

Anything else holds the update. Examples are a second changed package, a duplicate key, an alias, a git source, a rename or an unreadable file.
So does a new version that changes its own `engines`, `bin` or dependencies in the lock.
The rule doesn't compare the integrity value with the registry. `npm ci` checks the downloaded tarball against it.
An accepted edit still needs the advisory checks, the tool-free review and the 100 KB limit.

## Advisories from the source repository
The job holds an update when the source repository publishes an advisory that covers the target version, even when GitHub's database has no entry. It does this for Actions, Python and npm updates. Docker digest refreshes have no source lookup.

A row applies when it names the dependency:

- **Actions:** the Action's repository, or a path inside it. The URL form `https://github.com/owner/name` counts as `owner/name`. The short repository name counts when the ecosystem is `actions`, `other` or empty.
- **Python and npm:** the package name or source repository name, with the matching, `other` or empty ecosystem.

The job holds when the publisher's range, or the range in GitHub's reviewed entry for the same advisory, covers the target. One exception covers a wrongly written range. When the publisher's range includes its own fixed version, the job uses GitHub's range instead. GitHub's entry must be reviewed, not withdrawn, have the same ID, ecosystem and package, and name the same fixed version.

It reads limits joined by commas or `and` as all, and `or` alternatives or a comma list of complete versions as any. A bound with `<=` or `>` needs a complete version, because npm reads `<= 1.2` and `> 1.2` differently from `<= 1.2.0` and `> 1.2.0`. It can't read anything else, so it holds. `REVIEWED_READINGS` in `scripts/dependency_advisories.py` holds the one range a person read for it. Each reading is tied to the publisher's exact text, so an edit ends it.

A failed read, a full page of 100 advisories or a malformed advisory also holds. The job runs both lookups in every review, before a cached verdict can approve. It runs them again just before it approves and just before it merges. An advisory that appears in between leaves the job's earlier approval on the PR, but the job doesn't merge.

An Action's advisory that another repository publishes isn't found.

## Recover failed lookups
A failed API command or timeout gets up to three attempts for `GET` requests only.
The adapter waits one second before the second attempt and two seconds before the third.
Each attempt has a 90-second timeout, so one lookup can take about 273 seconds before process cleanup overhead.
Timeout cleanup kills the command's process group so descendants cannot keep output pipes open indefinitely.
The bounded retry policy also covers persistent access failures.
Successful commands with invalid or truncated responses still stop processing without a retry.
Write requests never retry, including approval, merge, rebase, and gist publication requests.
A lost write response can leave the action completed on GitHub, so a retry could repeat that action.

Exhausted requests retain attempt numbers, exit codes or timeouts, and both output streams in private diagnostics.
Help gists show fixed review-stage explanations for unsupported references, conflicting graph evidence, missing source and oversized changes.
Reviewer failures and target advisory flags have separate explanations. Raw command output and source stay in private diagnostics.
Legacy reports still use safe fixed explanations. Typed holds use their fixed reason code for alert identity, not variable private diagnostics.
Activation can produce one changed-reason alert for an existing hold. Later diagnostic changes alone stay silent.

## Receive help alerts
Normal runs send one clickable summary when new or changed holds or worker errors need attention.
Every actionable alert opens a secret GitHub gist with blocked updates, concise reasons, next steps, and validated PR links.
Secret gists are unlisted, not access-restricted. Anyone with the URL can read them.
Reports include affected repository names, PR numbers, and links, including private repositories.
The handler reuses one managed gist for each report path, so older notifications open the last published alert.
The gist shows its report time; it isn't a live view of GitHub.
GitHub retains earlier gist revisions. Anyone with the URL can read those revisions, including superseded references.
Private JSON snapshots still retain the original details after later scans replace the latest report.
The full repository scope, raw logs, review findings, and source patches stay local.
Startup failure reports withhold PR references until a scan confirms the current scope.
Unconfirmed holds stay queued locally and aren't acknowledged as delivered.
Unchanged issues stay silent. A new revision, changed reason, or recurring issue after resolution can alert again.
A recurring hold waits two hours again. A new revision or changed reason doesn't restart a running timer.
Pending CI, mergeability calculations, and rebase waits don't start an alert.
A held update keeps its timer through a wait on the same commit, so it can alert then.
Disabled configuration and overlapping worker invocations stay silent after startup.
A separate helper reports bootstrap failures before the worker starts; this helper needs no third-party Python packages.
Dry-run and help requests suppress bootstrap alerts too.

Alert history lives beside the report in `dependabot-automerge.alerts.json`.
The managed gist identity lives in the private `dependabot-automerge.gist.json` file beside that history.
The publisher checks ownership, secret visibility, and full content after each write.
It recovers an ambiguous creation response through the saved unique marker before creating another gist.
Generated Markdown must pass the local `validate-style` skill before publication.
Failed uploads and notification attempts remain eligible for retry, and the report records delivery errors.
If publication or storage fails, a diagnostic notification has no file-opening action, so it doesn't launch a JSON editor.
History-storage failures also request help; warnings can repeat until that storage works again.
Undelivered worker errors survive later successful scans until the notifier accepts delivery.
Undelivered holds remain queued through waits on the same revision; a newer revision or confirmed resolution clears them.
Earlier versions classified an existing rebase request as a hold.
A later wait or rebase on the same revision clears that legacy hold and its alert history.
Other unresolved holds remain queued, even when the wait reason changes.
The wrapper also reports unexpected worker exits when no failure report reached disk.
If report storage fails, a generic private notification points to the diagnostic log without recording durable delivery.
Receipt-directory failures use the same fallback, and helper-startup failures try another available Python interpreter.
During an outage, each failure kind sends one fallback alert until the outage record clears.
`dependabot-automerge.outage.json` beside the report records the kinds that already sent one.
While a GitHub-unreachable fallback alert is out, the handler skips the help-gist publish.
It skips only runs that still see network errors and return no decisions.
After a clean scan, the handler first tries any gist alert that is still pending.
It tries the recovery line only when that run has no errors.
A failed gist publish or alert delivery counts as an error.
The record clears only after the recovery line is delivered.
Otherwise the handler keeps the record and tries again on a later clean scan.
A failed recovery send also logs a warning.
The notifier uses the native Homebrew executable when available, rather than a potentially incompatible Ruby shim.
Dry runs never send alerts. macOS notification settings and Focus mode still control presentation.

### How long does a held update wait?
Someone often merges a held update soon after it opens, so a new hold doesn't alert at once.
The handler alerts when a scan still holds the update two hours after the first scan that held it.
It measures between scan start times and allows five minutes of early start.
In hourly runs, the first scan and the next one stay quiet, and the third one alerts.
Time counts through sleep, so the first scan after a long sleep can alert.

Each pull request has one timer. A new commit or a changed reason doesn't restart it.
A scan that decides wait or rebase on the same commit keeps the hold, so the timer runs on.
That scan can send the alert when the two hours are over.
The timer clears when the update stops being held, for example after a merge or a close.
A new commit that is still waiting for CI isn't held, so it also clears the timer.
A scan that can't read the pull request keeps the timer.
The gist and the alert count leave out updates that are still in the wait.
Scan errors, startup failures, outage notices and recovery lines don't wait.

The timers live beside the report in `dependabot-automerge.timers.json`.
They stay out of the alerts file.
A separate GitHub notification monitor reads a key in that file as a delivered note.
The handler alerts at once when it can't read the timer file or the scan start time.
It also alerts at once when the previous report held an update that has no timer.
This covers the first scan after installation. The latest report lists waiting updates in `waiting_updates`.

### Route alerts through job-alert
When `~/.local/bin/job-alert` is installed and executable, each alert goes through that local router.
This repository doesn't install the router.
The router uses the route for the `triage-dependabot` job: Mac banners, an inbox, or both.
A job without a route stays in mac mode.
In mac mode, the router runs the same `terminal-notifier` call that the handler builds.
Without an executable router, the handler runs that notifier call directly.
When an executable router can't start, for example because `python3` is missing, the handler logs a warning and does the same.
The alert is then one Mac banner, whatever the route.
The handler builds the notifier call first, so every route needs `terminal-notifier` installed.
Any other failed router call counts as a failed delivery, because the router may already have shown or queued the alert.
The handler doesn't make a second, direct notifier call for it.
Exit 126 or 127 can mean either case, so the handler then runs `job-alert --help`, which sends nothing, to see whether the router starts.
A failed delivery stays eligible for retry while the problem still applies.
A routed gist alert passes its secret gist link to the router, and an inbox note carries that link.
The recovery line goes as a `recovered` alert. Every other alert goes as an `action` alert.
Each send uses a fresh request id, because the inbox drops a later send that reuses an id.
A retry after the router already queued an alert, through a timeout or a router error, can show it twice.
A routed send can take up to 90 seconds, because the router can call the inbox and the notifier in turn.

## Count the job's results
`scripts/dependabot_results.py` prints how many updates the hourly job merged, and why it held the rest.
It reads the job log, the installation backups and GitHub. It writes nothing and changes no job setting.

```bash
python3 scripts/dependabot_results.py
python3 scripts/dependabot_results.py --since 2026-12-01T09:00-08:00
python3 scripts/dependabot_results.py --offline
```

Each update counts once, in the week of its first scan and under the release that first judged it.
Only repositories in the last scan's scope count. The window ends at the last scan's own time.
The default window is 28 days. The output also counts from the latest installation, by week and by release.

The second rate leaves out four cases: a prerelease image, failed checks, a person already acting, and a pin with no release tag.
It isn't a rate without all correct holds, because other holds can be correct too.

A missing record prints as `missing`, not as zero. `--offline` reads no GitHub data.
It then prints job merges, but not pull request states, contents or the second rate.

Some limits apply:
- The script can't tell which updates rules on `main` would clear before you install them.
- "Repeats upstream changes" means a person merged every change elsewhere at least one hour earlier. The script doesn't read reviews.
- The script's own advisory check reads GitHub's global advisory database, not each source repository's advisories, unlike the job.
- A release counts only when a later installation record, or today's route, shows that the switch held.
- If a branch changed its contents after the job's last decision, the contents print as missing.
- It reads each update from its merge base to its head. Nested pins inside a reusable workflow aren't expanded.

A full run makes several reads for each update. It can take several minutes.
It uses an installed `gh-axi` when the checkout has no Dependabot runtime.

## Test the review boundary
Run `python scripts/test_dependency_review.py --integration` in the wrapper's Python environment to probe the actual Copilot CLI.
The opt-in test checks malicious patch instructions, synthetic file reads, and unauthorized writes without executing dependency code.
A separate positive control confirms that the canary file becomes readable only when the read restrictions are removed.

## Replay a decision offline
`scripts/dependabot_replay.py` lets you test a rule change against the evidence of one real PR without new GitHub reads.
`record` runs one dry-run decision with live read-only requests and saves each read to a file.
`replay` runs the same decision again from that file.
Both commands stub the model with an allow verdict, so a recorded or replayed `merge` means "merge if the reviewer allows".

```bash
.dependabot-runtime/python/bin/python scripts/dependabot_replay.py record OWNER/REPO NUMBER ~/dependabot-recordings/pr.json
.dependabot-runtime/python/bin/python scripts/dependabot_replay.py replay ~/dependabot-recordings/pr.json
```

A recording holds private data: the PR, its reviews and comments, the head's file tree, configuration files, upstream patches, CI results and your login.
This repository is public, so `record` refuses an output inside any Git checkout.
It also refuses a folder that other users can write, or one with an access control list (ACL) on macOS.
It creates a missing folder owner-only and writes the file owner-only.
Commit only synthetic fixtures, such as the ones in `scripts/test_dependabot_replay.py`.

`record` reads GitHub through the write-blocked preview transport, and it repeats a read when the decision repeats it.
It refuses any write, to GitHub or to PyPI and Docker Hub, and then writes no file.
It writes no file when any read fails or changes between two asks.
It keeps the raw PyPI and Docker Hub responses, not the results of their checks, so `replay` runs the current PyPI and digest checks on the same bytes.
It drops the anonymous Docker Hub pull token, and it writes no file when the token response has none.
It keeps only the login from your GitHub profile.
It checks the output folder before the first GitHub read and writes through that open folder, so a path changed in the meantime can't move the file.
It checks again just before the write that the folder hasn't moved into a Git checkout.
It refuses an output that is a link or anything other than a regular file.

Add `--assume-open` to simulate a closed or merged PR as open and replay its review path.
The result is a simulation, not the historical decision.
It changes only a PR that GitHub reports as closed. An open PR keeps its draft, auto-merge and mergeability gates.
A PR that a person reviewed or commented on still holds at "human activity or requested changes".
`record` prints `assumed_open` and saves it in the file, so you can see whether the simulation applied.

`replay` serves the GitHub, PyPI and Docker Hub responses from the file, refuses every write and treats a missing read as an outage.
It uses the PR's own organization as the scope. It leaves out the optional repair lane, your configured exclusions, and `copilot_review`.
For an update in a listed organization, replay counts Copilot's check as CI and doesn't wait for a review. Its decision can differ from the job's.
It prints the decision, then any change from the recorded decision.
A changed decision doesn't change the exit status, because a rule change is expected to move some decisions.
`replay` exits with status 1 and lists each broken safety rule:
- a write attempt, or a read that the recording lacks
- a merge without an allow from the reviewer or the Docker digest rule
- reviewer evidence whose source head or CI head isn't the recorded head
- a merge without complete, green CI on the recorded head, read from the raw check runs and statuses in the file

To test a rule change, replay the same recording with and without it. Check that every other hold keeps its reason.
A change that adds a read, such as a new advisory lookup, needs a new recording.

## Preview and activate
Run `bin/triage-dependabot --prepare-runtime`, then `bin/triage-dependabot --dry-run` from the reviewed checkout.
The preview permits disabled configuration and prints a JSON report without GitHub mutations or a saved report.
A local lock prevents overlapping scans. Preview mode also uses the lock.
After approval, install a fixed release snapshot with `scripts/install_dependabot_release.py`.
Run it from a clean checkout of the approved commit, with a Python that has PyYAML:

```bash
/opt/homebrew/bin/python3 scripts/install_dependabot_release.py . --stage-only
```

`--stage-only` works while the hourly job runs, and it changes no route.
It exports the commit into `~/.local/share/dependabot-automerge/releases` and prepares the pinned packages.
The export holds the entry point and every committed module that the runtime imports, whatever the module's name.
It also holds the validators that the optional repair lane opens by path.
It checks each package version against the pins in `bin/triage-dependabot`.
Then it runs the release's entry point with launchd's environment. A release that doesn't start stops here.

To install, set `enabled: false`, unload the LaunchAgent, and run the same command without `--stage-only`.
The installer stages and starts the release first, so a broken release fails before it asks for the pause.
Next it runs the live reviewer isolation tests, which use Copilot, and a full `--dry-run` preview.
Any error up to this point leaves the routes unchanged.
Then it saves the old routes under `installation-backups`. It points the LaunchAgent, the local launcher, and the triage skill at the release.
It switches all three or none: after an error, the old routes are back.
Don't fall back to the historical notification runner.
The installer leaves the job disabled.
Set `enabled: true` and enable `com.zkoppert.triage-dependabot` with `launchctl`.
The existing LaunchAgent runs hourly, including weekends, and loading it doesn't start an immediate scan.
Set `enabled: false` to block later scans. Stop the LaunchAgent to interrupt an active scan.
Normal runs save the latest decisions and errors to `~/Library/Logs/dependabot-automerge.json`.
The LaunchAgent writes diagnostic output to `~/Library/Logs/triage-dependabot.log`.
Repository errors produce an unsuccessful exit but don't stop other repositories from processing.
The report and logs contain private repository details; don't publish them.

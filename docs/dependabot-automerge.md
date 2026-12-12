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

## Understand the decisions
- Stable patch, minor, and major upgrades use the same checks, without a coverage-setting threshold.
- At least one check must succeed, and all reported checks must pass or have a neutral or skipped conclusion.
- Pending, missing, or failed checks prevent approval.
- Human comments and reviews, unknown versions, prereleases, and existing deferred auto-merge prevent action.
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

## Review dependency security
The approval gate compares dependency graph snapshots and resolves old and new stable versions to upstream GitHub commits.
When both graph entries omit a Python source URL, it checks version-specific PyPI metadata for both releases.
Both releases must identify the same GitHub source repository and match the requested package and exact version.
The collector accepts the `GitHub` source label and checks it against other declared source links.
Typeshed packages use the exact source commit from each release's metadata instead of nonexistent version tags.
Both commit links must use the canonical typeshed repository and match their displayed full commit identities.
Missing, conflicting, redirected, oversized, or unavailable metadata still prevents approval.
The collector reads up to ten upstream comparison pages, covering at most 1,000 commits.
Every page must retain the same source history and supply the expected number of unique commits.
Divergent history, missing pages, and a mismatched final commit still prevent approval.
The first page supplies the file inventory. Reaching GitHub's 300-file limit requires manual review.
Typeshed packages still require complete upstream changes, not only the package's stub directory.
Consumer patches also come from an immutable base/head comparison, not the live PR-files endpoint.
Immutable Git trees supply file modes. Mode changes, symlinks, submodules, and incomplete tree data require manual review.
It checks reviewed, unreviewed, and malware advisories for each target version, independently of CI.
A tool-free Copilot reviewer examines the consuming PR patches and upstream code patches before approval.
It also receives selected consumer configuration, workflow files, and CI results for the evaluated revision.
The collector verifies each configuration file against its immutable Git blob identity.
Configuration context has a separate 64 KB limit; the existing source-patch limit remains unchanged.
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
Every consumer file must have matching dependency evidence. Mixed or partially mapped updates require manual review.
Exact dependency replacements in `pyproject.toml` can use the adjacent `uv.lock` graph entries.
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
Each Action collection permits at most 400 uncached evidence requests and 200 changed references, with finite tree, object, byte and diff-work budgets. A blob above 1 MB or complete patches above 100 KB require manual review.
Automatic large-change review is not enabled. A checksum, filename or generated-file label never substitutes for source review.
Stable tag-referenced Action updates and other package ecosystems retain their existing version-based collection path.
The commit-pin recovery lane does not interpret mutable major aliases or reusable workflow updates as verified SHA replacements.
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
It never approves or merges the repaired commit in the same scan.
The repaired commit must get its own passing CI and a fresh full security review on a later scan.

The lane is off by default. Add a `repair` section to the private configuration to opt in:

```yaml
repair:
  enabled: false        # Set true only after a reviewed dry run.
  max_attempts: 1       # Repairs for each PR, lifetime (1-2).
  max_per_scan: 1       # Repairs that start in one scan (1-3).
  repositories:         # Only these repositories are eligible; each must be in scope.
    example-org/tools:
      machine: basicLinux32gb
      # Trusted commands. Include dependency installation, tests, lint, type checks, and build.
      commands:
        - python -m pip install -r requirements.txt
        - python -m pytest
        - python -m ruff check .
      # devcontainer_path: .devcontainer/devcontainer.json  # Optional; read from the base branch.
```

### When does a PR enter the lane?
A PR enters the lane only when the runner would otherwise hold it with `CI checks failing`.
All earlier gates still apply first: identity, scope, human activity, prereleases, and the stale-base rebase.
Pending, absent, or inconsistent checks don't enter the lane.
The lane then requires all of these:
- Every failed check is a completed GitHub Actions job on the current head, with no more than three failed jobs.
- No commit status is failing or pending, and every other check passed or was neutral or skipped.
- Every commit on the branch is from Dependabot or is an earlier repair with a valid receipt.
- The update isn't a GitHub Actions update.
- The PR has no unresolved attempt, no earlier attempt for this head, and attempts left.

### How does a repair work?
1. The lane records the attempt in an owner-only file under `~/Library/Application Support/dependabot-automerge/repairs` before any model, cloud, or write work.
2. It collects fresh dependency evidence and advisories and the failed-step log tails, limited to 20,000 characters for each job.
   It also reads up to eight source files that the logs name from the exact head.
3. A tool-free author model proposes complete file contents. It gets no credentials, tools, or repository access.
4. Deterministic rules reject the proposal unless it changes production code and adds a regression test. Existing test files must be append-only. Edits to workflows, dev containers, manifests, lockfiles, lint, test, or coverage configuration, and dotfiles are rejected. Added lines must not skip tests or suppress checks.
5. Three fresh, tool-free reviewers on distinct non-Gemini models must each approve the cause, the regression test, and unchanged safeguards. The author model is not one of them. A failure or disagreement holds.
6. The lane creates unreferenced Git blob, tree, and commit objects through the API. The branch doesn't change yet.
7. A new Codespace starts from the base branch configuration, not from the PR. It fetches the exact head, writes the edits, and requires the same tree as the candidate commit. It runs each configured command without the Codespace's `GITHUB_TOKEN`. The lane deletes the Codespace afterward.
8. The lane fetches the PR again. The head, base, open state, failed-check evidence, custody, and human-activity checks must not change.
9. The lane saves the receipt, then updates the branch with a non-forced reference update. It never retries this write.

The receipt binds the candidate commit, tree, base, original head, paths, reviewers, review hash, checks, and dependency evidence hash.
On later scans, the runner trusts a receipt only when GitHub's head commit matches it.
The tree must be the same, and the original head must be the only parent.
Only then can the repaired paths enter the consumer diff for the full security review.
The review still requires complete upstream evidence and fresh advisories, and the receipt is not a security verdict.
Ordinary PRs, forged receipts, and stale receipts get no exemption.

### What makes the lane hold?
Unsupported CI, custody problems, missing evidence, and an exhausted budget hold the PR.
An author decline, an edit-policy violation, a reviewer hold, a failed check, and a PR change also hold it.
Help alerts use fixed text. Model output and logs stay in the private local report and repair records.
A crash or a lost branch-update response leaves the attempt unresolved, and later scans hold instead of repeating work.
To recover, inspect the branch. Then remove that PR's record in the repairs directory only after you confirm the outcome.
A repaired branch that falls behind its base holds for a manual rebase, because a Dependabot rebase would discard the repair.

### Profiles and limitations
The lane always uses the strict safeguards: three independent reviewers and change-relevant checks before the branch changes.
It applies them to every target, so no repository profile can lower them.
The Codespace isn't a sandbox. Repository and dependency code can reach the Codespace's repository-scoped Git credentials and the network.
Configure only repositories where that exposure is acceptable, and keep `--default-permissions`.
The lane doesn't add a `Signed-off-by` trailer. Repositories that require one hold after the repair.
Large or cross-cutting changes, Action updates, generated code, and failures outside Actions jobs aren't supported.

### Activate and roll back
1. Grant the Codespace scope with `gh auth refresh -s codespace` for the account that runs the job.
2. Add the `repair` section with `enabled: false`, then run `bin/triage-dependabot --dry-run`.
3. With repair enabled, a dry run reports eligible PRs as `repair.eligible`. It doesn't call models, create Codespaces, write to GitHub, or spend attempts.
4. After approval, set `repair.enabled: true` for one repository.
5. Set `repair.enabled: false` to roll back. Repaired heads then hold at the security review, because their extra files are unmapped.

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
Normal runs send one clickable macOS summary when new or changed holds or worker errors need attention.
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
Pending CI, mergeability calculations, and rebase waits don't trigger alerts.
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
The notifier uses the native Homebrew executable when available, rather than a potentially incompatible Ruby shim.
Dry runs never send alerts. macOS notification settings and Focus mode still control presentation.

## Test the review boundary
Run `python scripts/test_dependency_review.py --integration` in the wrapper's Python environment to probe the actual Copilot CLI.
The opt-in test checks malicious patch instructions, synthetic file reads, and unauthorized writes without executing dependency code.
A separate positive control confirms that the canary file becomes readable only when the read restrictions are removed.

## Preview and activate
Run `bin/triage-dependabot --prepare-runtime`, then `bin/triage-dependabot --dry-run` from the reviewed checkout.
The preview permits disabled configuration and prints a JSON report without GitHub mutations or a saved report.
A local lock prevents overlapping scans. Preview mode also uses the lock.
After approval, install a fixed release snapshot and prepare its runtime with `bin/triage-dependabot --prepare-runtime`.
Run that snapshot's `bin/triage-dependabot --dry-run` before changing either launcher.
Then point both the LaunchAgent and local launcher at that version.
Route the installed triage skill to the same snapshot; don't fall back to the historical notification runner.
Set `enabled: true` and enable `com.zkoppert.triage-dependabot` with `launchctl`.
The existing LaunchAgent runs hourly, including weekends, and loading it doesn't start an immediate scan.
Set `enabled: false` to block later scans. Stop the LaunchAgent to interrupt an active scan.
Normal runs save the latest decisions and errors to `~/Library/Logs/dependabot-automerge.json`.
The LaunchAgent writes diagnostic output to `~/Library/Logs/triage-dependabot.log`.
Repository errors produce an unsuccessful exit but don't stop other repositories from processing.
The report and logs contain private repository details; don't publish them.

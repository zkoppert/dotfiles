---
name: triage-dependabot
description: Preview or handle Dependabot PRs using the private repository policy, dependency security review, and deduplicated help alerts. Use for Dependabot triage, upgrade review, and routine dependency approval requests.
---

# Handle Dependabot updates safely

## Use the guarded entrypoint

Use `~/.local/bin/triage-dependabot --dry-run` for inspection and preview requests.
If the launcher is missing, stop and report the installation gap.
Never fall back to the historical notification runner for mutating operations.

Read [the repository-mode guide](../../../docs/dependabot-automerge.md) before installation, policy changes, or activation.
Private scope lives in `~/.config/dependabot-automerge/config.yml`, outside Git.
Don't copy private repository names into public files or drafts.

The `launchd` job runs hourly from a fixed release snapshot.
Don't resume a paused job without new approval.
Don't set `enabled: true` or request GitHub mutations without the required approval.

## Preserve the security gate

All stable patch, minor, and major upgrades use the same gate.
The runner requires passing checks, complete dependency evidence, current advisory checks, and an evidence-bound source review.
Incomplete evidence, security findings, invalid reviewer output, and reviewer failures must prevent approval.
Don't bypass review because an update looks small or CI passes.

Approvals and merge requests must reference the evaluated commit.
Human comments and reviews, including the operator's manual feedback, stop automation.
Only recognized machine-generated activity is exempt.
Don't resolve human feedback or bypass branch protection.

## Ask Copilot for reviews

The optional `copilot_review` setting makes the job ask Copilot once for each Dependabot commit.
A request isn't an approval. Don't treat a Copilot review as a required approval.
Don't request a review by hand for an update that already has one pending.
The [guide](../../../docs/dependabot-automerge.md#request-copilot-reviews) describes the wait, comment holds, and refusals.
Don't add or change the setting without approval, because each review costs money.

## Report the result

Read the printed JSON and diagnostic output.
Distinguish completed merges from proposed actions in dry runs.
Report actionable holds and worker errors without claiming that pending work succeeded.

Normal runs send one summary that opens a secret gist for new or changed actionable problems.
A held update alerts only when it's still held two hours after its first holding scan; `waiting_updates` in the report lists those still waiting.
The summary goes through the local `job-alert` router when it is installed, which shows it as a macOS banner, in an inbox, or both.
Without a router that can start, or with no route for `triage-dependabot`, it stays a macOS banner.
Secret gists are unlisted; anyone with the URL can read them.
Affected repository names and PR links can include private repositories.
Anyone with the URL can also read earlier gist revisions.
The report shows reasons, next steps, and PR links without uploading the full scope, raw logs, or source patches.
Routine waits and unchanged problems stay silent.
Dry runs never send alerts or mutate GitHub, but can invoke Copilot and populate the review cache.

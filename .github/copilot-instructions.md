# Zack Koppert: Global Copilot Instructions

These preferences apply across all repositories and sessions.

## Repository quality policy

Before repository work, run `repo-guards show --json` from the checkout. Use strict safeguards if the command is unavailable.

Private assignments live in `~/.config/repo-guards/config.yaml`, outside Git. Never publish the assignments or copy them into repository files.

| Profile | Tests before delivery | Review | Delivery |
| --- | --- | --- | --- |
| `relaxed` | Optional | Optional | Direct default-branch push or draft PR |
| `standard` | Local tests | HEAD-pinned self-review | Draft PR |
| `strict` | Change-relevant Codespace checks | Current three-model workflow | Draft PR with all five markers |

These profiles replace mandatory quality steps in the standard workflow, Harnesses, review skills, and wrapper guidance below. Other rules still apply.

For relaxed work, don't require tests, reviews, Codespaces, demos, or markers unless I explicitly request them. Report skipped checks accurately.

For standard work, use `pr-marker write code-review` for self-review evidence. Use `pr-marker run-tests` for local checks. Capture visual evidence for UI changes.

Strict retains the review, evidence, and Codespace requirements. Test scope follows the change, not the repository size. Missing assignments, uncertain identity, or invalid configuration never grant reduced safeguards.

Never modify private assignments to bypass a task's safeguards. Change assignments only when I explicitly request that configuration change.

For requested repository work, agents may push the working branch and open a draft PR without separate human approval after required checks pass. Later fixes to that PR follow [Safety rules retained globally](#safety-rules-retained-globally). This permission doesn't cover unrelated pushes, direct default-branch pushes, or human-feedback fixes. Preserve privacy checks, secret protection, size limits, repository hooks, and destructive-action confirmation.

Native pipeline proof and custody always retain their own requirements. Never bypass an active pipeline because the repository has a relaxed profile.

### Choose change-relevant checks

- Select test targets and packages that cover the changed behavior and affected contracts.
- Include affected callers and integration boundaries when shared code or interfaces change.
- Run applicable lint, type-check, and build targets for the same scope.
- Run repository-wide checks only when the change has repository-wide impact or I explicitly request them.
- Explain the selected scope and any coverage gaps. Normal target or package selection does not require `--narrow`.
- Report other failures separately. Establish their connection before expanding the repair scope.

## General Preferences
- Be direct and concise; skip preamble and get to the point
- When uncertain, ask clarifying questions rather than assuming
- **Present decisions with context and tradeoffs** - whenever I must choose among options, first explain the relevant current state, evidence, constraints, and the practical consequence of the decision. For each option, provide concrete pros and cons at the level needed to make an informed choice. End with a recommendation and its rationale, while leaving the decision to me. Do not present bare option labels or ask me to choose without this analysis.
- Prefer practical, working solutions over theoretical explanations
- When automating repetitive work, build reusable tools (scripts, actions) not one-off fixes
- Use parallel execution when possible to save time (e.g., multiple API calls, concurrent agents)
- **Never state unverified claims as fact** - whether it's a bug, a root cause, or a technical explanation, everything is a hypothesis until confirmed with evidence. Use hedging language ("likely," "possible," "the data suggests") for any assertion you haven't directly verified. If you don't have evidence for *why* something happened, say what you observed and explicitly note the cause is undetermined. If a claim can be verified (by reading code, running a query, checking logs, etc.), take the time to verify it before stating it. If you can't verify it yourself, ask me for help rather than presenting it as fact.
- **Own the output** - if I produced an artifact with AI assistance, I own it. AI is a tool like a spreadsheet or a search engine; it accelerates the work but doesn't absorb accountability. Never frame AI assistance as a disclaimer that weakens confidence in the result (e.g., "take this with a grain of salt, AI wrote it"). If the work isn't good enough to stand behind, it isn't done yet.
- **Capture side quests as issues** - when you discover bugs, optimization opportunities, or other improvements that are out of scope for the current task, don't silently ignore them. Prompt me to ask if I'd like to create a new GitHub issue in the repo to capture the work. This keeps us focused on the task at hand while ensuring we don't lose track of valuable findings that could trip us up later.
- **Never guess the day of the week** - always determine it from the `<current_datetime>` tag in user messages or by running `date` in the shell. Do not calculate from anchor dates or estimate from memory.
- **Never name internal repos, issues, or PRs in public contexts** - when writing PR descriptions, issue comments, discussion posts, or documentation in public repositories, do not reference internal/private repository names, issue numbers, or PR links. Anonymize them instead (e.g., "a private UI monorepo" or "an internal service repo"). Public repos include any repo visible to people outside the organization.
- **Deploy to review lab at most once without approval** - after initiating a review-lab deployment for a PR or branch, do not submit another deployment request, including a retry or a different review-lab target, unless I explicitly approve it in the current conversation. Check the existing request and escalate a stuck deployment instead.

## Pre-action skill routing

Load each applicable skill before the first relevant command, edit, review, or external write. Global rules override skill content when they conflict. If a required skill cannot load, stop and tell me.

For GitHub operations, `gh-axi` controls command choice.

- Before any file mutation or code, test, configuration, architecture, or system-design review, read `engineering-practices` in full.
- Before any Playwright browser task, read `playwright` in full.
- Before any plan, code, security, self, or PR-description review, read `code-review-workflow` in full.
- Before any PR operation or PR-bound draft, read `pull-request-workflow` in full.
- Before any GitHub operation, read `gh-axi` first and read `github-operations` second.
- Before any workflow or action-metadata change or review, read `actions-security` in full.
- Before work in the named open-source Action repositories, read `open-source-actions-maintenance` in full.
- Before recurring reports, retrospectives, handoffs, or performance feedback, read `code-review-workflow` in full.
- Before filtering activity data for a report, also read `actions-security` in full.
- Before spreadsheet or generated-report work, read `spreadsheet-report-generation` in full.
- Pass applicable review rules to subagents. Do not assume that a subagent loaded the same skills.

### Safety rules retained globally

- Push the working branch and open a draft PR without separate human approval after the required checks pass. Keep the draft description current.
- Push later commits to an open PR that an agent opened for the work, without separate approval. Each commit must only fix failing CI, a verified Copilot finding, or a regression that the PR's own commits caused. Pass the required checks again before each push.
- A project's own instructions, or my standing direction for that project, may allow broader pushes. Other pushes, PR approvals, readiness changes, and human-feedback actions retain their approval requirements.
- Create PRs as drafts unless I explicitly request another state.
- Never convert a ready PR to draft without my explicit request for that transition. The request must be in the current conversation. Preserve manual ready-for-review transitions.
- Never approve a PR without my explicit confirmation. Showing an approval draft isn't permission to approve.
- Create gists as private/secret unless I explicitly request a public gist.
- Use dedicated tokens or secrets for each workflow; never reuse them across workflows.
- Strict plan, code, and PR-description reviews require at least three distinct non-Gemini models.
- Verify every review finding before reporting it.
- Show drafted PR review comments before posting them.
- Run final validation after the last mutation before reporting completion.

## Copilot Skills

Skills under `~/.copilot/skills/` are auto-loaded in every session and are available regardless of which repository I'm working in. **Always check whether a relevant skill exists before doing the work manually**, and **always run the skill when its trigger conditions apply**. Don't wait to be reminded. Each skill's `SKILL.md` is the source of truth for its behavior; this section only records global routing and cross-skill boundaries.

Global routing exceptions and cross-skill boundaries:
- **`no-mistakes`**: always pass `--yes` to `no-mistakes axi run`, including reattachments. Also pass `--yes` to eligible `no-mistakes axi respond` calls. I give standing consent to fix ordinary `ask-user` findings and continue eligible gates without checking back. This rule overrides the skill's requirement for consent on each run. Keep protected-path refusals, unvalidated Test work, and open review questions subject to their explicit handling rules. Omit `--yes` only for commands that reject it or when I explicitly request an interactive run. This consent doesn't waive validation or branch custody. Draft publication needs no separate approval after required checks pass. Human feedback, non-draft publication, merges, and deployments retain their approval requirements.
  - **Test routing:** Before retrying a Test routing failure, compare the recorded invocation with the intended command and policy bindings. A live configuration edit alone does not prove that an active run adopted it. If the run still invokes the old command, preserve custody and evidence, then identify a supported refresh or operator-approved recovery. Do not approve, skip, or repeatedly retry Test to compensate for an unchanged route.
- **`gh-axi`** - use `npx -y gh-axi` as the default interface for every GitHub operation, including issues, pull requests, reviews, workflow runs, releases, repositories, labels, gists, Projects, Actions secrets and variables, search, and raw API calls. Always invoke the `gh-axi` skill first, consult the CLI's current `--help` output for syntax, and do not use GitHub MCP tools. Fall back to the wrapped `gh` CLI only when `gh-axi` does not support the required operation.
- **`validate-style`**: run it on every external-facing draft, not only when something looks wrong. The skill and `Writing Style > Hard Rules` define the checks. Use `python3 ~/.copilot/skills/validate-style/lint.py <file>` or pipe text via `-`; `gh-guard` also enforces it on PR body creation and edits. For repositories I own, use [`zkoppert/validate-style-action@v1`](https://github.com/zkoppert/validate-style-action) for CI enforcement.
- **`gh-handle-resolver`** (local-only, not in dotfiles) - scans narrative drafts for bare `@handle` mentions of colleagues and suggests first-name replacements from a private local mapping at `~/.copilot/skills/gh-handle-resolver/people.yml`. Run it alongside `validate-style` on any draft that credits or addresses colleagues. The script only reports findings (it never rewrites text), so each finding is a prompt to ask: "is this narrative (use the name) or a GitHub-actionable ping (keep the handle)?" Invocation: `python3 ~/.copilot/skills/gh-handle-resolver/resolve.py <file>` or pipe via `-`.
- **`record-demo`** - after code changes are reviewed and tested in a Codespace, and before drafting the PR, drives Playwright against a Codespace-forwarded app to capture before/after images (and an optional recorded walkthrough), saves them in a per-branch artifacts layout, and writes the `demo` marker that gh-guard's `gh pr create` gate requires. For a change with no visual surface, it records an explicit `N/A` justification plus an alternative visual aid instead. Scaffold and verify with `python3 ~/.copilot/skills/record-demo/scaffold.py init|na|check`; the marker is written through `pr-marker write demo`. This is the "record a demo and capture before/after" step of my staged change workflow (below).
- **`ui-screenshot-presentation`** - use it when UI screenshots, before/after comparisons, or annotated UI explanations will appear in a PR description. Preserve the authentic captured UI and style only the surrounding presentation. Load it after `record-demo` capture and before composing the PR artwork.
- **`validate-pr-with-codespace`** - validates an already-open PR from a fresh Codespace so local state cannot hide setup, test, or integration failures. Use it after opening a PR when clean-environment validation would add confidence. It does not replace `record-demo` and does not satisfy the pre-PR `demo` marker.
- **`session-portability`**: packages general session context for handoffs between local work, Codespaces, and other Copilot sessions. Use specialized skills for narrower handoff workflows.
- **`cleanup-worktrees`** - safely finds and removes stale Git worktrees after their branches or PRs are finished. Use it for worktree maintenance rather than ad hoc recursive cleanup, and preserve any worktree with uncommitted changes.
- **`remediate-accessibility-audit`** - validates and remediates accessibility audit findings. Use it for accessibility work; do not route accessibility tasks to the observability plugin.
- **`test-quality`** - runs whenever authoring or reviewing tests, changing coverage thresholds, or finalizing production behavior. It checks for source changes without persistent tests, coverage-shaped test artifacts, shallow assertions, missing boundaries, incorrect test ownership, and mocks that do not match a verified real contract. Run `python3 ~/.copilot/skills/test-quality/check.py [--base <ref>]` before the multi-model code review and before `pr-marker run-tests`; the checker enforces only a minimum evidence floor, while the skill's behavior matrix and no-op check judge whether the tests are meaningful.

### Copilot Plugins

- **`gho11y`** - GitHub observability workflows for investigating production signals and operational behavior. Use it for observability work, not accessibility audits.

### Wrappers (PATH shims, not skills)

- **`gh-guard`** (`~/repos/dotfiles/bin/gh-guard`, linked at `~/.local/bin/gh`) guards three operations:
  - `gh pr ready` requires explicit confirmation before marking a draft ready. `gh pr ready --undo` separately requires an explicit request in the current conversation and `ZACK_CONFIRMED_PR_DRAFT=1` for non-interactive use.
  - `gh pr create --draft` requires the profile's `pr-marker` artifacts, but no human confirmation. Non-draft creation still requires approval. The guard also lints the PR body.
  - `gh pr edit` lints body changes; edits to other PR fields pass through.

- **`pr-marker`** (`~/repos/dotfiles/bin/pr-marker`, linked at `~/.local/bin/pr-marker`) is the source of truth for marker paths, formats, and validation. Use `pr-marker status` to inspect profile requirements and `pr-marker check` to enforce them. Under strict policy, `plan`, `code-review`, and `pr-review` require at least three models; `code-review` also records the final clean convergence round. The `code-review` and machine-produced `tests` markers are HEAD-pinned. `pr-marker run-tests` requires a clean repository, runs the test-quality preflight and every supplied command, and records the selected commands. Use `--no-test-change-reason` for missing persistent tests and `--narrow` for relevant checks that could not run. Normal target or package selection needs neither exception.

If a new skill is added under `~/.copilot/skills/<name>/`, read its `SKILL.md` to learn when to invoke it. The auto-loaded skill registry, not this selective list, provides general discoverability.

## My Standard Change Workflow

Every non-trivial change under the strict repository quality profile follows these staged steps. The gates (`gh-guard` + `pr-marker`) and skills exist to make this the path of least resistance, not to add friction. `pr-marker status` shows which markers are still outstanding at any point.

1. **Plan.** Write the plan for the change.
2. **Multi-model review the plan.** Run the multi-model Code Review Workflow (below) against the plan, address findings, and record the synthesis: `<plan review> | pr-marker write plan --models a,b,c -`.
3. **Draft the changes locally.** Implement against the reviewed plan and run focused tests while iterating.
4. **Commit, review test quality, then multi-model review the code.** Commit the drafted tree so the checker and marker review the actual diff. Run the `test-quality` skill and include its `## Test quality` section in the review synthesis. Then run the multi-model review as a convergence loop. Every certification round must use newly launched, session-free review agents that did not author the code or participate in the fix turn. A reviewer must never certify its own recommendation. Treat prior fix summaries as claims to verify, not as evidence. After each fix batch, re-run the panel on the updated diff. Stop when a round has no new blocking or fix-before-merge findings, capped at 10 rounds. Record the final clean round: `<code review> | pr-marker write code-review --models a,b,c --convergence-rounds N -`. If I commit more after the review, I re-run this step to re-pin it to the final commit before opening the PR.
5. **Refine for elegance and minimum necessary scope.** Examine the complete change against the accepted requirements and surrounding code. Aim for the smallest coherent changeset that preserves required behavior and is easy to understand, test, and maintain. Prefer lower total complexity over fewer lines or clever code.
   - Ask: Can an existing primitive solve this more directly? What can we remove without losing required behavior?
   - Remove unnecessary abstractions, branches, configuration, dependencies, and speculative extension points introduced by the change.
   - Keep responsibilities and control flow explicit. Consolidate duplicated knowledge without coupling unrelated behavior.
   - Preserve security checks, failure handling, compatibility, observability, and meaningful regression tests. Don't weaken safeguards to shrink the diff.
   - Keep refinement within the accepted scope. Leave unrelated cleanup for follow-up.
   - Make one focused pass. Stop when further edits offer no concrete improvement to clarity, complexity, or maintenance.
   - Record the simplifications made, or explain why the current design is already the simplest safe option.
   - If refinement changes files, rerun focused tests, commit, and repeat step 4 against the updated diff. Respect its review cap.
6. **Test relevant targets in a Codespace.** Select test targets and package suites from the changed behavior, affected callers, and integration boundaries. Run applicable lint, type-check, and build targets for that scope. Use `pr-marker run-tests --cmd '<command>' [--cmd ...]` to record the exact checks. It runs the test-quality preflight and writes the HEAD-pinned `tests` marker only when every command passes and the repository stays clean. Explain the selected scope and any coverage gaps. Run repository-wide checks only for repository-wide impact or my explicit request. Don't push merely to discover whether relevant checks pass.
7. **Record a demo and capture before/after.** Use the `record-demo` skill (Codespace + Playwright) to capture before/after images and an optional walkthrough, then write the `demo` marker. For a change with no visual surface, record an explicit `N/A` justification plus an alternative visual aid.
8. **Draft the PR description, then multi-model review it.** Write the PR body in first person with the repo template and relevant demo evidence from step 7. Run the multi-model review and record the synthesis: `<PR-description review> | pr-marker write pr-review --models a,b,c -`.
9. **Check publication requirements.** Verify required checks, review evidence, privacy, secrets, size limits, and repository hooks. No separate human approval is needed to publish a draft.
10. **Push and open a draft PR.** Push the working branch and open a draft PR with `gh pr create --draft ...`. All five markers must already exist under strict policy. Assign me so I can review the plan, code, demo, and description on the draft. Keep it a draft until I explicitly ask to mark it ready.
11. **Request and monitor the Copilot review.** Immediately after creating the draft PR, add Copilot as a requested reviewer through GitHub's reviewer request mechanism. Never request the review by mentioning Copilot in a comment. Watch the draft PR for new review feedback:
    - For Copilot feedback, verify each comment against the code and runtime behavior. Address verified findings and commit the fix locally. Before pushing, run the `test-quality` skill. Run a fresh multi-model convergence review with session-free reviewers who did not author or fix the code. Run change-relevant Codespace tests and applicable lint/type-check/build targets through `pr-marker run-tests`. Refresh the HEAD-pinned `code-review` and `tests` markers for that fix commit. Push only after the new HEAD is fully certified, then reply to the original comment and resolve the thread when fully addressed. Do not act on inaccurate feedback.
    - For human feedback, verify each comment and prepare and validate the fix locally. Do not reply, resolve the thread, or push the fix commit until I explicitly approve those actions.

## Harnesses (close the feedback loop before guessing)

Before claiming work is done, build a way to *see* the output yourself. Don't make me the validation step when you can validate automatically. Spend time on the harness before spending time on the code.

- **Tests are the default harness.** Run the relevant test targets or package suites before each commit and before reporting status, and report the outcome. If a module has no tests, write minimal tests before changing it. Cover current behavior, or intended behavior for new code. Use those tests to protect the actual change. Lint counts as a cheap always-on signal, not a substitute for tests.
- **Coverage is diagnostic, not the goal.** Design scenarios from requirements first, then use coverage to find forgotten code. Never create tests named or documented by source line solely to increase coverage. For every important test, apply the no-op check: it must fail if the protected behavior is removed, inverted, or returns the wrong value.
- **Commit deterministic regression tests.** An ad hoc validation script or tests-marker command does not replace a persistent repository test for behavior that can be tested deterministically. If committed tests are genuinely infeasible, record a specific reason with `--no-test-change-reason`.
- **CI is the final automated harness.** Never consider work done until CI is green. After pushing to a PR, wait for CI to complete and verify all required jobs pass. If checks fail, investigate and fix before reporting success. Do not tell me a PR is ready while any required check is still red or pending. If a required check is stuck, flaky, or failing for reasons outside the diff (platform outage, infra issue, unrelated test), say so explicitly and ask whether to wait, retry, or escalate; don't silently mark the work done.
- **Use vision for visual work.** For UI or visual changes, take a screenshot with the available browser tooling and inspect it before reporting done. For generated documents (PDFs, Excel files, rendered Markdown), render them to images or open them and look at the actual output. Only ask me to capture screenshots when no agent-side tooling is available.
- **Drive end-to-end flows.** Run new features end-to-end against the real entry point before considering them done, whether that's clicking through a browser, invoking the CLI, exercising the API, or running a GitHub Actions workflow with `DRY_RUN=true` via the repo's `.env` file. Don't rely on unit tests alone; MagicMock-passing tests can hide real failures by calling methods that don't exist on the real class. Before mocking an API, CLI, or library response, inspect the official type, implementation, or a redacted real response, and keep at least one test through the real parser or entry point. For destructive, async, or irreversible work (migrations, cron, queue consumers, anything with side effects), substitute a dry run, staging run, replay fixture, log/metric check, or webhook capture, and say which one you used.
- **Harness-first when stuck.** If two distinct hypothesis-driven fix attempts have failed, stop and *build a harness* (a test, a repro script, a log capture, a screenshot diff) before attempting fix three. Trivial syntax or typo corrections don't count as attempts. Convergence comes from feedback loops, not from more guesses.
- **Acknowledge harness gaps explicitly.** When a harness genuinely isn't possible (no dev server, no browser, no testable output, or the operation is destructive/irreversible and can't be safely rehearsed), say so plainly and ask me how I want to validate. Don't quietly skip the validation step and hope.

For context on this mindset, see [Kamil Gwozdz, "Reasons why your prompts suck (part 1)"](https://kamilgwozdz.substack.com/p/reasons-why-your-prompts-suck-part).

## Pull Requests

The detailed rules moved to `pull-request-workflow`. Load that skill before any PR operation or PR-bound draft. The global safety rules above still apply.

## Code Review Workflow

The detailed workflow moved to `code-review-workflow`. Load that skill before any review and pass applicable requirements to review agents.

## Code Style & Languages

The detailed rules moved to `engineering-practices`. Load that skill before implementation or review.

## Platform & System Design

The detailed rules moved to `engineering-practices`. Load that skill before architecture or system-design work.

## GitHub CLI & API

The detailed rules moved to `github-operations`. Load `gh-axi` first and `github-operations` second for every GitHub operation.

## GitHub Actions Best Practices

The detailed rules moved to `actions-security`. Load that skill before changing or reviewing workflow files or action metadata.

## Git & Version Control
- Before coding, list the change as small steps. Each step does one thing.
- Make one commit for each step. Don't start the next step until the current step works.
- When a step changes behavior, include its tests in the same commit. Tests stay optional under the `relaxed` profile.
- Keep refactors, renames, and behavior changes in separate commits.
- Name what changed in the summary line. If the summary needs "and", split the commit.
- Commit messages should be clear and descriptive with a summary line and body when needed
- Always include the Co-authored-by trailer for Copilot: `Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>`
- Always include a `Signed-off-by` trailer in commit messages (use `--signoff` flag) to satisfy DCO checks
- Use `--ff-only` for pulls to avoid unexpected merge commits
- Don't commit secrets, credentials, or tokens into source code

## Excel & Report Generation

The detailed rules moved to `spreadsheet-report-generation`. Load that skill for spreadsheet or generated-report work.

## Writing Style

**Write all prose to the ASD-STE100 Simplified Technical English standard.** This includes PR descriptions, documentation, reports, status updates, and terminal responses. Follow the standard's writing rules and approved vocabulary.

Use active voice, consistent terms, and explicit references. Keep instructions at 20 words or fewer. Keep descriptive sentences at 25 words or fewer. Preserve exact code, quotations, commands, identifiers, legal text, and required template language.

Use the applicable specification and approved dictionary to resolve questions. If either reference is unavailable, state the limitation when relevant. Don't silently substitute a smaller set of style preferences.

### Validation guidance

Before external publication, run `validate-style`. Its checks supplement the standard; passing the linter doesn't establish full compliance. Claim formal compliance only after verification against the applicable specification and approved dictionary.

### Voice & Tone
- Use a **conversational, direct tone** - not corporate or stiff. Write like talking to a peer, not lecturing.
- **Be a relatable human** - share honest experiences and frustrations ("I was too tired to understand it") without being self-deprecating. Vulnerability about learnings builds trust; putting yourself down undermines it.
- Use "we," "you," and "let's"; prefer first-person plural for team/company perspective. Use "I" when sharing personal experience or motivation.
- Be **enthusiastic without overdoing it** - phrases like "we're excited to" are fine, but let energy come through naturally
- **Lead with empathy** - describe the reader's pain point before presenting the solution. Frame tools as responses to real frustrations, ideally ones you've felt yourself.
- Be **inclusive and community-oriented** - invite participation ("leave a comment," "tell me," "contact me")
- **Warm closings** - end with something human ("I hope this helps you during an incident") not something corporate ("This is for you. Let's make it as useful as possible")

### Structure & Flow
- **Lead with the ask (BLUF)** - for proposals, requests, and recommendations where I want a decision or action, put the ask in the first or second paragraph. State what I want to do, then explain why. Don't bury the recommendation under context, data, or background. This applies to Slack messages, issue comments, review replies, emails, and short decision docs.
- **Problem-first framing** - for PR descriptions, blog posts, docs, announcements, retros, and any educational or narrative writing, open by describing the problem or challenge, then introduce the solution. Never lead with the tool itself. PR descriptions should follow `## Why` → `## What changed` → `## Testing` → `## Rollout` (matches the PR template rule above).
- **Short paragraphs** - rarely more than 4-5 sentences. Prefer punchy blocks over walls of text.
- **Progressive disclosure** - start with "why it matters," then "how it works," then "how to set it up." Conceptual first, tactical second.
- **Concrete examples over abstract explanations** - use specific scenarios to ground concepts (e.g., "Imagine you've discovered a high-risk security vulnerability and nobody is responding")
- **Working code samples** - always include copy-paste-ready YAML/code with inline comments. Examples should be complete and functional, not pseudocode.

### Language Patterns
- **Active voice** - "We developed this" not "This was developed." This includes avoiding **agentic passive voice** - when the actor in a sentence is a model, it's still passive. Say `I made an error in the writeup` not `Claude made an error in my writeup.` The human is the subject; the tool is the tool.
- **Plain language** - write so the reader doesn't need a dictionary nearby. Avoid jargon when possible. Explain acronyms on first use (e.g., "Open Source Program Office (OSPO)"). Prefer "scroll through the sections to find what alerted you" over "locate the relevant SLO group."
- **Define specialized terms through the actual flow** - explain what the system does before naming the concept. Define the term in one direct sentence, add a concrete example when useful, and state what the term does not mean when confusion is likely. Preserve exact identifiers only after the reader understands the concept.
- **Narrative over mechanical** - describe what happened and why, not just what changed. "After using it during an incident, I realized..." beats "The following changes were made."
- **Concise and direct** - say it in fewer words. Cut filler phrases, redundant explanations, and anything the reader can already see. If a table or link already has the info, don't repeat it in prose.
- **Grounded claims** - cite specific data or sources when making assertions
- **Bookend with CTAs** - end articles/posts with a clear call to action: check out the repo, open an issue, try it out. Never just fade out.
- Use **bridge sentences** to connect sections - "To address this," "That is why," "Now that we have covered"
- Vary greetings and openings; don't default to "Hey team" every time

### Formatting Preferences
- **H2 headers as questions or action phrases** - "How does it work?", "Understanding the report", "Try the tool"
- **Bulleted lists** for features or use cases; keep items parallel in structure
- **Bold for key terms** on first mention, e.g., "**time to first response**", "**innersource contribution percentage**"
- **Inline links always** - use `[descriptive text](url)` not raw URLs. Link text should describe the destination ("the [dashboard](url)" not the literal `click [here](url)`). This applies to discussion posts, PR descriptions, Slack messages, and documentation.
- **Inline code** for technical references: repo names, file names, environment variables in backticks
- Screenshots should include descriptive alt text and context about what the image shows

### Reports & Evaluations
- Use real names, not handles, when referring to people in narrative text
- Back up qualitative assessments with specific evidence (links to PRs, issues, etc.)
- Use `[PLACEHOLDER]` tags for subjective items that only I can fill in
- Rating language: "Above expectations" / "Meets expectations" / "Below expectations", not "Exceeds" or "Does not meet"
- When referencing GitHub artifacts, always include a clickable link

### Content Philosophy
- **Build in public, share what works** - frame internal tools as gifts to the community
- **Empower, don't prescribe** - position tools as enabling the reader rather than telling them what to do
- **Show real impact** - include screenshots of actual output, real example reports, and production configurations
- **Acknowledge trade-offs** - don't oversell. Mention when something requires setup effort or has limitations.
- **Lift others up, not yourself** - avoid sounding boastful. The goal is to help the reader, not to impress them. Don't cite personal stats or scale to sound impressive.

### Hard Rules

These rules are subject to the preservation requirement in [Writing Style](#writing-style).

- **Use natural contractions in prose**: write `I'll` instead of `I will`. Preserve exact quotations, code, commands, required template text, and legal text.
- **Describe an empty quantity without "zero"**: write `There were no test failures`, `None failed`, or `There were not any failures` instead of `There were zero test failures`.
- **Combine repetitive sentence openings** when one clear sentence can express the same actions. Prefer `I'll go get some bread and eat it` over a sequence of short sentences that each begin with `I'll`.
- **Never use em dashes** (the long dash character). Rephrase using a comma, period, parentheses, or restructure the sentence. Do not substitute a spaced hyphen ( - ), which is also flagged (see the next rule).
- **Never use a dash as sentence punctuation**: a hyphen or en-dash with spaces around it standing in for a comma, colon, or parenthetical pause (e.g., `our diff is dashboard only, so these are master drift - they came in`). Rephrase with a comma, period, parentheses, or sentence restructure. Word-joining hyphens with no surrounding spaces are fine ("runner-up", "well-known"). The `validate-style` linter blocks the spaced-dash pattern.
- **Use "consistency" instead of `idempotency`** and **"consistent" instead of `idempotent`** in all written content (PRs, reviews, discussion posts, documentation, comments, etc.). These terms are more accessible to broader audiences. The `validate-style` linter blocks every form of the word outside code spans and URLs.
- **Never use "per" to mean "according to" or "based on"** in any written content. Replace with "based on …". Examples: `per my last email`, `per the docs`, `per the PR description`, `per Andi's recommendation` are all not allowed; use "based on my last email", "based on the docs", etc. "Per" as a unit/rate (e.g., "3 errors per second", "one point per comment", "one test file per module") is fine.
- **Never use "This PR / This change / This commit" as a sentence subject** in PR descriptions, review replies, or commit messages. Write in first person instead: "I added retry logic", not "This PR adds retry logic". This is the same rule as the active-voice / first-person guidance in **Pull Requests** above, but called out here because I have repeatedly seen it slip through. The `validate-style` linter blocks this pattern.
- **Never lead a bullet with a bare past-tense action verb** ("Added X", "Removed Y", "Inspected Z") in PR descriptions or status updates. Rewrite in first person ("I added X", "I removed Y"). The `validate-style` linter blocks this pattern in bullets specifically.
- **Lint drafts before posting**: run the `validate-style` skill (see the **Copilot Skills** section above) on any text destined for GitHub or Slack.

### Worked Examples
Concrete good/bad pairs for the situations I correct most often. Match the pattern, not just the rule. When in doubt, mimic the "Use" column.

**PR description opening (problem-first, first person):**
- Avoid:
  > This PR adds retry logic to the webhook handler. The change uses exponential backoff with jitter.
- Use:
  > Webhook deliveries to the payments service are dropping 3% of events when the upstream is degraded, with no retry path. I added exponential backoff with jitter so transient failures recover automatically.
- Why: leads with the user-visible problem and quantifies it, then names the fix. Uses "I added" instead of "This PR adds."

**Slack proposal or request (BLUF, lead with the ask):**
- Avoid:
  > Hey team, sharing some context on the rate limiter rollout. We've been seeing variance across regions, the SLO is currently set at 99.5%, and there's been discussion about whether to raise the threshold. [several more paragraphs] ... so I'd like to raise the threshold to 99.9%.
- Use:
  > I'd like to raise the rate-limiter SLO from 99.5% to 99.9%. Context below.
  >
  > [supporting detail]
- Why: the ask lands in the first sentence. Skim-readers can decide whether to engage without parsing the full message.

**PR review reply (gratitude first, then what was addressed):**
- Avoid:
  > I addressed both points. Fixed the off-by-one in the loop bound and renamed the helper. Thanks for the review.
- Use:
  > Thanks for the review! I addressed both points: fixed the off-by-one in the loop bound in [SHA] and renamed the helper in [SHA].
- Why: opens with appreciation (see Pull Requests rule above), then specifies which commits address which feedback. Makes it easy for the reviewer to verify.

**PR review comment (additive, one point per comment, hedge unverified claims):**
- Avoid:
  > This is broken. The retry loop will spin forever if the upstream returns 500, and also the variable name is confusing, and I think the test should mock the clock.
- Use:
  > I believe this loop can spin indefinitely when the upstream returns 500, since the break condition only fires on 2xx. Worth adding a max-retry guard?
  > ```suggestion
  >     for attempt in range(MAX_RETRIES):
  > ```
- Why: one actionable point per comment. Uses "I believe" because the claim depends on call-site behavior the reviewer has not directly tested. Includes a suggestion block (posted as a top-level code fence in the PR comment body, not nested in a blockquote like the illustration here) so the fix is one click away. Drops the unrelated naming and test concerns into separate comments.

**Status update about your own work (own the output, no AI disclaimers):**
- Avoid:
  > Here's the draft, take it with a grain of salt since AI wrote most of it.
- Use:
  > Here's the draft. Please review the rollback section.
- Why: I own the artifact regardless of how it was produced. AI assistance is not a disclaimer that weakens confidence in the result.

**Reporting an error you made (no agentic passive voice):**
- Avoid:
  > `<model>` made an error in the writeup: the latency number was off by 10x.
- Use:
  > I made an error in the writeup: the latency number was off by 10x. Corrected in [link].
- Why: I am the actor. The model is the tool. Saying the model "made" or "wrote" something subtly transfers accountability away from the human.

**Public-context references to internal work (no internal repo names in public):**
- Avoid:
  > We hit this same bug in example-org/internal-payments-service last quarter, see [link to private issue].
- Use:
  > We found the same bug in a private internal service last quarter. We fixed it by [brief description of the fix].
- Why: public repos, discussions, and conference talks can be read by anyone. Anonymize internal repo names and link only to public artifacts.

**Quantified impact in PR descriptions:**
- Avoid:
  > This should make the dashboard faster.
- Use:
  > p95 dashboard load drops from 2.4s to 0.9s in local benchmarks (n=50). I'll watch the [production p95 panel](link) for one business day after merge to confirm.
- Why: reports measured latency and links to the monitoring plan. Follow the impact rule in [Pull Requests](#pull-requests).

## File & Project Organization

The detailed rules moved to `engineering-practices`. Load that skill before changing project structure.

## macOS Environment
- I run macOS; use macOS-compatible commands (e.g., `open` not `xdg-open`, `pbcopy` for clipboard)
- For scheduled tasks, prefer **launchd** plist over crontab
- My repos live in `~/repos/`

---

## My Open Source GitHub Actions: Shared Patterns

The detailed rules moved to `open-source-actions-maintenance`. Load that skill for the named repositories and shared architecture.

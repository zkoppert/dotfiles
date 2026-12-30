---
name: record-demo
description: This skill should be used AFTER code changes have been reviewed and tested in a Codespace, and BEFORE drafting the PR, to record a demo of the change and capture before/after images. It drives Playwright against a Codespace-forwarded app to screenshot the baseline branch and the feature branch, records a before/after video walkthrough (preferred), narrates every demo video in Zack's AI voice, saves artifacts in a standard per-branch layout, and writes the `demo` marker that gh-guard's `gh pr create` gate requires. Also triggered when the user asks to "record a demo", "capture before/after", "make a demo video", "narrate the demo", "add a voice over", or "screenshot the change in a codespace".
---

# record-demo: capture a before/after demo before opening a PR

Zack's staged change workflow is: plan, multi-model review the plan, draft changes
locally, multi-model review the code, test in a Codespace, **record a demo and
capture before/after images**, draft the PR with a multi-model review of the PR
description, then push and open a draft PR without separate human approval.
Human review follows on the draft. The repository quality profile controls which
checks are required. This skill owns the demo-and-before/after step.

The output feeds the `demo` marker that gh-guard gates on. `gh pr create` stays
blocked until `<branch>/demo.md` exists (see the `pr-marker` helper below), so
running this skill is what unblocks that part of the gate.

## When to invoke

Run this once the change is reviewed and verified in a Codespace, before writing
the PR description. Two paths:

- **Visual surface** (UI, a rendered report, a CLI with meaningful output): record
  a before/after **video walkthrough** (preferred), plus matching before/after
  stills for the PR table.
- **No visual surface** (pure backend, config, workflow, or refactor with no
  user-visible output): record an explicit `N/A` justification plus an alternative
  visual aid (a before/after table, a mermaid diagram, or captured terminal
  output). The gate still requires the marker; it just documents why there is no
  screen recording. This matches the "acknowledge harness gaps explicitly" rule.

## Prerequisites

- The change is already reviewed (plan + code markers) and tested in a Codespace.
- Playwright MCP browser tools are available (`browser_navigate`,
  `browser_take_screenshot`, `browser_snapshot`, `browser_resize`, ...).
- `pr-marker` is on PATH (installed to `~/.local/bin`), or call it at
  `~/repos/dotfiles/bin/pr-marker`.
- The `validate-pr-with-codespace` skill is available. Reuse its Codespace
  lifecycle and app-bringup playbook instead of inventing a second startup flow.
- The `ui-screenshot-presentation` skill is available. Use it when presenting
  captured UI in the PR description.

## Step 1: scaffold the artifact layout

```bash
# Creates the per-branch artifacts directory and prints a fill-in marker template.
python3 ~/.copilot/skills/record-demo/scaffold.py init
```

Artifacts live next to the review markers, in the per-branch directory under
`<git-dir>/copilot-pr-review/<branch>/demo.artifacts/`. Save before/after images
and any video there so the paths in the marker stay stable and never get
committed into the working tree.

Suggested filenames inside that directory:

- `before-<view>.png`, `after-<view>.png` (one pair per view you are changing)
- `demo.webm` (before/after screen recording, **preferred**)

## Step 2: bring up fresh, complete environments

Invoke `validate-pr-with-codespace` and follow its current lifecycle and bringup
instructions. For a Proxima New Review Lab deployment, also load `proxima-review-lab`
and follow its serialized deployment and duplicate-command safeguards. In particular:

- Create a fresh Codespace on the exact feature ref. Do not reuse an unrelated or
  previously shut down Codespace.
- Use the repository's documented full-stack command. For `github/github`, this
  means the UI-enabled path from the monolith playbook, not a Rails-only server.
- Run the feature-specific setup scripts and enable the required feature flags.
- Confirm every required service is healthy before opening Playwright. A page
  returning 200 is insufficient when its JavaScript, CSS, manifest, database,
  git backend, or sibling service is unavailable.
- Give long validation and demo sessions enough idle time to finish. If a
  Codespace restarts, rerun the complete readiness gate before continuing.

For the **before** shots, use a separate fresh Codespace on the base ref or a
known-good deployed baseline. Record both refs and commit SHAs. Keep the viewport,
route, fixture data, feature flags, and service topology identical.

### Run the HTTP asset preflight

Before Playwright capture, run the reusable preflight against each environment:

```bash
python3 ~/.copilot/skills/record-demo/preflight.py \
  --url "http://github.localhost/<route>" \
  --expect-text "<stable text unique to the page>" \
  --require-frontend \
  --require-image
```

Use the URL recommended by `validate-pr-with-codespace`; do not assume a
`*.app.github.dev` URL is usable by headless Chromium. Omit `--require-image`
only when the intended page genuinely has no images. The preflight fails when
the page does not render, expected text is absent, frontend assets are missing,
or a discovered required asset returns an error.

Save the successful output for both base and feature environments in the demo
artifacts directory as `before-preflight.txt` and `after-preflight.txt`.

## Step 3: capture before/after with Playwright

Drive the browser MCP tools against the forwarded URL. Keep the viewport and route
identical across before and after:

1. `browser_resize` to a fixed size (for example 1280x800) so both shots match.
2. `browser_navigate` to the route under test.
3. `browser_snapshot` to confirm the page rendered the state you intend to show.
4. Check the browser console and failed network requests. Any failed JavaScript,
   CSS, manifest, image, or API request blocks capture until explained and fixed.
5. Run this image-health check with `browser_evaluate` and require an empty result:

   ```js
   Array.from(document.images)
     .filter(image => image.offsetParent !== null)
     .filter(image => !image.complete || image.naturalWidth === 0)
     .map(image => image.currentSrc || image.src)
   ```

   This catches missing avatars and user icons that an HTTP 200 cannot detect.
6. `browser_take_screenshot` and save into the artifacts directory with the
   `before-*` / `after-*` names above.

Repeat for each meaningful view. Look at each screenshot before moving on, following
the "use vision for visual work" rule; do not assume the capture is correct. Reject
screenshots with missing CSS, broken icons, placeholder error pages, loading
spinners, dev overlays, or a different route/state than the matching image.

After capture, load `ui-screenshot-presentation` before composing annotated figures
or before/after artwork. Preserve each authentic capture and style only its
surrounding presentation.

### Environment fingerprint

Before recording, write these facts into the demo marker:

- Codespace name, repository, branch/ref, and commit SHA for base and feature.
- Start command and required supporting services.
- Feature flags and fixture/setup scripts.
- URL, route, viewport, and fixture identity.
- HTTP preflight result, browser console result, failed-request count, and broken
  visible-image count.

If the full page cannot render and you switch to a fragment or synthetic harness,
stop and ask Zack before capture. A fragment without production CSS or avatars is
not equivalent visual evidence for a full-page change.

### Preferred: a recorded before/after video walkthrough

A before/after video is the preferred demo deliverable, so record one whenever the
change has a visual surface. The browser MCP captures stills, so record the
walkthrough with a Playwright script with `record_video_dir` set to the artifacts
directory, either locally against the forwarded URL or inside the Codespace.
Capture the before state (base branch) and the after state (feature branch) in the
same flow, or record one pass per branch and keep both:

```python
# playwright install chromium  (once)
from playwright.sync_api import sync_playwright

URL = "http://localhost:3000/<route>"
OUT = "<artifacts-dir>"  # from: pr-marker artifacts-dir demo

with sync_playwright() as p:
    browser = p.chromium.launch()
    context = browser.new_context(
        viewport={"width": 1280, "height": 800},
        record_video_dir=OUT,
    )
    page = context.new_page()
    page.goto(URL)
    # ... drive the flow you want to demo ...
    context.close()  # video is flushed to OUT on context close
    browser.close()
```

## Step 4: narrate every demo video in Zack's AI voice

Every demo video gets a voice-over in Zack's own voice, made by AI from one
short sample that already exists. Do not ask him to record lines. Do not use a
built-in system voice or any other voice. Stills-only and `N/A` demos need no
narration.

Narration runs only on Zack's Mac, where the sample is. If you recorded the
video in a Codespace, copy the video there first.

### Privacy rules for the sample

- The only sample is in `~/Library/Application Support/infinitary/own-voice/`.
- Never copy, upload, commit, print, play or transcribe it.
- The voice and check models run locally with the network off.
- Commit no audio and no transcript. Keep audio in the demo artifacts directory.
- Zack posts the narrated video. Do not post or upload it unless he asks.

If the sample is missing, stop and tell Zack. Do not record or borrow another.

### Write the script the way Zack talks

Write one line for each scene, in a plain text file.

- Open with what you are showing and why it matters, before how it works.
- Don't assume the viewer saw an earlier demo.
- Say what you are doing as you do it: "I'll go ahead and open up a PR".
- Link ideas with "So", "And then" and "Now".
- Explain why, in whole sentences. For example: "If you hover over one of the
  dots, it shows you why that aspect of the PR is rated that way."
- Say "PR", not "pull request".
- No clipped instructions and no list of features.

Check every claim against the code or the page before the AI reads it. When a
line talks about a thing, show that thing on screen, not only a diagram of it.

### Read the script

```bash
~/.local/share/uv/tools/mlx-audio/bin/python \
  ~/.copilot/skills/record-demo/narrate.py script.txt <artifacts-dir>/narration
```

It writes `line1.wav`, `line2.wav` and so on, and transcribes each one to check
the words. A rerun first removes the `lineN.wav` files of the earlier run, and
leaves other files. It exits 1 when a line differs. Read what it heard. If a word
is wrong or missing, reword the line and rerun. The checker writes many numbers
as digits, so write them that way in the script, such as `800` and not "eight
hundred".

The run needs about 7 GB of memory. It takes about two minutes for four lines,
and longer on a busy computer.

### Fit the pictures to the voice

Cut each scene from the original footage to the length of its line, with 0.35 s
before the voice and 0.3 s after it. Do not freeze a frame to fill time. For one
scene that starts at `START` seconds in `demo.webm`:

```bash
LEN=$(ffprobe -v error -show_entries format=duration -of csv=p=0 line1.wav)
SCENE=$(echo "$LEN + 0.65" | bc)
ffmpeg -v error -ss "$START" -t "$SCENE" -i demo.webm -i line1.wav \
  -filter_complex "[1:a]adelay=350:all=1,apad,loudnorm=I=-16:TP=-1.5,aresample=48000[a]" \
  -map 0:v -map "[a]" -r 30 -c:v libx264 -pix_fmt yuv420p -c:a aac -ac 1 \
  -t "$SCENE" scene1.mp4
```

Join the scenes with `ffmpeg -v error -f concat -safe 0 -i scenes.txt -c copy demo.mp4`,
where `scenes.txt` has one `file 'scene1.mp4'` line per scene.

You cannot listen. Check the transcript, the length and the volume, and ask Zack
to judge the sound. Never start a clip in the middle of the story. If a card or
page limits clip length, split at scene ends and also attach the whole video.

### Show the script and disclose the AI voice

Every demo card, PR description or message that carries the video must show the
script and say: "The voice-over is AI-generated from my own voice." Add the same
two things to the demo marker.

## Step 5: write the demo marker

Assemble a short summary that references the captured artifacts, then write it
through `pr-marker` so it lands at the exact path the gate checks:

```bash
python3 ~/.copilot/skills/record-demo/scaffold.py init > /tmp/demo-marker.md
# edit /tmp/demo-marker.md: fill the before/after table and video note
pr-marker write demo /tmp/demo-marker.md
```

The marker is also a draft of the before/after block for the PR description, so it
does double duty. Reuse the same table and image references when you write the PR
body.

### No visual surface

```bash
python3 ~/.copilot/skills/record-demo/scaffold.py na \
  "Pure config change with no user-visible surface." \
  --alt "Before/after of the rendered config table is included in the PR body."
```

That writes a valid `N/A` demo marker (with the required alternative-aid line) and
satisfies the gate.

## Step 6: verify the capture

```bash
python3 ~/.copilot/skills/record-demo/scaffold.py check
```

`check` confirms the demo marker exists and, for a visual demo, that the artifacts
directory holds at least one matched, non-empty `before-*` and `after-*` image pair.
It also warns when a visual demo has no before/after video, since a recording is the
preferred deliverable. For an `N/A` marker it confirms the justification records an
alternative visual aid. Fix any gap it reports before moving on to the PR description.

## After this skill

Continue the workflow: write the PR description (reusing the before/after block),
run the multi-model review of the PR description and write the `pr-review` marker,
then push the working branch and run `gh pr create --draft ...` after required
checks pass. Don't wait for separate human approval. Keep the PR as a draft for
human review.

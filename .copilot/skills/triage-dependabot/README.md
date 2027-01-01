# Handle selected Dependabot updates

Notification-based discovery can miss dependency updates after someone clears the notification.
The scheduled runner scans the configured repositories directly.
Read [the operating guide](../../../docs/dependabot-automerge.md) for policy, security boundaries, alerts, and activation.

## Use the guarded runner

Use `~/.local/bin/triage-dependabot --dry-run` after installation.
For source-checkout validation, use `bin/triage-dependabot --dry-run`.
The private configuration must explicitly select organizations or exact repositories.
Missing, invalid, or empty scope stops processing.

The historical `triage_dependabot.py` module supplies shared parsing helpers and legacy regression tests.
Its command entrypoint refuses execution, so normal callers cannot bypass the repository-mode policy through the installed legacy command.

## Ask Copilot for reviews

With the optional `copilot_review` setting, the job asks Copilot once for each Dependabot commit in the listed organizations.
It waits up to two hours for the review before it merges.
Without the setting, it asks nobody.
See [Request Copilot reviews](../../../docs/dependabot-automerge.md#request-copilot-reviews).

## Understand reviewer isolation

The reviewer uses fresh `COPILOT_HOME`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, and `XDG_DATA_HOME` directories.
It doesn't pass `GH_TOKEN`, `GITHUB_TOKEN`, or parent tool-permission settings to the reviewer.
If configured, `COPILOT_GITHUB_TOKEN` remains available for Copilot authentication.
Standard proxy and certificate variables also remain available.
The wrapper uses `DEPENDABOT_WORKER_STARTED` to record startup and `DEPENDABOT_FAILURE_REPORTED` to confirm failure-report persistence.
`DEPENDABOT_FALLBACK_ALERT_SENT` records an emergency notification when report storage fails.
Across runs, `dependabot-automerge.outage.json` beside the report records which failure kinds already sent a fallback alert.
Each kind sends one alert until a run with no errors delivers the recovery line, which clears the record.
While a GitHub-unreachable fallback alert is out, runs that still see network errors and return no decisions skip the help-gist publish.
Each alert, including the recovery line, goes through the local `job-alert` router when it is installed.
The [operating guide](../../../docs/dependabot-automerge.md#route-alerts-through-job-alert) describes the routes and the Mac fallback.
The wrapper removes all internal receipts when the invocation ends.
A standard-library helper can report startup failures before third-party Python packages become available.
The reviewer invokes `/opt/homebrew/bin/copilot` with a fixed system tool path, not the parent's executable search path.
All model tools are disabled, and untrusted dependency code never executes locally.

## Run the regression tests

From the source checkout:

```bash
gh cfs -- uv run --no-project --python /opt/homebrew/bin/python3 \
  --with PyYAML==6.0.3 --with ruamel.yaml==0.18.16 --with packaging==26.4 --with pytest -- \
  python -m pytest scripts/test_dependabot_automerge.py \
  scripts/test_dependency_review.py scripts/test_dependabot_alerts.py \
  scripts/test_dependabot_api.py scripts/test_dependabot_scope.py \
  scripts/test_dependabot_copilot.py \
  test_triage_dependabot_wrapper.py .copilot/skills/triage-dependabot/tests.py
```

The operating guide also documents the opt-in real-CLI security test.
Run that test before installation or activation and after Copilot CLI upgrades.
The local release installer enforces it and records the validated CLI version.

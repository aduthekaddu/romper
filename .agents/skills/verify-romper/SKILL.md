---
name: verify-romper
description: Verify romper changes through its CLI and existing smoke and proof scripts. Choose no-host checks or real Ubuntu host proof, exercise the affected features, and prepare sanitized PR evidence.
---

# Verify romper

Read `AGENTS.md`, [ARCHITECTURE.md](../../../ARCHITECTURE.md), and the affected slice in the [v2 plan](../../../docs/plan.md) or [v1 slice record](../../../docs/archive/v1-plan.md). Read [the v1 decisions](../../../docs/decisions.md) for current behavior's design choices. For the fast lane, also read the [trial guide](../../../docs/fast-lane.md). Use romper's CLI, `remote/host-diff.sh`, and the existing scripts in `tests/`. Do not build another CLI.

## Choose the proof level

| Change | Required proof |
| --- | --- |
| v1 slice 1, prose, or skill instructions with no runtime change | Level 1. Check referenced commands and files too. |
| Node, installer, ownership, firewall, Access, stream, desktop, catalog, or backup behavior | Level 1 and Level 3 for every affected feature. |
| MCP | Level 1 and the [MCP Level 3 recipe](features/mcp.md). |
| Usage | Level 1 and the [usage Level 3 recipe](features/usage.md). Local proof supplements live checks. |
| Wall and pushes | Level 1 and the [wall Level 3 recipe](features/wall.md). Local proof supplements live checks. |
| Fast lane | Level 1 and the [fast lane Level 3 recipe](references/planned-slices.md#v1-slice-8-webrtc-fast-lane). |
| v2 slice 1 (multi-agent catalog, sign-in checks, and hooks) | Level 1 and the [v2 slice 1 proof gate](references/planned-slices.md#v2-slice-1-multi-agent-catalog-sign-in-checks-and-hooks). |
| v2 slice 2 (human desktop MCP, per-agent displays, and session recording) | Level 1 and the [v2 slice 2 proof gate](references/planned-slices.md#v2-slice-2-human-desktop-mcp-per-agent-displays-and-session-recording). |
| v2 slice 3 (cloud-agent run manager and live steering) | Level 1 and the [v2 slice 3 proof gate](references/planned-slices.md#v2-slice-3-cloud-agent-run-manager-and-live-steering). |
| v2 slice 4 (draft pull request publisher and bot triggers) | Level 1 and the [v2 slice 4 proof gate](references/planned-slices.md#v2-slice-4-draft-pull-request-publisher-and-bot-triggers). |
| v2 slice 5 (operational alerts, persistent backup status, and web wall) | Level 1 and the [v2 slice 5 proof gate](references/planned-slices.md#v2-slice-5-operational-alerts-persistent-backup-status-and-web-wall). |

Level 1 proves local checks. It cannot establish live Access, installed apps, timers, an external backup, or isolation on the shared host. A local restic proof adds useful coverage but never replaces Level 3. When a change crosses slices, cover each affected row in the [feature map](features/README.md).

## Privacy and host ownership

Use only `HOST`, `HOSTNAME`, `TAILNET_HOST`, `TOPIC`, and `example.com` for private connection values in instructions and reports. For this checkout, resolve `HOST` through the existing SSH alias `romper`. Do not print SSH configuration or its resolved address.

Never paste real IP addresses, emails, tokens, personal paths, or values from `romper.toml` or `/etc/romper/secrets/` into tool output, logs for publication, screenshots, or PR comments. Keep secret entry in your private, unrecorded terminal. Keep credentials on the host. Do not run `set -x`, print environment variables, or record setup prompts. Parse private values inside the host process and emit only explicit assertions. Do not capture the key shown by `backup save-key`.

Raw host snapshots, API replies, journals, and desktop captures can contain private data. Redirect them to private evidence files before a tool displays them. Publish only reviewed, sanitized copies. Replace private addresses with `HOST` or `HOSTNAME`, and email domains with `example.com`. Omit credentials entirely. A passing secret scanner does not prove privacy.

On the host, touch only what romper created. Preserve unrelated packages, services, sockets, firewall rules, AppArmor profiles, apt files, and Tailscale configuration. Never broaden an allowlist to hide a failure. A `romper-*` name alone does not establish ownership. Consult romper's ownership records before mutations.

## Launch

Run all snippets from the repository root unless marked `[host]`. The CLI is short-lived. There is no Mac server to start.

Level 1 needs uv, ShellCheck, gitleaks, and restic on PATH, at the versions documented in `CONTRIBUTING.md`. If that file moves, change this pointer in the same edit. Run `uv sync --locked` once, then `uv run --locked romper --help` and `[mac] ./setup --help`. Every drive starts a new CLI process.

For Level 3, use one authorized Ubuntu 24.04 x86_64 host. Acquire exclusive use of its desktop before input or resize tests. Separate worktrees do not isolate the shared `:77` desktop, pointer, app state, system services, or backup schedules. Run smoke scripts serially.

For a fresh or runtime-changed deployment, start the [host session](references/host-session.md) before `[mac] ./setup HOST`. Setup reads the existing gitignored config, builds and copies this checkout, then installs it. You supply missing credentials privately. Do not deploy for a docs-only proof. A static `--version` is not proof that the host contains this PR's code. The host records no commit, so record the Mac checkout SHA and the installed wheel version, and compare installed files when the change is runtime-relevant.

Ready means the doctor passes and the affected feature's preconditions hold. Missing host, SSH access, credentials, consent to drive the desktop, or implementation means **BLOCKED**. State the missing prerequisite and stop that Level 3 path. Do not substitute a mock or claim the slice passed.

## Doctor

Run this read-only check first, and again whenever readiness is uncertain. Capture diagnostics privately as shown in the host session.

```sh
# [mac]
ssh -o BatchMode=yes -o ConnectTimeout=10 romper 'sudo -n true && test -x /opt/romper/bin/romper && . /etc/os-release && test "$ID" = ubuntu && test "$VERSION_ID" = 24.04 && test "$(uname -m)" = x86_64 && /opt/romper/bin/romper --version'
```

For desktop work, run `[host] systemctl is-active --quiet` separately for `romper-desktop.service`, `romper-stream.service`, and `romper-firewall.service`. Require desktop and firewall to succeed. Stream must be active before a stream or apps drive. If you left it stopped, follow the [node lifecycle precautions](features/node.md). A single invocation with several names succeeds when any one is active. For backup, use the prerequisites in [backup](features/backup.md). Do not repair a shared instance by restarting unrelated services.

## Drive

Level 1, with no host, runs the real repository target and preserves its exit code.

```sh
umask 077
mkdir -p .proof
chmod 700 .proof
set -o pipefail
make check 2>&1 | tee .proof/make-check.log
```

Require ShellCheck, Ruff lint, Ruff format, pytest, and full-history gitleaks to pass. Check the pytest summary for skips. Missing restic means backup integration coverage is incomplete even if pytest exits zero. CI runs the same target. Read its result at the final PR head.

For Level 3, start the [host session](references/host-session.md), run the relevant [feature recipes](features/README.md), complete their cleanup, and finish the session. Every host recipe, including a failed attempt, gets before and after snapshots from `remote/host-diff.sh`.

## Evidence

Record the final head SHA, feature IDs, actual commands, exit codes, and resulting state. Pair each action with an independent readback. A screenshot of a final desktop alone cannot prove input worked. Mocks do not prove a live boundary.

Keep evidence in a private, gitignored `.proof/` directory. Use a fresh directory per run. Keep it after cleanup. Never commit proof, create a proof branch, or print raw private files. Attach sanitized evidence as a PR conversation comment. Attach reviewed screenshots whenever visible behavior changed. Inspect screenshots for account names, emails, URLs, terminal scrollback, and sign-in state before posting.

The comment contains the following, filled with observed results rather than copied success claims.

```text
Verification at <full head SHA>
Scope and feature IDs
Level 1: exact command, exit code, complete sanitized make-check output
Level 3: exact commands, exit codes, deployed revision or existing-install limitation
Readbacks: Access assertions, window or marker checks, digests, timer/journal results as applicable
Host diff: comparison exit code and ownership verdict, plus reviewed sanitized changes
Evidence: sanitized screenshots and result attachments for the exercised paths
Cleanup: run-created processes and scratch state removed; evidence retained
Verdict: PASS, FAIL, or BLOCKED for each affected feature
Unmet requirements: list each unrun step and why; partial proof is INCONCLUSIVE
```

Use the repository's PR tool or `gh pr comment --body-file` with a prepared, reviewed file. When the PR tool cannot upload images, check `gh pr comment --help` for `--attach`. If supported, use `gh pr comment PR --body-file REPORT --attach 'IMAGE#ALT TEXT'`. Fetch the posted comment and require a remote attachment URL before reporting publication. Do not paste raw JSON, configuration, HTTP headers, Tailscale status, journals, or process command lines. Do not mark the PR ready or merge it as part of verification.

## Cleanup

Close only the browser contexts, SSH connections, and proof windows created by this run. Track any extra process by PID. Never kill by process name or close your windows. The smoke scripts close their own browser and SSH connection on normal completion. After a failed run, verify these actually ended.

Remove only synthetic files whose creation this run recorded. Restore the original stream and schedule state if the recipe changed them. Keep restores until you have inspected them. Do not uninstall a shared host, remove apps, revoke existing tokens, or delete repository snapshots as generic cleanup. Finish with the after snapshot and comparison even on failure. Confirm the evidence directory still exists and contains the transcript and readbacks.

## Helpers and maintenance

This skill ships no new helper or CLI. Its levers are the repository's executable `setup`, `remote/host-diff.sh`, and Python smoke and proof scripts invoked through uv. Their exact invocations are in the feature map.

Use `/maintain-verification-skill` when runtime commands, proof requirements, or feature entry points change. Keep the map and recipes aligned with `docs/plan.md`.

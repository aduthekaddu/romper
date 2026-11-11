# Delivery, verification, and customer rollout

Status: proposed release plan for the [audit](README.md). This document defines future gates. It does not assert that the runtime changes or live proof have already passed.

## Definition of done

Each change has a reviewed deletion boundary, compatible observable behavior or a communicated deprecation, passing local checks, the repository-required live proof when runtime behavior changes, an independently verified installed revision, and a tested rollback. A net reduction in lines is useful only after these conditions hold.

Follow `CONTRIBUTING.md` and `.agents/skills/verify-romper/SKILL.md`. Work on separate feature/documentation branches and pull requests. Preserve private proof under `.proof/`; do not commit raw logs or screenshots. Use only documented placeholders in published evidence. Do not deploy a docs-only change to a host.

## Change sequence

These are change boundaries, not a request to implement everything in one pull request.

| Change | Scope and dependency | Owner role | Ready when |
| --- | --- | --- | --- |
| A | Adopt D4's narrower roadmap; review feature promises and compatibility inventory. | Product/release owner | Current versus proposed scope and supported upgrade window are recorded. |
| B | S1: deploy the tested locked runtime, retaining recovery artifacts. | Installer maintainer + release owner | Bundle equivalence, repeat setup, interruption, direct upgrade, and rollback pass on Ubuntu. |
| C | D2: delete alternate Codex quota scanner. | Usage maintainer | Integrated parser/ledger/sync parity and failure behavior pass. Independent of D1. |
| D | D3/S3: first remove bypassed CLI declarations, then migrate GUI sign-in interpretation and retire generic metadata. | App/catalog maintainer | Output compatibility and each distinct credential boundary are proven. Split into two PRs if needed. |
| E | D5/S4: extract common theme implementation. | Web maintainer | Built-wheel rendering, CSP, all themes, navigation, mobile and desktop proof pass. |
| F | D1 release R: deprecate and prepare legacy cleanup. | Installer/network maintainer + release owner | Fleet/cohort inventory and validated main-lane transition exist; migration survives direct upgrade. |
| G | D1 removal release and S2 stream/publication simplification. | Installer/network maintainer | Transitioned cohorts pass ownership-safe cleanup and main-lane/MCP proof; legacy support retained as required. |
| H | S5: persist sanitized backup outcomes without run-manager dependencies. | Backup/web maintainer | Recovery/status/read-permission and reboot/failure proof pass. Independent of F/G. |
| I | D6: remove redundant generated wiki, if confirmed. | Documentation/publication owner | Generator, unique content, reader links, redirects, and publication are accounted for. |

Named people and dates are intentionally not invented. Assign a responsible maintainer and reviewer before implementation. S1 and corrected sign-in semantics take precedence over cosmetic reduction; safe independent deletions need not wait for the fast-lane retirement.

## Compatibility inventory before destructive removal

The release owner records a small, sanitized table per supported cohort:

- Installed source/artifact revision, Python/runtime dependency manifest if available, oldest supported package/schema/config versions, and direct-upgrade paths.
- Fast-lane configuration and active/enabled/published state; main-lane and recovery-path availability; whether a customer transition is required.
- Actual consumers of CLI JSON, sign-in values, Python helpers, custom catalog recipes, and published wiki URLs.
- Known feature commitments from support/issues and the person accountable for the deprecation decision.

Use existing support/deployment records and bounded operator readbacks. Do not build a new telemetry agent or scan app home directories for adoption. An unmeasured cohort stays unknown. Do not infer nonuse from a missing support ticket or a default-off setting.

## Local and live proof matrix

`make check` is the shared Level 1 gate: ShellCheck, Ruff lint/format, pytest, and full-history gitleaks. Preserve its exit status and inspect skips. Check actual tool versions against `CONTRIBUTING.md`. Extra targeted tests diagnose an observed concern; they do not replace the full required gate.

| Change | Meaningful local proof | Required real-host proof before release |
| --- | --- | --- |
| Docs/roadmap/wiki | Level 1, referenced paths and commands, link/publication checks | No runtime deploy for prose. Verify external publication separately if D6 changes it. |
| Locked runtime | Install from verified bundle on supported Linux; graph inventory; no-index install; tampering/missing artifact; failure before switch; provenance | Node/setup Level 3 with before/after ownership diff; repeat setup; installed-file/revision readback; affected MCP, usage, web and stream recipes; tested rollback. |
| Quota deletion | Codex active/archive latest record, malformed/oversized lines, scan failure, freshness, unchanged events/coverage/quotas, sync round trip | Usage Level 3: supported populated records, parity under the same prices, private sync and scope rejection. No fabricated completeness. |
| Sign-in simplification | Distinct vendor results, false-presence regression, missing/offline helpers, bounded/safe reads, unchanged credentials and SQLite source | Apps/v2 Slice 1 Level 3 using test-authorized sessions; installed pins; actual status versus evidence; no credential mutation. |
| Shared theme | Installed-wheel resource rendering, nonce/CSP, storage blocked/invalid, retained page/API behavior | Wall and usage UI Level 3, plus local smoke at mobile/desktop sizes and all themes; reviewed screenshots. |
| Lane retirement/Serve simplification | Upgrade state matrix below, exact ownership, race tests, lifecycle and clamps | Fast-lane retirement + node/stream/MCP Level 3; main-lane fallback; unrelated Serve preserved; external routes and firewall readback. Benchmarking the retired lane is unnecessary unless the retirement decision is reopened. |
| Backup outcome | Atomic publication, permissions, failure without false success, crash/paused/unknown states, wall rendering | Backup and wall Level 3 on disposable/test-authorized Ubuntu, restore checksum, reboot and controlled failure, unchanged private secrets/repository permissions. |

The existing verification skill describes a fast-lane performance trial, not its removal. Update that recipe and its feature map in the retirement PR to use the cleanup/compatibility matrix here. Never keep advertising an obsolete keep-rule benchmark after removing the feature.

### Required fast-lane upgrade cases

| Starting state | Required outcome |
| --- | --- |
| Fresh host or never-enabled feature | No new trial resources; main lane and MCP work. |
| Enabled/active owned lane with a matching Serve record | Transition completed first; listeners stopped before protections removed; only owned fast entry/files retired. |
| Disabled lane but installed units/stale record | Safe cleanup with no reactivation, unaffected main lane/MCP. |
| Partially installed/interrupted cleanup | Retry converges; records retained until external changes/readbacks succeed. |
| Matching-looking route with no record | Refuse to adopt/remove it; report incomplete cleanup. |
| Changed owned route, invalid record, or unowned same-name unit | Preserve foreign/ambiguous resources; fail with a safe diagnostic. |
| Concurrent Serve writer / ETag conflict | Preserve competing configuration; no blind overwrite/retry. |
| Direct upgrade skipping compatibility release | Supported migration still works, or setup refuses before mutating anything with a documented supported path. |
| Uninstall after upgrade and a repeated uninstall/setup | No calls to a deleted CLI command; no damage to app homes, credentials, backups, MCP logs, or unrelated host configuration. |

## Baseline failures, skips, and evidence handling

Establish the baseline before attributing failures to a change. Use a private writable cache and temporary directory when the execution environment's default locations are restricted. A restore failure caused by ancestor ownership metadata in a sandbox needs an independently observed diagnostic and a rerun in an appropriate location; it does not justify weakening `--verify`, ownership checks, or recovery tests.

Missing Playwright/browser support, noninteractive privilege for permission regressions, or live Ubuntu access is a named coverage gap. A passing local target with skips is not complete live validation. For implementation work, run the browser recipes and privilege/recovery checks in an environment where they are meaningful; do not remove or globally skip tests to make the gate green.

Keep the exact source head, artifact digest, commands, return codes, skips, installed revision, before/after state, cleanup, and verdict privately. Share sanitized conclusions and reviewed attachments through the existing review workflow only when authorized. A constant package version, a mocked socket, or a final screenshot cannot prove the deployed revision or live isolation.

## Staging and rollout

1. Finish the concrete artifact, compatibility behavior, migration, rollback, and tests before requesting any final release approval required by the organization. Documentation review is not approval to change production.
2. Run on a disposable Ubuntu 24.04 x86_64 instance, then one explicitly authorized internal/test host with a known-good main lane and recovery channel. Use the repository doctor and exclusive desktop access for input tests. Collect before/after ownership diffs even after failures.
3. Record baseline main-lane availability, MCP success/authorization refusals, setup exit results, usage accounting, backup/restore outcomes, and web error behavior using existing diagnostics. Apply change-specific checks; no new monitoring platform is required.
4. Roll out first to transitioned low-risk customers who match the proven configuration. Observe for at least one normal usage/backup cycle relevant to the change; use a deliberate staging trigger for monthly checks instead of waiting a month or modifying customer schedules.
5. Expand to bounded cohorts only after the release owner reviews the observed results and remaining unknowns. Define cohort sizes and observation windows from actual deployment inventory. Do not invent percentages or assume central fleet automation exists in this self-hosted product.

Pause rollout on any lost browser access, unexpected listener or firewall exposure, token-scope/audit failure, changed unowned resource, credential modification, accounting divergence, restore failure, or unrecoverable setup. Expected conservative sign-in labels must be separated from actual app failures. Do not aggregate a failed security gate into an average success rate.

## Rollback and completion

Retain the previous verified runtime bundle, matching scripts/catalog, private pre-change configuration, ownership records, and any required database backup. Protect secrets using the existing host policy. A code rollback must not erase new ledger observations or restore old token hashes over a legitimate revocation.

Keep early changes schema-compatible where possible. Restore code and affected owned services first; if data format changes later require migration, specify and rehearse the exact backup/restore path in that PR. Do not promise a downgrade can read a new schema without testing it.

For fast-lane retirement, use the explicit reactivation procedure in D1 only when required for an affected customer; package rollback must not silently reopen a desktop entrance. For theme/quota/sign-in refactors, the prior wheel should suffice because those changes do not mutate customer credentials or ledger identity semantics. New harmless status files can remain when rolling S5 back.

Complete a change only when required checks pass, approved cohorts show expected behavior, docs and verification recipes match the actual runtime, and all compatibility holds are explicit. Delete temporary migration support only after its documented upgrade window ends and supported direct upgrades remain safe.

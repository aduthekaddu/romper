# What to simplify after deletion

Status: proposed implementation designs. Read the [audit](README.md), [deletion boundaries](deletion-plan.md), and [delivery gates](delivery-plan.md) together. S1 and S3 are immediate correctness/reliability work and do not wait for the fast-lane retirement.

## S1. One runtime dependency graph from check to host

### Problem and intended result

`uv.lock` governs local checks, but setup builds a wheel and the host resolves that wheel's dependency ranges afresh. The intended result is one tested runtime graph for Ubuntu 24.04 x86_64, with the same versions on repeat installs, an identifiable source/artifact revision, and a retained previous runtime for recovery.

This removes a second dependency decision at deployment time. It does not require a package registry service, a new release platform, or automatic app updates.

### Implementation boundary

Files: `romper/provision/ssh.py`, `remote/install.sh`, `pyproject.toml`, `uv.lock`, `.github/workflows/check.yml`, `tests/test_node.py`, `tests/test_setup.py`, and the host/architecture guides. Keep the existing setup entry point and private configuration flow.

1. Produce a runtime-only dependency artifact from the checked-in lock, explicitly for Python 3.12 on the supported Linux architecture. Exclude dev and browser-smoke groups. Validate that every runtime distribution is exactly pinned and every chosen archive/wheel has a trusted digest from the lock. Do not use the Mac's installed environment or a hand-maintained second requirements list as the source of truth.
2. Choose one artifact route for both checkout-driven setup and CI: a supported-Linux wheel bundle plus a small manifest is the target design. The manifest binds source SHA, lock digest, romper wheel digest, runtime artifact digests, Python/platform target, and installer/catalog revision. A dirty checkout must be identified as dirty with an exact content digest, or rejected for release use; stamping the last clean Git SHA alone is misleading.
3. Resolve/download against the lock while preparing the bundle, before mutating the host. On a Mac, select the supported Linux target explicitly or use the same Linux build used by CI. Validate the exact installed uv version's export/download/install flags during implementation; do not assume every `uv tool install` mode supports hash enforcement. If a runtime dependency needs an sdist, build it in the supported Linux build step and bind that output digest; do not silently compile unpinned code on the customer's host.
4. Transfer the bundle with the existing SSH stage. Check the complete manifest before executing install code. Install from the verified local runtime bundle with network resolution disabled; reject a missing, extra, wrong-platform, or tampered dependency. There must be no broad-index fallback that defeats the lock.
5. Stage the new Python environment outside the currently active runtime. Validate package import, CLI help, and critical configuration loading there. Preserve the previous environment and its manifest. A failed dependency install must leave the running version usable.
6. Switch the package entry point only when the staged environment is valid. Bind the new installer scripts/catalog to the same manifest. Preserve existing ownership handling and secret locations. Account explicitly for systemd `ExecStart` paths and running processes; changing a symlink does not restart an already running process or prove the service is using the new code.
7. Record the installed manifest under the root-managed romper installation and expose a sanitized revision/digest through existing diagnostic/version output. Preserve existing `--version` text consumers or add an explicit revision field rather than changing an undocumented parser implicitly.

The runtime switch can be atomic for package files; apt changes, configuration writes, firewall reloads, and external Cloudflare/Tailscale mutations are not automatically transactional. Keep their existing ownership rules and failure reporting. Do not describe this as whole-host atomic rollback.

### Acceptance

- The distribution/version inventory installed on Ubuntu exactly matches the approved runtime manifest; imports and MCP/sync behavior match the locked test environment.
- Reinstalling the same bundle cannot select a newer dependency even when a newer release exists upstream.
- New installs, repeat setup, old-to-new upgrades, and rollback are exercised on the supported host. Existing app logins, usage data, token hashes, audit files, and backups survive.
- A corrupted wheel, missing dependency, unavailable index, interrupted install, or unsupported target fails before switching the active runtime. Offline installation succeeds from a complete verified bundle.
- A rollback uses the previous verified environment and compatible scripts/catalog, restarts only affected owned services, and passes readbacks. A manifest alone is not a backup of state or a reversible database migration.

Use the existing CI workflow to validate the artifact that will actually be deployed. Do not optimize installer caching or automate fleet rollout until graph equivalence and recovery work.

## S2. One stream and one Tailscale publisher

Prerequisite: D1's feature retirement is complete for the supported cohort; legacy cleanup may still be required for direct upgrades.

### Smaller design

- The browser uses one Selkies WebSocket stream behind Access. Start/stop have no optional second lane to reconcile. Keep the live desktop session across stream stop/start.
- `McpServe` directly owns MCP publication. Collapse the `TailscaleServe` base plus `McpServe` wrapper into one implementation after migration helpers no longer need the generic interface. Remove runtime `label`, `path`, and alternate `target` options when they have no remaining caller.
- Keep configurable MCP HTTPS ports and its existing state file, endpoint path, record schema, private socket, and local TCP listener. Local TCP is a documented/proven service surface; deleting the fast lane does not make it unused.
- Keep the old narrow cleanup routine independent if it must still remove legacy fast-lane entries. Do not reintroduce a generalized publication framework just to support a bounded migration. Defer flattening the publisher if the migration still shares substantive implementation; deleting a wrapper earlier is not worth duplicating safety-critical reconciliation.

### Safety properties to retain

`without_entry()`, exact matching, checks for TCP/Web/Funnel/foreground occupancy, state validation, process lock, versioned configuration update, and independent preservation readbacks still matter with one publisher. A competing administrator can change Serve between reads. Keep failure on a 412 conflict; do not retry by overwriting a newly fetched full configuration without fresh ownership checks.

The server-side resize clamps and the copied Selkies client still protect Xvfb's maximum and Mac key behavior. After dropping WebRTC support, inspect the pinned Selkies module exports before removing `webrtc_mode` from the clamp launcher. Keep the WebSocket initial-settings clamp. An upstream module import dependency may remain even though romper no longer offers that transport.

### Validation and rollback

Run all MCP Serve and race tests, main-stream tests, node lifecycle tests, and host ownership diff checks. On Ubuntu prove that an existing MCP token still works, a usage-only token cannot drive the desktop, a main-stream resize fits the maximum, and start/stop preserves the desktop PID. Confirm uninstall removes only the recorded MCP entry and preserves unrelated Serve configuration.

No token rotation or state migration is needed. Restore the previous package if behavior differs; do not recreate the retired fast lane as an incidental side effect of rollback.

## S3. One explicit sign-in inspector with honest evidence

Prerequisites: D3's bypassed CLI metadata can be deleted immediately. Removing the remaining generic GUI metadata/schema follows this design.

### Result contract

Keep the existing `signin` JSON key and established strings for compatibility. Add a small structured detail field only after checking supported strict-schema consumers. Proposed fields are `evidence`, `reason`, and `observed_at`; never include tokens, account identifiers, file content, raw CLI output, or personal paths.

| Evidence | Meaning and legacy `signin` handling |
| --- | --- |
| `vendor-status` | The pinned vendor command reported its documented authenticated state. Preserve `signed in`, and describe it as a status observation rather than a guarantee about a later request. |
| `local-expiry` | A well-formed saved credential has a future expiry. Preserve the existing CLI status during the compatibility window, but identify it as local evidence in help and details. Do not claim online validation. |
| `local-presence` | A token cache/key exists, but usability cannot be established. Return `unknown`, with a safe reason such as `credentials-present-unverified`. |
| `unavailable` or unsupported | Probe timed out, helper is missing, format is unknown, or bounded inspection was refused. Return `unknown`; do not prompt, refresh, or overwrite credentials. |
| Explicitly missing, expired, or rejected credential | Return `needs sign-in`, while allowing an available documented vendor probe to account for supported refresh/keychain behavior. Do not assume every expired access token means the vendor cannot refresh it. |
| No app-level login is required | Preserve `not needed`. |

Do not rename statuses across every client in this cleanup. If product requirements later demand a strictly online-verified status, version that contract separately. The immediate correction is to stop GUI presence from masquerading as verified success and to make existing CLI evidence explicit.

### Implementation

1. Keep the current explicit per-vendor checks in `signin.py`. Use a small result value for state and evidence; avoid a plugin registry, generic credential-schema language, or configurable SQL. Keep one dispatch point for supported app IDs.
2. Map ChatGPT to the supported Codex credential interpretation and Hermes Desktop to the supported Hermes interpretation. Reuse pure format/expiry readers rather than duplicating them. An optional missing CLI helper must yield local evidence/unknown, not launch an interactive app or require installing another catalog app.
3. For Claude Desktop and Cursor Desktop, treat the current saved-cache checks as local presence unless a documented bounded non-interactive usability check exists for the pinned version. Read only the minimal fields. Do not add reverse-engineered remote authentication calls to turn the dashboard green.
4. Move GUI reads behind the same bounded, no-symlink, user-owned-file boundary already used by CLI readers. For Cursor's SQLite source, use the existing vendor-database snapshot helper or an equivalent tested no-source-write approach. Preserve WAL visibility and never create sidecars or modify the vendor database.
5. Remove the generic `apps.py` credential reader and built-in catalog sign-in query metadata once all supported GUI paths use the inspector. Preserve custom-recipe compatibility for the agreed window, with conservative results. Unsupported recipes should not silently become `not needed` when metadata is removed.
6. Keep process execution under `romper`, the restricted environment, output/file-size bounds, timeouts, and no-new-privileges behavior. Keep raw status output private and suppress it in app listings and server logs.

The existing `apps list` can run several sequential probes, each with a timeout. Do not add background polling or credential refresh to reduce apparent latency. If latency later proves a problem, first measure the bounded total and consider an explicit user-requested verification mode with a separate compatibility review.

### Validation and release behavior

Extend tests at the app-list boundary: malformed but nonempty ChatGPT auth; GUI key/cache presence without validity; unexpired, expired, and revoked credentials; refresh-capable/keychain-backed states where supported; missing helpers; offline/timeouts; oversized output; unrecognized vendor output; credential directory symlinks; and unchanged credential/database digests. Do not repeat pure field mappings in dozens of tests; verify the safety properties and each distinct vendor behavior.

On an authorized Ubuntu host, compare the pinned CLI's documented result with the listing and its evidence details using synthetic or test-authorized sessions. Do not revoke or edit a customer's real login to create a test case. An expected change from a false `signed in` to `unknown` is not an outage; failed app launch or changed credentials is.

Rollback restores the prior package and output contract. Since no credentials or app configuration are mutated by inspection, it should require no credential recovery. Do not keep a knowingly false success claim as a permanent compatibility workaround.

## S4. Share theme resources without adding a frontend platform

Prerequisite: D5 is implemented in the same change.

### Smaller design

Add `romper/web/theme.css` for genuinely shared theme tokens/control styles and `theme.js` for the shared switcher. `render()` reads these packaged resources and inserts them into fixed template slots inside the existing nonce-bearing style/script tags. Keep the two page-specific documents and their layouts.

This preserves the existing CSP without opening external script/style sources or introducing static-asset route/cache/version management. It also avoids turning HTML assembly into a new templating framework. Use explicit, constant slot names; never treat request data as template code.

`usage.html` has theme-specific tokens absent from the wall; keep legitimate page extensions or lift compatible tokens together. Extract only after comparing declarations. Keep body font and receipt layout behavior unchanged.

### Compatibility and acceptance

- All three theme names, the `romper-usage-theme` storage key, invalid-value fallback, system theme listener, and storage-denied behavior remain.
- Both pages still render when localStorage is blocked. Theme controls are keyboard-operable and retain labels/focus styles.
- Wall polling, hidden-tab behavior, usage filters, totals, links, and API response schemas remain unchanged.
- Every response gets a fresh nonce; shared code executes under that nonce. No `unsafe-inline`, wildcard host/origin, external CDN, or broad CSP exception is added.
- A built wheel contains the resources. Test installed-wheel rendering outside the source tree to catch missing package data.
- Existing local wall/usage browser recipes pass at desktop and mobile sizes, all themes, and across page navigation. Review screenshots for account data before sharing evidence.

Files: both HTML pages, `routes_wall.py`, new theme resources, relevant web tests and browser proof recipes. Keep tests of rendered behavior and CSP; avoid tests that merely assert copied CSS source text. Rollback is the prior wheel, with the same storage key and no data migration.

## S5. Separate backup outcome from current systemd activity

Prerequisite: D4 removes the roadmap dependence on future displays/runs. This is a separate reliability change, not required to complete theme extraction or quota deletion.

### Current weakness

The wall derives the last backup result from `ExecMainExitTimestamp` and `Result`, so a reboot can yield `no-run-since-boot`. The existing private restore-check result persists under backup state, but the wall cannot read the root-private directory. The proposed v2 fallback adds multiple sources for the same historical fact.

### Smaller target

Use persisted sanitized completion summaries as the authority for the last backup/restore-check outcome. Use systemd only for live activity, enablement, and next scheduled run. Do not choose between two independent historical results by whichever happens to exist after boot.

1. Extend existing backup/restore-check completion paths to atomically publish minimal `backup.json` and `restore-check.json` summaries under `/var/lib/romper/status/`, root-owned and group-readable by `romper`, mode `0640` within mode `0750`. Retain private operational details under the existing `0700` backup state directory. Do not widen that directory's permissions.
2. Include only completion state, UTC finish time, and last successful completion time. Keep repository URLs, snapshot contents, secrets, project paths, exception text, and journal output out. Preserve the established private backup status API separately.
3. Publish a summary for both a completed success and a controlled failure. A paused/skipped operation is not a new successful backup. If an operation is killed before it can publish, the wall must not turn the old success into a claim about the interrupted attempt: show current/systemd failure or unknown separately from the timestamped last completed result.
4. Treat missing/malformed/unreadable summaries as unknown, not success. A first upgrade may have no backfillable historical backup result; leave it unknown until the next run rather than synthesizing one from incomplete journal history.
5. Define how publication failure is surfaced without hiding the underlying backup result. Return/log a sanitized status-publication error; do not erase a previous good summary or pretend persistence worked. The backup command's existing lock covers concurrent manual/timer runs; retain it.
6. Keep wall API keys stable where possible. Add timestamped result details if needed, with UI distinction between last result and currently running/paused/failed activity. Review strict JSON consumers before additive changes.

Validate success then reboot, failure then reboot, running job with a previous success, crash before summary publication, disk-full/permission failure during publication, malformed summary, paused schedules, repeated setup, and readable-only-by-intended-users permissions. Confirm restic repository and credential permissions never change. Faults and reboot tests run only on a disposable or explicitly test-authorized host.

Failure pushes, quota alerts, and their deduplication are separate work. Do not build a new notification event bus, scheduler, or run database to preserve a backup timestamp. Rollback restores the old wall/backup code; leave benign status files in place until an ownership-safe cleanup is explicitly needed.

## Work deliberately not proposed

Do not add incremental JSONL offsets, a report cache, SQLite sharding, a separate sync service, background Mac jobs, automatic vendor credential refresh, automatic app updates, a new command registry, or a generalized adapter framework. The current full-rescan and single-database decisions have explicit recovery benefits. The audit found no performance measurements requiring replacement.

Do not collapse `unknown`, `partial`, `unallocated`, `priced_usd`, and `cost_usd` into a single apparent total. Do not remove existing schema-upgrade code until the oldest supported deployed schema is inventoried and its direct-upgrade window ends. Simplify code ownership while preserving the information customers need to trust a result.

# What to delete

Status: implementation plan based on the [audit](README.md). IDs and evidence references match that document. Source paths refer to the audited revision. No runtime deletion is made by this plan.

## D1. Retire the rejected WebRTC fast lane

Decision: remove the feature after a compatibility release and fleet inventory. Do not build another performance experiment or retain an indefinitely disabled implementation. The recorded failed trial supports retirement; it does not prove that every customer can lose the route today.

### Delete from the final runtime tree

| Path or surface | Final action |
| --- | --- |
| `romper/commands/fast_lane.py` | Delete after the compatibility cleanup period. |
| `remote/install.d/85-fast-lane.sh` | Delete; final fresh installs create no trial configuration or units. |
| `remote/units/romper-stream-fast.service` | Delete. Generated `romper-fast-proxy.socket` and `.service` must also be removed from upgraded hosts. |
| `romper/bench/stream_probe.py` | Delete the two-lane decision probe after recording the result and its source revision in the retirement decision. Keep `tests/stream_smoke.py` for main-stream correctness. |
| `romper/config.py`, `config/romper.example.toml` | Retire `fast_enabled`, `fast_clipboard`, the three fast ports, exported `ROMPER_FAST_*` variables, and the active `[fast_lane]` example. |
| `remote/install.d/40-firewall.sh` | Remove the extra loopback port and UDP `fast_media` chain generation only after the old listeners are stopped. Keep the ordinary loopback protections. |
| `remote/install.sh`, `remote/uninstall.sh`, `remote/lib.sh`, `romper/commands/stop.py` | Remove final fast-lane branches and unit entries after migration support can safely end. |
| `tests/test_fast_lane.py` | Delete feature behavior tests when the feature is gone; retain or move ownership, upgrade-cleanup, and compatibility regressions while those paths remain supported. |
| README, architecture, threat model, host guide, verification recipes | Remove instructions to enable the trial and update the actual remaining access/lifecycle model. Keep a brief retirement record with the measured result. |

Installed resources include `/opt/romper/share/fast-lane-rtc.json`, `/opt/romper/share/fast-lane-origin.env`, the three unit files and their enablement links, `/run/romper-fast-proxy/`, `/etc/romper/fast-lane-serve.json`, and the ownership entries associated with them. Classify persistent resources individually; do not recursively remove a shared parent directory.

The main-stream `remote/stream/web.py` and `selkies_launch.py` remain. Their Command-key behavior, aspect-ratio adjustment, and server-side resize clamps serve the supported browser stream. Dropping the WebRTC-specific resize interception is a separate part of S2, contingent on the pinned upstream Selkies imports.

### Compatibility release R

1. Inventory existing supported deployments through an operator-controlled process. Record only the deployed revision, whether the feature is configured, unit active/enabled state, whether its recorded Serve entry matches, and whether the main browser lane works. Do not collect screenshots, credentials, topic names, real endpoints, or raw Serve configurations centrally.
2. Consult existing support and release commitments. If a customer relies on the lane, verify the main lane meets the customer's access needs and arrange a transition. Unknown inventory is a hold on deletion for that cohort. A single dormant host is not a fleet result.
3. Publish deprecation in the existing release notes/help. State which release removes new activation and which supported upgrade window retains cleanup. Keep `status` and `stop`; give `start` an explicit deprecation result and main-lane guidance once activation is withdrawn. Preserve active customer sessions until their agreed transition.
4. Preserve parsing of old configuration and the old ownership-record shape. Warn on retired settings; never silently reinterpret `enabled = true` as an accepted working feature. Accept inert legacy values through the documented compatibility window. Do not remove user configuration files or rewrite private settings to make a migration appear complete.
5. Add the cleanup path before replacing the old CLI. Setup currently replaces the wheel before it calls `fast-lane stop` when settings change. A new wheel that drops the command first breaks that upgrade. Either run the existing CLI's cleanup in a validated pre-upgrade phase, or ship a narrow migration routine in R that understands exactly the legacy resources and remains callable by later installers. Use the latter if direct upgrades must work without an old executable.

### Ownership-safe cleanup order

1. Acquire the existing host lock. Capture the before state with `remote/host-diff.sh` into private proof. Validate every target unit/path and the Serve record before making changes. A name prefix alone is insufficient ownership evidence.
2. For the transitioning host, verify ordinary main-lane access and a separate recovery path. If the main lane is not usable, stop the retirement for that host.
3. Stop and disable the owned fast socket, stream, and proxy. Confirm there is no active listener and no service dependency that can reactivate it. Keep the old firewall protections until that readback succeeds.
4. Remove only the exact recorded fast-lane Serve entry through the existing ETag-protected update. Preserve MCP, unrelated Web/TCP entries, Funnel flags, and foreground entries. A mismatch or competing update aborts reconciliation without overwriting the other writer. Leave ownership evidence for a safe retry; do not delete the record first.
5. Remove recorded unit files and owned feature files, update ownership entries, and reload systemd. Do not delete the MCP socket, MCP tokens, audit log, app installations, desktop, or Tailscale installation.
6. Regenerate and validate the romper-owned nftables table without the retired listener/media rules, then apply it. Never flush the global firewall or widen the local-user allowlist.
7. Independently read back units, sockets, Serve, firewall, and main-lane operation. Record the after diff and check for changes to unowned resources. Repeat cleanup to prove idempotence.

Partial failure must remain recoverable. If stop succeeds and Serve cleanup fails, report incomplete cleanup and preserve the record; do not claim success. Keep the route inaccessible through the stopped listener. If ownership cannot be established, leave that resource untouched and provide a sanitized operator error.

### Removal release R+1 and supported direct upgrades

Delete fresh-install feature code and final active references only after the affected cohort has transitioned. The release owner must define the actual supported upgrade window; do not invent a time-based expiry in code. If R+1 supports upgrades from pre-R releases, it must still contain the narrow cleanup routine and legacy ownership recognition even though activation code is gone. Test that direct path explicitly.

Only a later release that no longer supports those direct upgrades can delete the migration routine, old unit inventory, legacy configuration parsing, and cleanup regressions. Back up the retirement decision and source revision in Git history; do not keep a dormant feature implementation as an archive inside the runtime package.

### Acceptance and rollback

- Fresh installation has one stream and creates no fast-lane files, routes, rules, or units.
- Upgrade from enabled, disabled, partially installed, and already-cleaned states preserves main-stream access and MCP.
- Identical-looking unowned routes, changed owned routes, invalid ownership records, and ETag races never remove unrelated resources.
- Repeated setup, stop, uninstall, and interrupted cleanup converge without exposing an old listener.
- Main-stream frame, input, resize, clipboard, firewall, and Access proof passes on Ubuntu.

Retain the previous artifact and exact private pre-migration state during the rollout. Rollback restores only validated, previously owned trial resources for a customer who still requires them; reactivation is an explicit operator action with the old firewall and tailnet restrictions restored first. Do not automatically re-enable a retired route because a package was rolled back. MCP and main-lane recovery take precedence.

## D2. Delete the second Codex quota scanner

Delete `quota._codex()` and its `jsonl_lines` import in `romper/usage/quota.py`. Replace the optional `codex_quota=None` fallback in `quota.collect()` with a required, explicit quota argument from the combined Codex scan. The normal caller already passes an unknown quota object on scan failure, so failure must not trigger another filesystem walk.

Keep `codex_record()`, the latest-observation selection in `romper/usage/parsers/codex.py`, freshness/expiry handling, and unknown values for unsupported agents. Keep the archived-session path and malformed/oversized-line behavior.

Implementation steps:

1. Search runtime, tests, guides, installed entry points, and any documented Python API for direct `quota.collect()` use. The current repository runtime caller is `parsers.collect()`; direct tests are not customer adoption evidence.
2. Change the internal signature and production call together. If external Python use is supported, deprecate the signature separately instead of silently breaking it or retaining a second scanner indefinitely.
3. Update tests of quota aggregation to supply a synthetic quota explicitly. Move latest-record-time versus file-time coverage to `codex.scan()` or the public batch collector so the retained behavior is still independently tested.
4. Preserve tests that exercise the integrated collector once per source file, parser failure producing unknown quota, no network request for Codex quota, expired/stale quota becoming unknown, and sync round-trip parity.

There is no database migration or CLI/API response change. Compare the old and new normalized batches on the existing fixtures and a sanitized supported real sample. Roll back with the previous wheel if quota/accounting parity differs; retained ledger data is not deleted or rewritten by this refactor.

## D3. Delete redundant metadata and presence-based success

The first deletion is narrowly mechanical: remove `[signin] files` from `catalog/claude-code.toml`, `codex.toml`, `grok.toml`, `opencode.toml`, and `hermes.toml`, after tests establish every one uses its explicit `signin.py` handler. `agy` and `cursor-agent` already have no such section. Keep their actual login checks.

The second deletion is behavioral and follows S3: remove the generic branches in `apps.signin_state()` that convert nonempty files, truthy JSON, and arbitrary recipe SQL results into verified sign-in. Cover ChatGPT, Hermes Desktop, Claude Desktop, and Cursor with explicit, conservative evidence handling first. Chrome remains `not needed` for app installation; this says nothing about websites open inside it.

Delete `catalog.SignIn`, `_signin()`, and the `[signin]` catalog language only after all remaining built-in GUI declarations have migrated and supported custom recipes have a documented transition. If custom recipe use cannot be ruled out, keep input compatibility for the agreed window, but report unknown/local evidence instead of executing legacy SQL to declare success. Do not claim the whole catalog schema is currently unused.

Do not remove credential files, app sign-ins, vendor keychains, or source databases. Tests should use temporary synthetic credentials. Release notes must explain any change from `signed in` to `unknown`; monitoring must distinguish that semantic correction from an authentication outage.

Acceptance: invalid nonempty ChatGPT credentials, an expired/revoked session, unavailable probes, unknown formats, malformed/oversized files, symlinked directories, and missing optional CLI helpers cannot produce an unsupported success claim. See S3 for the compatibility result schema and rollout.

## D4. Delete unconditional roadmap scope and unrelated dependencies

Remove “v2 completes romper” and “Nothing is deferred” from the active plan when the revised scope is adopted. Replace the active release dependency graph with the independently deliverable maintenance work in this audit. Do not imply this audit has already changed `docs/plan.md`.

Move the unimplemented display/recording, run-manager, and publisher proposals to an explicitly uncommitted proposal/archive section with a source link, status, and original issue references. Preserve the implemented Slice 1 record. Split theme sharing and backup status out of Slice 5's dependence on agent runs and extra displays. Alert delivery and run/recording UI remain separate proposals until specified and justified.

Before changing promised scope, review the referenced issues and any customer commitments available to the release owner. Record the decision in `docs/decisions.md`, update the active plan/index and affected verification feature map, and leave a clear link from former slice URLs. There is no runtime migration and no customer feature is removed by this planning change.

Completion means a reader can distinguish shipped commands, accepted maintenance work, and optional future product ideas. A new orchestration proposal must identify its user, actual workflow, acceptance measure, support owner, privilege boundary, and operating cost before joining the release plan.

## D5. Delete duplicated theme implementation

Delete the duplicate theme definitions and switcher bodies from `romper/web/wall.html` and `usage.html` after S4 supplies shared package resources. Keep all themes and page-specific styles, headings, controls, and layouts. Deleting a duplicate implementation does not require deleting customer customization.

Preserve the `romper-usage-theme` localStorage key, allowed theme names, system dark-mode fallback, keyboard focus, labels, and storage-denied behavior. Do not combine unrelated UI redesign or polling changes with extraction.

## D6. Conditionally delete generated wiki output

Hold this deletion until the documentation owner checks Cubic configuration and any external publication workflow. Search installed integrations and public/internal links through the owner's existing records; absence of a repository workflow is insufficient.

If the maintained guides cover the same reader needs:

1. Stop or redirect generation at its source so the next sync does not recreate the files.
2. Map each published wiki URL to the relevant maintained guide and preserve redirects where supported. Retain any unique, correct instructions in the guides first.
3. Delete tracked `wiki/` output, including its manifest and context file, and remove the now-obsolete Ruff exclusion/comment.
4. Check documentation links, code-example references, publication, and repository hygiene. No runtime tests should need to depend on generated narrative content.

If the wiki is the only documentation surface a customer cohort uses, keep it until publication is moved. Rollback restores the publication mapping and files from the audited revision; it does not require a runtime deployment.

## Explicitly rejected deletion shortcuts

Do not delete app source formats merely because one has a single current recipe. The catalog uses `deb`, `binary`, `tar`, `script`, and `build`. Do not delete usage parser uncertainty, native deduplication, one-time schema upgrade compatibility, host ownership records, token scopes, security tests, or recovery checks to reduce the line count. Do not remove public JSON fields or convert the one-machine wall response to a new shape just because the current tuple contains only `host`.

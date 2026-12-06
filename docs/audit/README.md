# Deletion and simplification audit

Status: proposed changes, not an implementation or a replacement for the current release plan.

Audited source: `483a74a9812b5159419241591bd42327dd1b4369`, 11 November 2026.

## Recommendation

Keep romper focused on one supported Ubuntu desktop: browser access, pinned apps, token-gated desktop control, retained usage records, optional backups, and optional notifications. Delete the rejected streaming experiment after a safe retirement. Delete redundant collection paths and misleading sign-in heuristics. Extract the duplicated theme implementation. Remove unconditional expansion commitments from the active roadmap before adding more systems.

The existing Python package, Bash installer, SQLite database, systemd units, Cloudflare Access, and Tailscale are a reasonable fit for this product. Replacing them with services, a workflow engine, a frontend framework, or a general plugin platform would increase the maintenance burden.

Read the plans in order:

1. [What to delete](deletion-plan.md): exact removal boundaries, prerequisites, and compatibility.
2. [What to simplify](simplification-plan.md): the smaller designs made possible by deletion, plus deployment reproducibility.
3. [Delivery and release gates](delivery-plan.md): separate changes, validation, migration, canaries, and rollback.

## Scope and evidence limits

The audit traced CLI registration, setup and uninstall, the app catalog and sign-in paths, both streaming paths, Tailscale publication, MCP authentication and auditing, usage parsing/storage/sync, backup restore boundaries, wall rendering, notification wiring, CI, and the roadmap. Targeted reproductions and the existing local checks supplement source inspection. This is an architectural and deletion audit; it is not a claim to have formally verified every line or the deployed fleet.

The customer's statement that thousands of customers use the product is a release constraint. The checkout provides no fleet inventory, usage telemetry, contractual feature list, customer support history, or production access measurements. A failed experiment on one host does not establish that nobody uses the feature elsewhere. Missing telemetry is an open question, never evidence of zero adoption.

No production host was changed. Runtime code remains unchanged by these documents. No customer data, credentials, real hostnames, or raw proof transcripts belong in this directory. Local execution results are supplied separately with the audit delivery; private logs stay under the gitignored `.proof/` directory.

## Ranked decisions

Priority indicates release order and risk, not a promise of an exploitable vulnerability.

| ID | Decision | Confidence from source | Customer exposure and gate |
| --- | --- | --- | --- |
| S1 | Delete fresh runtime dependency resolution during setup; deploy one locked runtime graph. | High: the wheel is installed without the lock. | High operational priority. Prove old-to-new setup and rollback on Ubuntu before rollout. |
| D3 / S3 | Delete credential-presence-as-success and redundant CLI sign-in metadata; report the evidence behind a result. | High: invalid synthetic ChatGPT credentials report `signed in`. | Preserve JSON keys and explain changed status semantics. Never gate customer access on these probes. |
| D1 | Retire and delete the rejected WebRTC fast lane and its dedicated benchmark. | High for the recorded failed trial; fleet adoption unknown. | Inventory, deprecation, equivalent main-lane access, and ownership-safe cleanup are required. |
| D2 | Delete the second Codex quota filesystem scanner. | High for in-repository runtime callers. | Internal contract change; retain quota/accounting parity and check documented external Python use. |
| D4 | Remove the unconditional v2 completion promise and unsupported prerequisites from active scope. | High: four slices are planned, not implemented. | Planning change only; retain history and trace existing issue commitments. |
| D5 / S4 | Delete duplicate theme code by sharing the existing CSS and switcher. | High: the switcher blocks are identical. | Keep all three themes, existing storage key, CSP, page routes, and accessibility. |
| D6 | Delete the checked-in generated wiki if its publication owner confirms it is redundant. | Conditional: no runtime consumer found; external publication unverified. | Verify external workflow and reader redirects first. |
| S2 | Collapse generic Tailscale publication to the remaining MCP use after fast-lane retirement. | High once D1 completes. | Keep ownership, locking, versioned updates, and race readbacks. |
| S5 | Ship backup status independently; use persisted outcomes and systemd activity for separate facts. | High for the dependency mismatch and current reboot limitation. | Additive reliability work, not a prerequisite for the low-risk deletions. |

S1 and S3 are justified reliability/correctness work even though they do not maximize lines deleted. Do not delay them behind a long feature retirement. D2, D4, and D5 can proceed independently of D1.

## Findings and challenged assumptions

### 1. A rejected experiment still has a production maintenance cost

[E1] records that WebRTC failed the keep rule: median observed frames were 30.65 versus 30.48, median click delay was worse at 106.30 ms versus 96.68 ms, and peak run-average CPU was higher at 2.64% versus 2.45%. The recorded routes and one host limit the inference; this is not a universal WebRTC performance claim.

Nevertheless, [E2] installs trial files and three units, including when the feature is disabled. The trial adds configuration, firewall branches, lifecycle coupling, its own Serve ownership record, and a tailnet desktop entrance without the MCP bearer gate. The 752-line dedicated probe exists to make this particular two-lane decision. The correct default after rejecting an experiment is retirement, subject to customer compatibility, rather than indefinite support for an optional trial.

### 2. A development lockfile does not lock the host installation

[E3] invokes `uv tool install` on a wheel, with broad dependency ranges from `pyproject.toml`. [E4] bundles the wheel, remote scripts, configuration, and catalog, but not `uv.lock` or a pinned runtime dependency artifact. Thus a repeated setup can resolve a different MCP/Starlette/Pydantic dependency graph from the one CI tested. No dependency drift incident was demonstrated; the install path itself establishes that the lock is not enforced there.

The wheel version is also the constant `0.1.0.dev0`. Source SHA and artifact digests are needed for provenance; the displayed version alone cannot identify a deployed change. Fix the existing deployment boundary before considering fleet automation.

### 3. Local sign-in evidence is being overstated

[E5] dispatches coding CLIs through explicit checks, then labels GUI apps signed in when a file is nonempty, a JSON key is truthy, or a SQLite query finds a token. A temporary ChatGPT `auth.json` containing invalid text was enough to report `signed in` without a network request. Existing tests intentionally accept presence for Claude Desktop and Cursor.

[E6] also maps an unexpired locally saved token to `signed in`. Expiry inspection cannot establish whether the server has revoked the token. Preserve useful local inspection, but expose whether the result is a vendor status response, local expiry observation, or unsupported check. Do not remove bounded reads, ownership checks, timeouts, or secret suppression while simplifying this code.

The five CLI catalog `[signin] files` declarations are bypassed by the seven-entry CLI dispatcher; all five have explicit handlers. That metadata can be deleted separately from the GUI compatibility changes. The GUI declarations are still used today and cannot be removed first.

### 4. One Codex scan already supplies the quota

[E7] initializes an unknown Codex quota and always passes a quota object into `quota.collect()`. [E8] extracts the latest rate-limit observation while scanning the same session files for accounting. The alternate scanner in [E9] is reached by direct quota-helper tests, but no in-repository production call omits the quota argument.

Delete the alternate implementation and make the data dependency explicit. This is principally a maintenance deletion: the current normal collection path already avoids scanning twice. Do not advertise it as a measured speed improvement.

### 5. Existing maintenance is unnecessarily tied to a much larger product

[E10] promises that v2 completes the product and that nothing will be deferred. Four slices introduce per-agent displays, recordings, a run manager, multiple coordinator transports, publishing credentials, and bot triggers. No customer demand or support-capacity evidence accompanies that unconditional commitment in the checkout.

[E11] waits on those systems to share a theme stylesheet and preserve backup status across reboots, even though the current pages and backup service already exist. Delete that dependency from the proposed roadmap. Keep future run orchestration as a separate product decision with a concrete user, success measure, support cost, and threat model.

Different X displays would separate pointer/focus state; under the same Unix account they would still share files, sign-ins, and potentially application profile locks. Calling them isolated does not establish a security boundary. Similarly, adding a scoped shell tool does not remove the existing ability of a desktop-control token to type commands into a terminal. Those promises need explicit boundaries before implementation.

### 6. Two pages maintain the same theme behavior

[E12] contains duplicate theme variables, controls, and an identical 15-line switcher in the wall and usage pages. Extract the common implementation under the existing nonce rendering. Keep the page-specific layouts and styles. There is no justification here for a frontend build pipeline or a generic component system.

### 7. Generated documentation is another copy, not another authority

[E13] says that `wiki/` is AI-generated, names its source commit, and defers to repository code. Thirty tracked wiki files overlap the maintained guides. No runtime importer or repository workflow was found; `pyproject.toml` has an exclusion for regenerated wiki examples. That makes deletion plausible, not yet unconditional: an external Cubic integration may publish or regenerate it. Stop the upstream generator and preserve reader links before deleting its output.

## Complexity to preserve

| Keep | Reason |
| --- | --- |
| Cloudflare Access for browser access and Tailscale plus bearer scope for MCP | Different trust boundaries; combining them to remove a provider would change the access contract. |
| Private Unix sockets and the loopback firewall | The Unix socket lets the root Tailscale daemon connect without broadly admitting root TCP connections. |
| MCP audit-before-action, token revocation checks, input validation, action serialization | These are correctness and security properties, not optional abstractions. Individual action locking does not isolate a whole multi-call task. |
| Serve ownership records, locks, ETags, refusal of changed/unowned entries, independent readbacks | Shared host infrastructure can have other writers. Fewer features do not remove that hazard. |
| App package ownership, dependency simulation, safe extraction, pending state, AppArmor and sandbox checks | Removing or updating apps must not change unowned host packages or weaken sandboxing. All five catalog source formats have current recipes. |
| Restic machine identity, snapshot scoping, staged restore, path/link and destination-race checks | They prevent cross-machine confusion and unsafe writes during recovery. A failing environmental test is not permission to remove them. |
| Retained usage events, native identities, fork/conflict handling, partial/unallocated/unknown states | They preserve history and avoid invented accounting. Tiny unsupported-parser stubs are clearer than falsely claiming zero usage. |
| Full rescans, SQLite, manual Mac sync, one web process, the existing command loader | No measured bottleneck or demonstrated operational need justifies a replacement. The command loader is also an explicit repository convention. |
| The TLA+ request model and its stated limits | It documents important invariants. The chart-embedding test only establishes document consistency; it does not prove runtime behavior. |

Hermes source installation/build is expensive, but it serves two actual catalog entries. It checks the installer digest, source commit, and an Electron executable digest; those checks do not establish reproducible transitive Python/npm dependencies or the integrity of all application resources [E14]. Record that limitation and retain the sandbox/copy protections. Removing Hermes support or replacing it with prebuilt, fully verified artifacts needs a separate compatibility and supply-chain decision.

## Evidence index

Links are pinned to the audited commit so this report remains reviewable after changes. Line references describe that revision.

| Ref | Source |
| --- | --- |
| E1 | [Fast-lane keep rule and recorded result, lines 23–38](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/docs/fast-lane.md#L23) |
| E2 | [Fast-lane installer](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/remote/install.d/85-fast-lane.sh), [firewall branches](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/remote/install.d/40-firewall.sh#L18), [stop coupling](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/commands/stop.py) |
| E3 | [Host wheel installation, lines 44–48](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/remote/install.sh#L44), [dependency ranges and version](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/pyproject.toml#L1) |
| E4 | [Setup bundle, lines 116–128](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/provision/ssh.py#L116) |
| E5 | [Sign-in fallback, lines 1132–1164](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/apps.py#L1132), [GUI presence tests](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/tests/test_apps.py#L573) |
| E6 | [Local expiry interpretation](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/signin.py#L36), [CLI dispatch](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/signin.py#L316) |
| E7 | [Usage collection, lines 8–32](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/usage/parsers/__init__.py#L8) |
| E8 | [Combined Codex scan, lines 38–65](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/usage/parsers/codex.py#L38) |
| E9 | [Quota fallback, lines 139–161 and 247–264](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/usage/quota.py#L139) |
| E10 | [Active v2 scope and dependency table](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/docs/plan.md#L1), [planned display and exec boundaries](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/docs/slices/v2-02-desktop.md#L7) |
| E11 | [Combined reliability/UI/run slice](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/docs/slices/v2-05-alerts.md#L3), [current backup-state derivation](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/wall.py#L195) |
| E12 | [Wall theme switcher](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/web/wall.html#L214), [usage theme switcher](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/web/usage.html#L642), [nonce renderer](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/web/routes_wall.py#L14) |
| E13 | [Generated wiki provenance](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/wiki/AGENTS.md), [Ruff exclusion](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/pyproject.toml#L36) |
| E14 | [Hermes install/build verification, lines 957–1014](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/romper/apps.py#L957), [Hermes Desktop recipe](https://github.com/aduthekaddu/romper/blob/483a74a9812b5159419241591bd42327dd1b4369/catalog/hermes-desktop.toml) |

## Adoption boundary

These plans authorize no automatic production deletion. Implementation should use the existing pull-request workflow and required proof levels. A conditional item can remain on hold while independent, low-risk work ships. Before any destructive retirement, the release owner must have the concrete inventory, compatibility result, tested cleanup artifact, and tested rollback described in the delivery plan.

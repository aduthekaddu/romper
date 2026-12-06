# Draft pull request publisher and bot triggers

This slice lets an MCP client or HTTP coordinator publish a finished run as a draft pull request and lets external webhooks trigger runs safely. It builds on [Cloud-agent run manager and live steering](v2-03-runs.md) and completes [#13](https://github.com/aduthekaddu/romper/issues/13).

## Isolate publishing and inbound triggers

- Expose publishing through `[host] sudo romper run publish RUN_ID`, the `run_publish` MCP tool, and `POST /v1/runs/{id}/pr`. Require a token with the `runs:publish` scope for the run's configured repository. A `runs:create` token alone can never push a branch or open a pull request.
- Bind every publish request to the exact commit SHA (`revision_sha`) returned by the run's reviewed diff. Refuse the request if the run is still active or if the worktree tree SHA differs from the tree SHA of that commit (`revision_sha^{tree}`). Push to a deterministic branch name (`romper/<run-id>`) on the repository destination configured on the host.
- Run git fetch and branch push in a separate publisher helper outside the `romper-run` worker account, with `GIT_CONFIG_GLOBAL=/dev/null`, `core.hooksPath=/dev/null`, and no worker environment variables. Treat run output, commit messages, and branch contents strictly as untrusted data so a run cannot alter the remote URL or execute git hooks with publish credentials.
- Authenticate to GitHub with a GitHub App signing key or fine-grained token stored in `/etc/romper/secrets/` (`root:root`, mode `0600`). Mint short-lived installation access tokens scoped only to the configured repository with `contents:write` and `pull_requests:write`. Use the same read-scoped installation token in the host manager when fetching private base repositories before a run starts. See the [GitHub App installation token docs](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app) and the [pull request REST endpoint](https://docs.github.com/en/rest/pulls/pulls#create-a-pull-request).
- Reconcile partial failures idempotently. If the branch push succeeds and the pull request call fails or times out, a retry checks the remote branch tip against the bound revision SHA, finds any existing draft pull request for `romper/<run-id>`, creates one only if missing, and returns the draft pull request URL. Refuse to overwrite a remote branch whose tip was changed outside the publisher.
- Add an optional inbound trigger handler (`[host] sudo romper triggers serve` or route on `romper-runs`) that verifies HMAC signatures from GitHub, Slack, or Linear webhooks and starts runs through the internal API using a dedicated `runs:create` token restricted to approved repositories.
- Update `ARCHITECTURE.md`, `docs/host.md`, and `docs/threat-model.md` with the publisher credential boundary and trigger verification rules.

## Prove idempotent publishing and credential isolation

1. Cover revision-SHA binding, mismatched-SHA refusal, remote branch reconciliation, hook neutralization, and webhook signature verification in local pytest suites.
2. On the Ubuntu host, finish a run in an approved scratch repository. Confirm that finishing the run creates no remote branch or pull request, and that calling publish with a `runs:create` token is refused with HTTP 403.
3. Call `run_publish` from an MCP client on one run and `POST /v1/runs/{id}/pr` from an HTTP client on a second run using a `runs:publish` token. Read both draft pull requests back from GitHub and verify their base ref, branch name, draft state, and commit tree SHA against the reviewed diffs.
4. Simulate an interruption after branch push and another after pull request creation. Retry both publish calls and verify that GitHub has one branch and one draft pull request per run and that both retries return the original URL.
5. Advance the remote branch outside the publisher and retry. Confirm that romper refuses the push and preserves the remote branch. Confirm from inside a running worker sandbox that the publisher's secret under `/etc/romper/secrets/` is unreadable.

Follow [verify-romper](../../.agents/skills/verify-romper/SKILL.md) and post the sanitized draft pull request readback and host diff in the pull request comment.

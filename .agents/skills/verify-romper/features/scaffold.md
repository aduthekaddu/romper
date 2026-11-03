# Scaffold and local checks

The owner can discover romper's commands, and a contributor can run the same checks as CI without a host.

## Sub-features

- `scaffold.check` runs shell, Python, tests, and history secret checks.
- `scaffold.help` exposes setup usage, CLI usage, and the current version.
- `scaffold.ci` checks the PR's final head.

## How to get to it (user POV)

Run `make check` from the checkout. Use `[mac] ./setup --help`, `[mac] uv run --locked romper --help`, and `[mac] uv run --locked romper --version` for command discovery.

## Driving it with make and romper

Preconditions. Tools listed in `CONTRIBUTING.md` are installed. restic is available for real backup integration tests.

```sh
umask 077
mkdir -p .proof
chmod 700 .proof
set -o pipefail
make check 2>&1 | tee .proof/make-check.log
# [mac]
./setup --help
uv run --locked romper --help
uv run --locked romper --version
```

Require exit zero for each command. `make check` must reach gitleaks after ShellCheck, both Ruff checks, and pytest. Read the test summary for skipped coverage. Confirm help exposes the command modules actually present. Before reporting CI PASS, read the green check for the final head through the forge's PR checks view. CI pending is pending.

## Gotchas

- Level 1 is enough for this slice and prose-only changes. Host behavior changes still need their Level 3 recipes.
- `make check` scans history and tracked hygiene as well as changed code. Do not suppress a failing scanner.
- `make public-check` is an additional gate before making the repository public. It needs authenticated `gh` and is not a replacement for `make check`.

# Catalog apps and launchers

The owner opens pinned GUI apps and CLIs from the desktop, sees their installed versions and sign-in state, and keeps their sandboxes enabled.

## Sub-features

- `apps.inventory` compares every required install with the pinned version and hash or commit.
- `apps.launch` opens each app, confirms its window independently, and captures it.
- `apps.sandbox` verifies GUI process sandboxing and Chrome's sandbox page.
- `apps.cli` reads each CLI's version as the desktop account.
- `apps.mutations` installs or updates requested apps and preserves owner-removed dock icons.

## How to get to it (user POV)

Use the desktop dock, `[host] romper apps list`, and `[host] romper apps launch chrome`. Setup installs configured apps. `[host] romper apps install --all`, `update --all`, `remove chrome`, and `dock` are separate mutation entry points. Run them only when those changes are part of the authorized proof. Sign in privately once per vendor.

## Driving it with apps_smoke.py

Preconditions. Start the [host session](../references/host-session.md). Require Google Chrome on the Mac, active stream and desktop, exclusive desktop use, and the expected apps installed. For a full slice 3 proof, all recipes in `catalog/` are required. A deliberately restricted configured app list permits only a restricted feature verdict.

```sh
# [mac]
ssh "$HOST" sudo -n romper apps list --json --verify >"$proof/apps-list.private" 2>"$proof/apps-list-errors.private"
ssh "$HOST" sudo -n romper apps expected >"$proof/apps-expected.private" 2>"$proof/apps-expected-errors.private"
uv run --locked --group smoke python tests/apps_smoke.py "$HOST" --out "$proof/apps" >"$proof/apps.private" 2>&1
```

Require exit zero. Read `apps-smoke.json` privately. Compare its installed IDs and driven IDs with every recipe, not just the number reported by the script. Every required app must be installed and driven. Require an empty `failures` list, matching pinned versions, matching binary hashes or pinned source commits, and a successful `xdotool_search_name` for each app. Require each CLI's recorded `--version` output to match its pin.

For every GUI app require `sandbox_on = true`, no `--no-sandbox` flag, and sandboxed processes with a seccomp filter. Inspect each app screenshot and `chrome-sandbox.png`. Chrome's sandbox page must show the sandbox enabled. Inspect `dock.png` for expected launchers. Never post raw app window titles or sign-in screens.

For install or update changes, run the appropriate existing command inside the same wrapper before the smoke script, then compare the host changes with `apps expected` and package dependencies. For dock changes, remove only a run-created launcher, run `[host] romper apps dock` as the desktop user, and confirm it stays removed. Do not remove the owner's launcher for a test.

Clean up only windows and scratch files created by the drive. Leave installed apps and owner sign-ins intact. Finish the host session and require ownership comparison PASS.

## Gotchas

- The script iterates installed apps. Missing apps do not fail it. `--only` further narrows window proof and cannot establish full catalog coverage.
- The script compares local recipes against the installed host. Deploy runtime recipe changes before claiming they were tested.
- A source-built app needs its commit checked as well as its executable verification. `apps list --verify` rehashes binaries instead of trusting unchanged files.
- App removal is destructive. Test it on a disposable owner-authorized node. `host-diff.sh compare` rejects package removals, so preserve its raw verdict and audit exact recorded removals separately. Do not add a blanket package exception.

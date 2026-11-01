# Wrap every Level 3 run

Run this from a Bash shell on the Mac at the repository root. Use one shell for this setup, the selected feature recipe, cleanup, and `finish`. `HOST=romper` makes every SSH call use `ssh romper`. `HOSTNAME` in outward text denotes the private public hostname. Obtain it only inside a host process when needed.

Start before setup or any host mutation. The exit trap takes the after snapshot even when a recipe fails. It preserves the recipe failure. Raw output stays private.

```bash
# [mac]
set -euo pipefail
umask 077
mkdir -p .proof
proof=$(mktemp -d "$PWD/.proof/verify-romper.XXXXXX")
export proof
HOST=romper
export HOST
if ssh -o BatchMode=yes -o ConnectTimeout=10 "$HOST" 'sudo -n true && test -x /opt/romper/bin/romper && . /etc/os-release && test "$VERSION_ID" = 24.04 && test "$(uname -m)" = x86_64 && /opt/romper/bin/romper --version' >"$proof/doctor.private" 2>&1; then
  doctor_rc=0
else
  doctor_rc=$?
  echo 'BLOCKED: HOST is unavailable or not a supported installed node.'
  exit "$doctor_rc"
fi
if ssh "$HOST" sudo -n bash -s < remote/host-diff.sh >"$proof/before.private" 2>"$proof/before-errors.private"; then
  before_rc=0
else
  before_rc=$?
  echo 'BLOCKED: cannot snapshot HOST before verification.'
  exit "$before_rc"
fi
finish() {
  run_rc=$?
  trap - EXIT
  if ssh "$HOST" sudo -n bash -s < remote/host-diff.sh >"$proof/after.private" 2>"$proof/after-errors.private"; then after_rc=0; else after_rc=$?; fi
  if ssh "$HOST" bash -s deps /var/lib/romper/packages < remote/host-diff.sh >"$proof/deps.private" 2>"$proof/deps-errors.private"; then deps_rc=0; else deps_rc=$?; fi
  if [ "${reuse_expected:-0}" -eq 1 ]; then
    if test -f "$proof/expected.private"; then expected_rc=0; else expected_rc=1; fi
  else
    if ssh "$HOST" sudo -n romper apps expected >"$proof/expected.private" 2>"$proof/expected-errors.private"; then expected_rc=0; else expected_rc=$?; fi
  fi
  if bash remote/host-diff.sh compare "$proof/before.private" "$proof/after.private" "$proof/deps.private" "$proof/expected.private" >"$proof/host-diff.private" 2>&1; then compare_rc=0; else compare_rc=$?; fi
  if [ "$after_rc" -eq 0 ] && [ "$deps_rc" -eq 0 ] && [ "$expected_rc" -eq 0 ] && [ "$compare_rc" -eq 0 ]; then
    echo 'Host diff PASS: Every change belongs to romper.'
  else
    echo 'Host diff FAIL or BLOCKED: inspect private evidence before publication.'
    [ "$run_rc" -ne 0 ] || run_rc=1
  fi
  test -s "$proof/before.private" && test -s "$proof/after.private" || run_rc=1
  echo "Recipe exit: $run_rc; evidence retained in .proof/."
  exit "$run_rc"
}
trap finish EXIT
```

Only after the before snapshot, run the feature steps. Check every exit code. On failure, clean up run-created state, then `exit 1`. On success, clean up and `exit 0`. Either invokes `finish`. Do not leave this shell open with the after snapshot pending.

A fresh host has no installed CLI, so the installed-node doctor intentionally blocks. For the owner-authorized slice 2 bootstrap only, first use the same doctor without `test -x` and `romper --version`, confirm the supported OS and sudo, then snapshot, register the trap, and run `[mac] ./setup HOST` interactively. After setup, require the full doctor. Do not bypass a failed installed-node doctor for unrelated proofs.

`deps` reads `/var/lib/romper/packages` and expands installed dependencies. `apps expected` supplies the app profiles, apt settings, and keyrings that may be added. These allow files permit additions. They do not permit upgrades of preexisting packages or edits to preexisting apt files. Read every changed line and its ownership, even when the script prints `ok`. Snapshot success requires populated sections, not just a nonempty file.

Pass requires exit zero, `Every change belongs to romper.`, and no unexplained host change. The snapshot includes sockets with owning units, unit files, running services, packages, accounts, nftables tables, AppArmor, apt files, and Tailscale serve state. Never stop unrelated services to quiet a diff.

For a change that adds a `tailscale serve` entry, such as slice 5 or the planned slice 8, `compare` rejects every changed `tailscale-serve` line. Retain that raw failure. Compare those two JSON objects separately and prove that only the precise romper-owned entry changed, with every preexisting entry identical. For slice 5, Serve also creates frontend TCP listeners owned by `tailscaled.service`. After the exact Serve JSON check, read `Self.TailscaleIPs` privately and use `without_serve_sockets` in `tests/mcp_smoke.py` to remove only those addresses on the configured MCP HTTPS port with the exact unit and executable. Retain and check the raw listener diff. Compare copies of the snapshots with the checked Serve listeners and the `tailscale-serve` lines removed to check all other sections. Report both verdicts and the raw comparator failure. Never label the original comparison PASS or allow the whole serve configuration.

Before publishing, produce a separate sanitized report from allowlisted facts. Raw files here may expose IPs, machine names, and private paths. Keep them local. All later recipes inherit this wrapper, including blocked attempts and cleanup.

# Cloud-agent runs

You give a coding agent a run on a configured repository, steer it, stop it, and read its events, diff and artifacts, from the host CLI, over REST and SSE, and over MCP. Each run works in its own worktree inside the `romper-run` sandbox, and the host keeps a trusted snapshot of every turn.

## Sub-features

The verdict table has one row for each: `runs.service`, `runs.cli`, `runs.rest`, `runs.sse`, `runs.mcp`, `runs.auth`, `runs.events`, `runs.sandbox`, `runs.concurrency`, `runs.gui`, `runs.artifacts`, `runs.snapshots`, `runs.usage`, `runs.serve`, `runs.webhooks`, `runs.adapters`, and `runs.uninstall`.

## How to get to it (user POV)

Configure `[runs.repos.<slug>]` in the host's `romper.toml`. Create a token in a private terminal with `[host] sudo romper run token add NAME --scope runs:read,runs:create --repo SLUG`. Then use `[host] sudo romper run create`, `list`, `show`, `message`, `steer`, `interrupt`, `stop`, `resume`, `events`, `diff`, `artifacts` and `agents`; REST under `https://TAILNET_HOST:8445/v1/runs`; or the MCP endpoint at `https://TAILNET_HOST:8445/mcp`.

## Preconditions

- The [host session](../references/host-session.md) is open in this shell: doctor, before snapshot and the `finish` trap. A host that verifies itself has no SSH to itself. There, run the block below before the host session, which asks the host over `ssh` at once, and open the session in the same shell. Run both proofs with `--local` in place of `"$HOST"`, run `uv run --locked python tests/runs_smoke.py --local --setup --out "$proof/setup"` in place of `./setup "$HOST"`, and state that transport in the proof.

  ```bash
  # [host] runs on this machine what `ssh` would run on the other one
  mkdir -p .proof/bin
  cat >.proof/bin/ssh <<'SSH'
  #!/bin/bash
  while [[ $1 == -* ]]; do
    [[ $1 == -[oilpF] ]] && shift
    shift
  done
  shift
  exec bash -c "$*"
  SSH
  chmod 700 .proof/bin/ssh
  PATH=$PWD/.proof/bin:$PATH
  ```

- The `romper.toml` this checkout deploys carries the settings below, beside the operator's own. Step 2 makes the mirror all four slugs read. Both host proofs drive the `codex` agent on `fixture`, romper's own test worker, so it stays there until step 5.

  ```toml
  [runs]
  max_concurrent = 2

  [runs.gui]
  enabled = true

  [runs.agents.codex]
  worker = "fixture"
  max_concurrent = 2

  [runs.repos.scratch]
  path = "/srv/romper-proof/scratch.git"
  base_ref = "refs/heads/main"

  [runs.repos.hold]
  path = "/srv/romper-proof/scratch.git"
  base_ref = "refs/heads/hold"

  [runs.repos.probe]
  path = "/srv/romper-proof/scratch.git"
  base_ref = "refs/heads/probe"

  [runs.repos.gate]
  path = "/srv/romper-proof/scratch.git"
  base_ref = "refs/heads/gate"
  ```

- `[ports]` in the host's `romper.toml` leaves `runs_https` at 8445. The Serve comparison and `tests/runs_host_proof.py` name that port.
- No run is active on the host when the proof starts, and no other client creates one while it runs. The deploy stops the run service and both proofs restart it, which interrupts every active run on the host. Step 2 checks the first of these.
- `runs.webhooks` needs `[runs.webhooks]` with a receiver the operator runs, and a key from `[host] sudo romper run webhook key rotate`. Without both the row is BLOCKED.
- The operator agreed to the uninstall window. It stops the desktop, the stream and the tunnel for minutes. Without that consent the `runs.uninstall` row is BLOCKED.
- The real-turn budget is 12: one create for each of the nine agents, and three for the dual-transport, GUI and uninstall-survival runs. A rerun past it goes back to the operator.
- Level 1 skips the bubblewrap suites unless `ROMPER_TEST_BWRAP` names a usable binary. See `CONTRIBUTING.md`. Report each skip.

## Drive

1. Before any host change, confirm the session's before snapshot and record the desktop's state. Restore nothing later that the operator did not ask for.

   ```bash
   # [mac]
   type timeout >/dev/null # on a Mac, this and the next: brew install coreutils
   type sha256sum >/dev/null
   test -s "$proof/before.private"
   grep -q '^tailscale-serve ' "$proof/before.private"
   ssh "$HOST" sudo -n romper display list --json >"$proof/displays-before.private"
   ssh "$HOST" sudo -n romper record list --json >"$proof/recordings-before.private"
   ```

2. Deploy this checkout, make the proof mirror, keep the expected-changes file for the whole session, publish the run service, and compare the installed run code with the checkout.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n bash -s <<'SH'
   set -euo pipefail
   systemctl is-active --quiet romper-runs.service || case $? in
     3 | 4) exit 0 ;; # not active, or no such unit
     *) echo 'systemd did not say whether the run service is active' >&2; exit 1 ;;
   esac
   for state in queued starting running stopping; do
     romper run list --state "$state" --json |
       python3 -c 'import json, sys; sys.exit(bool(json.load(sys.stdin)["runs"]))' ||
       { echo "a run is $state, and the deploy would interrupt it: let it finish first" >&2; exit 1; }
   done
   SH
   git rev-parse HEAD >"$proof/head.private"
   ./setup "$HOST"
   ssh "$HOST" sudo -n python3 -I - mirror matrix <tests/runs_probe_marker.py
   ssh "$HOST" sudo -n romper apps expected >"$proof/expected.private"
   export reuse_expected=1
   ssh "$HOST" sudo -n romper run serve enable --json >"$proof/serve-enable.private"
   ssh "$HOST" sudo -n romper run serve status --json >"$proof/serve-status.private"
   (cd romper && find runs -name '*.py' -print0 | sort -z | xargs -0 sha256sum) >"$proof/hashes-checkout.private"
   ssh "$HOST" sudo -n bash -s >"$proof/hashes-host.private" <<'SH'
   cd "$(/opt/romper/tools/romper/bin/python -c 'import os, romper; print(os.path.dirname(romper.__file__))')"
   find runs -name '*.py' -print0 | sort -z | xargs -0 sha256sum
   SH
   diff "$proof/hashes-checkout.private" "$proof/hashes-host.private"
   ```

   `reuse_expected=1` makes `finish` reuse `expected.private`, because the uninstall leaves no CLI to ask. It is exported because the driver's uninstall phase refuses to run without it.

3. Read back what setup made, as root.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n bash -s >"$proof/setup-readback.private" <<'SH'
   set -euo pipefail
   systemctl is-active --quiet romper-runs.service
   test "$(stat -c '%a %U:%G' /run/romper-runs)" = '700 root:root'
   test "$(stat -c '%a %U:%G' /run/romper-runs/http.sock)" = '600 root:root'
   test "$(stat -c '%a %U:%G' /var/log/romper/runs-audit.jsonl)" = '600 root:root'
   /opt/romper/tools/romper/bin/python -c 'import sqlite3; from romper.runs.store import SCHEMA_VERSION; db = sqlite3.connect("file:/var/lib/romper/runs/runs.sqlite3?mode=ro", uri=True); assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION'
   # Each answer is taken whole first, so a command that breaks off is seen.
   rules=$(nft list table inet romper)
   profiles=$(aa-status)
   grep -q 8786 <<<"$rules"
   grep -q romper-run-bwrap <<<"$profiles"
   grep -q romper-runs.service /var/lib/romper/owned
   echo 'PASS setup readback'
   SH
   ```

4. Run the two host proofs. `tests/runs_host_proof.py` proves what happens on the host: the worker, its sandbox, its way out and its screen, the scheduler, and a restart and a crash. It reads three run tokens from root-only files, because `run token add` shows a bearer once, in a terminal. First make sure that nothing by their names is there and that they are revoked however this session ends. Then make them.

   ```bash
   # [mac]
   unrelated=romper-proof-unrelated.scope
   no_proof_tokens() {
     timeout 60 ssh "$HOST" sudo -n test ! -e /root/romper-proof &&
       timeout 60 ssh "$HOST" sudo -n romper run token list --json |
       python3 -c 'import json, sys; sys.exit(any(t["name"].startswith("proof-") for t in json.load(sys.stdin)["tokens"]))'
   }
   no_proof_tokens
   clean_proof() {
     local name
     for name in read poor other; do
       timeout 60 ssh "$HOST" sudo -n romper run token revoke "proof-$name" || true
     done
     timeout 60 ssh "$HOST" sudo -n systemctl stop "$unrelated" || true
     timeout 60 ssh "$HOST" sudo -n rm -rf /root/romper-proof || true
     no_proof_tokens || { echo 'FAIL cleanup: a proof token or its file is still on the host'; return 1; }
   }
   trap 'rc=$?; set +e; clean_proof || rc=$((rc ? rc : 1)); (exit "$rc"); finish' EXIT
   ```

   ```bash
   # [host], in a private terminal. Paste each bearer at the empty prompt after it.
   sudo mkdir -m 700 /root/romper-proof
   while read -r name scope repos <&3; do
     sudo romper run token add "proof-$name" --scope "$scope" --repo "$repos"
     sudo bash -c 'umask 077; IFS= read -rs bearer; printf "%s\n" "$bearer" >"$1"' - "/root/romper-proof/$name"
   done 3<<'TOKENS'
   read runs:read scratch,hold
   poor runs:stop scratch,hold
   other runs:read probe
   TOKENS
   ```

   ```bash
   # [mac]
   proof_rc=0
   host_proof() {
     local name=$1 rc=0
     shift
     uv run --locked --no-dev python tests/runs_host_proof.py "$HOST" --out "$proof/$name" "$@" || rc=$?
     # 2 is a proof with a BLOCKED check and no failed one.
     case $rc in 0 | 2) ;; *) proof_rc=$rc ;; esac
   }
   ssh "$HOST" "sudo -n sh -c 'setsid -f systemd-run --scope --quiet --unit=$unrelated sleep 3600 </dev/null >/dev/null 2>&1'"
   host_proof gate --unrelated-scope "$unrelated" --allow-service-restart
   host_proof service --service
   host_proof slice3e --slice3e --unrelated-scope "$unrelated" --allow-service-restart \
     --token-file /root/romper-proof/read --scope-poor-token-file /root/romper-proof/poor \
     --other-repo-token-file /root/romper-proof/other
   ssh "$HOST" sudo -n python3 -I - mirror egress <tests/runs_probe_marker.py
   host_proof egress --egress
   ssh "$HOST" sudo -n python3 -I - mirror matrix <tests/runs_probe_marker.py
   ```

   The `slice3e` proof always ends INCONCLUSIVE, because another step answers some of its rows. The driver below asks the MCP `agents_list`. Step 5 drives the real agents, and a `--gui` run of one of them shows a worker its own screen. The two `romper-web` rows need one finished desktop recording on the host to compare with, and stay BLOCKED without it.

   `tests/runs_smoke.py` proves what a client sees. It mints its proof tokens through `run token add` in a host terminal, so each bearer reaches client memory and never a file, and revokes every token it made. It drives each MCP tool, each REST and SSE route and the `romper run` commands, and compares their answers. It then runs the event catch-up across a disconnect and a `Last-Event-ID` reconnect, the token refusals, a recording, the idempotency replay, the concurrency burst and a service restart. The last line names whatever its table lists and the drive never called.

   ```bash
   # [mac]
   runs_rc=0
   uv run --locked python tests/runs_smoke.py "$HOST" --out "$proof/runs" || runs_rc=$?
   ```

   Each prints one sanitized verdict line per check. The raw readbacks stay under `$proof`.

5. Run the per-adapter matrix: one row each for `codex`, `claude`, `grok`, `agy`, `cursor-agent`, `opencode`, `hermes`, the generic `acp` and the generic `cli`. Each needs its real worker in `[runs.agents.<agent>]`. The default worker is `fixture`, romper's own test program, which is always `ready` and proves nothing about the agent. An agent that `run agents --json` lists with the fixture, or not as `ready`, is BLOCKED, with the reasons it prints, and spends no turn. Any other agent gets one real turn that changes a file, steered while it runs. Take `codex` last: set its worker to `codex` in the host's settings, restart `romper-runs.service`, run the block again with `adapters=codex`, then put `fixture` back and restart. Step 7 needs it there.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n romper run agents --json >"$proof/agents.private"
   ready=$(python3 -c 'import json, sys; print(" ".join(a["agent"] for a in json.load(open(sys.argv[1]))["agents"] if a["status"] == "ready" and a["worker"] != "fixture"))' "$proof/agents.private")
   settled=(completed interrupted stopped failed)
   run_id_of() { python3 -c 'import json, sys; print(json.load(sys.stdin)["run_id"])'; }
   within() { # SECONDS RUN STATE...: wait until the run is in one of the states, and leave the last one read in $state
     local deadline=$((SECONDS + $1)) run=$2
     shift 2
     while :; do
       state=$(timeout 60 ssh "$HOST" sudo -n romper run show "$run" --json |
         python3 -c 'import json, sys; print(json.load(sys.stdin)["state"])') || state=unread
       case " $* " in *" $state "*) return 0 ;; esac
       [ "$SECONDS" -lt "$deadline" ] || return 1
       sleep 5
     done
   }
   failed() { # NAME WHY: step 8 reads the file. The next try of NAME removes it.
     echo "FAIL runs.adapters $1: $2" | tee "$proof/adapter-$1-failed.private"
   }
   for agent in ${adapters:-claude grok agy cursor-agent opencode hermes acp cli}; do
     case " $ready " in
       *" $agent "*) ;;
       *) echo "BLOCKED runs.adapters $agent: no ready worker of its own on this host"; continue ;;
     esac
     rm -f "$proof/adapter-$agent-failed.private"
     run_id=$(timeout 60 ssh "$HOST" sudo -n romper run create --repo scratch --agent "$agent" --prompt "'Add a line to the end of NOTES.md. Then run the shell command sleep 90, and stop.'" --json | run_id_of) ||
       { failed "$agent" 'the run was not created'; continue; }
     if ! within 120 "$run_id" running "${settled[@]}"; then
       failed "$agent" 'its turn did not start in two minutes'
       timeout 60 ssh "$HOST" sudo -n romper run stop "$run_id" --json >/dev/null
       continue
     fi
     if [ "$state" = running ]; then
       timeout 60 ssh "$HOST" sudo -n romper run steer "$run_id" --prompt "'Also add a second line.'" --json >"$proof/adapter-$agent-steer.private" 2>&1 || true
       if grep -q steer_unsupported "$proof/adapter-$agent-steer.private"; then
         sleep 45 # its line is in the file by then, and its turn still runs
         timeout 60 ssh "$HOST" sudo -n romper run interrupt "$run_id" --json >"$proof/adapter-$agent-interrupt.private" 2>&1 || true
       fi
     else
       failed "$agent" "its turn was over before it could be steered: $state"
     fi
     if ! within 600 "$run_id" "${settled[@]}"; then
       failed "$agent" 'not settled in ten minutes'
       timeout 60 ssh "$HOST" sudo -n romper run stop "$run_id" --json >/dev/null
     fi
     timeout 60 ssh "$HOST" sudo -n romper run diff "$run_id" --json >"$proof/adapter-$agent-diff.private"
     timeout 60 ssh "$HOST" sudo -n romper run events "$run_id" --json >"$proof/adapter-$agent-events.private"
   done
   ```

   A `PASS` row needs the run `completed`, the changed file in its diff, and the steer recorded in its events. For an agent whose capabilities say `steer` is `none`, it needs the refusal `steer_unsupported`, the run `interrupted` by the interrupt that followed, and the changed file in its diff. If the turn ended before either landed, rerun it only within the budget: set `adapters` to that agent and run the block again. For a row whose evidence falls short, run `failed AGENT WHY` yourself, so that step 8 sees it.

   Then give one agent that passed a screen of its own. The fixture cannot look at a display, so the host proof leaves that row BLOCKED and this run answers it. It spends one more turn. A fixture run holds a second screen beside it for up to three minutes, and spends none.

   ```bash
   # [mac]
   gui_agent=claude
   rm -f "$proof/adapter-gui-failed.private"
   held=$(timeout 60 ssh "$HOST" sudo -n romper run create --repo gate --agent codex --gui --prompt "'Hold a screen beside the next run.'" --json | run_id_of)
   within 60 "$held" running
   beside=$(ssh "$HOST" sudo -n ls /tmp/.X11-unix | tr -d X | xargs)
   # The desktop's display and the held run's, by number.
   [[ " $beside " == *' 77 '* && $beside == *' '* ]]
   seen=$(timeout 60 ssh "$HOST" sudo -n romper run create --repo scratch --agent "$gui_agent" --gui --prompt "'Run this shell command and write all it prints to SCREEN.md: { xdpyinfo -display \$DISPLAY; for n in $beside; do xdpyinfo -display :\$n; done; ls /tmp/.X11-unix; } 2>&1'" --json | run_id_of)
   within 170 "$seen" "${settled[@]}" || failed gui 'the run with a screen did not settle in time'
   within 0 "$held" running || echo 'INCONCLUSIVE the screen beside it was gone before the agent was done'
   timeout 60 ssh "$HOST" sudo -n romper run stop "$held" --json >/dev/null
   timeout 60 ssh "$HOST" sudo -n romper run diff "$seen" --json >"$proof/adapter-gui-diff.private"
   ```

   It is a `PASS` when `xdpyinfo` answered for the run's own display, could not open any of the others, and the folder holds the run's own socket and no other. `xdpyinfo` tries the socket file and the abstract address of each.

6. Take the first comparator pass with the run service published. The Serve check needs the exact runs entry and leaves every other entry alone.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n bash -s < remote/host-diff.sh >"$proof/deployed.private"
   ssh "$HOST" bash -s deps /var/lib/romper/packages < remote/host-diff.sh >"$proof/deps-deployed.private"
   ssh "$HOST" sudo -n tailscale status --json >"$proof/tailscale-status.private"
   serve_check() {
     uv run --locked python - "$proof" "$1" <<'PY'
   import json, sys
   from pathlib import Path
   sys.path.insert(0, "tests")
   from mcp_smoke import compare_serve, without_serve_sockets
   proof, name = Path(sys.argv[1]), sys.argv[2]
   def serve(snapshot):
       line = next(l for l in snapshot.splitlines() if l.startswith("tailscale-serve "))
       value = line.split(" ", 1)[1]
       return {} if value == "absent" else json.loads(value)
   before_text = (proof / "before.private").read_text()
   after_text = (proof / f"{name}.private").read_text()
   before, after = serve(before_text), serve(after_text)
   if "8445" in (before.get("TCP") or {}):
       assert before == after, "Serve changed on a host already publishing runs"
       print("Serve unchanged; the addition path is unexercised")
   else:
       compare_serve(before, after, 8445, target="unix:/run/romper-runs/http.sock")
   ips = json.loads((proof / "tailscale-status.private").read_text())["Self"]["TailscaleIPs"]
   for label, text in (("before", before_text), (name, after_text)):
       kept = without_serve_sockets(text, ips, 8445)
       kept = "".join(l for l in kept.splitlines(keepends=True) if not l.startswith("tailscale-serve "))
       (proof / f"{label}-filtered-{name}.private").write_text(kept)
   print("Serve PASS: only romper's runs entry changed")
   PY
   }
   serve_rc=0
   serve_check deployed || serve_rc=$?
   bash remote/host-diff.sh compare "$proof/before.private" "$proof/deployed.private" "$proof/deps-deployed.private" "$proof/expected.private" >"$proof/host-diff-deployed.private" 2>&1 || true
   bash remote/host-diff.sh compare "$proof/before-filtered-deployed.private" "$proof/deployed-filtered-deployed.private" "$proof/deps-deployed.private" "$proof/expected.private" >"$proof/host-diff-deployed-filtered.private" 2>&1 || serve_rc=$?
   ```

   The raw comparison fails on the changed `tailscale-serve` line by design. Keep that failure and report it. The filtered comparison must pass.

7. Uninstall and reinstall, after every other step has left its state behind. Snapshot first. Before that, make sure no other client starts runs: the driver refuses while one has a run going, and it cannot see one that starts a moment later ([#105](https://github.com/aduthekaddu/romper/issues/105)).

   The driver's `--uninstall-reinstall` phase runs `[mac] ./setup HOST` first, because that is the way back and has to work before anything is taken away. It starts one run and leaves it active on purpose, takes the pre-uninstall digests, runs `[mac] uv run --locked romper uninstall HOST` twice, and reads back what must be gone and what must survive. Then it runs the setup twice and reads back what must be restored: every unit, the firewall rules, romper's own ledgers, the surviving store, one completed run's `revision_sha`, `tree_sha`, events, diff and recording as the service answers them, the surviving token, the usage totals unchanged, and a resumed turn of the run it left active that completes.

   From the first uninstall on, every failure is followed by the setup. If the driver itself is cut off, romper may be off the host: run `[mac] ./setup HOST` and revoke the token whose name starts with `proof-`. The driver prints both before it changes anything. On a host that verifies itself, the first is `[host] uv run --locked python tests/runs_smoke.py --local --setup --out NEW_DIR`.

   A setup on a host without romper downloads uv and every app again, which the setup before it does not. So the driver first has the host download each of those files and compares it with the digest romper pinned, and refuses when one is gone or is another file.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n bash -s < remote/host-diff.sh >"$proof/before-uninstall.private"
   uninstall_rc=0
   uv run --locked python tests/runs_smoke.py "$HOST" --uninstall-reinstall --out "$proof/uninstall" || uninstall_rc=$?
   ssh "$HOST" sudo -n bash -s < remote/host-diff.sh >"$proof/reinstalled.private"
   ssh "$HOST" bash -s deps /var/lib/romper/packages < remote/host-diff.sh >"$proof/deps-reinstalled.private"
   serve_check reinstalled || serve_rc=$?
   bash remote/host-diff.sh compare "$proof/before-filtered-reinstalled.private" "$proof/reinstalled-filtered-reinstalled.private" "$proof/deps-reinstalled.private" "$proof/expected.private" >"$proof/host-diff-reinstalled-filtered.private" 2>&1 || serve_rc=$?
   ```

   The driver's list of what must be gone holds the Serve check in the other direction: after the uninstall, the `:8445` and `:8443` entries are absent and every unrelated entry is unchanged. Never pass `--cloudflare`. A plain uninstall keeps `/etc/romper`, its run token and credential directories and the webhook key, the run data, the accounts, the packages, Tailscale and the Cloudflare objects.

8. Clean up and finish. Stop every proof run and remove its run directory after its readbacks. Take the proof settings out of the host's `romper.toml` and restart `romper-runs.service`, then remove the mirror they named and nothing beside it. The end of the shell revokes `proof-read`, `proof-poor` and `proof-other`, stops the unrelated scope and removes `/root/romper-proof`. If the shell itself was killed, run the lines of `clean_proof` by hand. Restore the desktop state recorded in step 1 only as far as the operator asked. Confirm each removal, and keep anything you cannot verify and say so. Then end the shell, which runs `finish` and the last comparison with the saved expected file.

   ```bash
   # [mac]
   ssh "$HOST" sudo -n grep -q runs_probe_marker.py /srv/romper-proof/scratch.git/description
   ssh "$HOST" sudo -n rm -rf /srv/romper-proof/scratch.git
   ssh "$HOST" sudo -n rmdir /srv/romper-proof
   test "$proof_rc" -eq 0
   test "$serve_rc" -eq 0
   # 2 is a drive with a BLOCKED or INCONCLUSIVE row and no failed one.
   [[ $runs_rc == [02] && $uninstall_rc == [02] ]]
   # Every adapter's last try, by the files `failed` wrote.
   for one in "$proof"/adapter-*-failed.private; do
     if [ -e "$one" ]; then cat "$one"; exit 1; fi
   done
   ```

## Verdicts

Each sub-feature gets PASS, FAIL, BLOCKED or INCONCLUSIVE. A missing host, consent, sign-in or credential is BLOCKED and is never replaced by a Tier 1 result. A check whose control did not hold, such as the `romper-web` denial with no desktop recording to compare against, is INCONCLUSIVE. Partial proof is INCONCLUSIVE. Any BLOCKED adapter leaves the Slice 3 completion claim INCONCLUSIVE until it is signed in and rerun.

Publish one sanitized PR comment: the head SHA, the deployed revision and hash readback, the Level 1 output, the verdict table, the per-adapter rows, both comparator verdicts with the raw Serve failure, cleanup, and every unrun check with its reason.

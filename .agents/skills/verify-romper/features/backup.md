# Encrypted backup and restore

The owner creates encrypted snapshots, restores into a separate folder, and sees scheduled backup and restore checks on the host.

## Sub-features

- `backup.roundtrip` restores synthetic content with the same SHA256 and desktop-user readability.
- `backup.readback` finds the created snapshot through an independent restic invocation.
- `backup.schedules` checks both installed timers, monthly check journal, and saved status.
- `backup.retention` compares surviving IDs from 40 controlled dates with overlapping calendar buckets.
- `backup.pause` persists pause state and reconciles schedules on resume and repeated setup.
- `backup.sources` discovers source machines and permits explicit read-only recovery from another source.

## How to get to it (user POV)

Setup enables backup only when configured. Use `[host] sudo romper backup now`, `list`, `sources`, `status`, `restore latest proof-backup`, `pause`, and `resume`. Restores appear under `/home/romper/restored/<UTC time>-<uuid>/`. The owner saves the encryption key once through `[host] sudo romper backup save-key` in a private, unrecorded terminal.

## Driving it with romper, restic, and backup_proof.py

Preconditions. Read [the live backup recipe](../../../../docs/backup-host-proof.md) and [backup behavior](../../../../docs/backup.md). Start the [host session](../references/host-session.md). Require an owner-configured repository, credentials already on the host, saved encryption key, and `proof-backup` in the configured includes. Confirm these privately without outputting config or credential values. If backup is paused, require owner intent before resuming it. Missing setup means BLOCKED, not a synthetic replacement for live proof.

1. `[mac]` If this change needs deployment, run `./setup "$HOST"` privately inside the host wrapper. Confirm the full installed-node doctor. `[host] sudo romper backup status --json` must be captured privately. Require backup unpaused and the key-saving step recorded. Do not run key display through an agent tool.
2. `[host]` In one Bash session, create synthetic content and record its digest. Refuse an existing folder.

   ```bash
   # [host]
   set -euo pipefail
   sudo -u romper bash -c 'set -euo pipefail; mkdir /home/romper/proof-backup; head -c 1024 /dev/urandom > /home/romper/proof-backup/marker'
   marker_digest=$(sudo -u romper sha256sum /home/romper/proof-backup/marker | cut -d ' ' -f 1)
   created_result=$(sudo romper backup now --json)
   printf '%s' "$created_result" | python3 -c 'import json,sys; assert json.load(sys.stdin)["created"] is True'
   created_id=$(printf '%s' "$created_result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["snapshot"])')
   snapshot_list=$(sudo romper backup list --json)
   sudo -u romper rm /home/romper/proof-backup/marker
   sudo -u romper rmdir /home/romper/proof-backup
   restore_result=$(sudo bash -c "umask 077; exec romper backup restore '$created_id' proof-backup --json")
   restore_destination=$(printf '%s' "$restore_result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["destination"])')
   restored_digest=$(sudo -u romper sha256sum "$restore_destination/marker" | cut -d ' ' -f 1)
   test "$marker_digest" = "$restored_digest"
   restored_id=$(printf '%s' "$restore_result" | python3 -c 'import json,sys; print(json.load(sys.stdin)["snapshot"])')
   case "$restored_id" in "$created_id"*) ;; *) exit 1 ;; esac
   sudo -u romper test ! -e /home/romper/proof-backup
   echo 'PASS restore digest matches; desktop user can read it; original remains absent'
   ```

   These variables retain the raw JSON without displaying it. Require `created = true`, and match the created and restored snapshot IDs. The restore uses the ID returned by `backup now`, so a scheduled run cannot change which snapshot it restores. A paused no-op is a failure to exercise this journey. Record only synthetic marker digests and reviewed snapshot IDs outwardly. Do not manufacture a permission test by changing the live restore parent's mode.
3. `[host]` Run this in the same host shell as step 2, so `created_id` is still set. Read snapshots independently with the same repository and credential files. This process never prints those values or personal metadata. It prints only count and a match assertion. It receives the ID captured from `backup now`, never a guessed ID.

   ```sh
   # [host]
   sudo /usr/bin/python3 - "$created_id" <<'PY'
   import json, os, pathlib, subprocess, sys, tomllib
   created_id = sys.argv[1]
   data = tomllib.loads(pathlib.Path('/etc/romper/romper.toml').read_text())['backup']
   created = subprocess.run(['romper', 'backup', 'list', '--json'], capture_output=True)
   assert created.returncode == 0, 'CLI snapshot readback failed'
   cli_ids = {row['id'] for row in json.loads(created.stdout)}
   assert cli_ids, 'No current-machine snapshots'
   assert any(str(found).startswith(created_id) for found in cli_ids), 'created snapshot missing from CLI list'
   env = {k: v for k, v in os.environ.items() if not k.startswith(('RESTIC_', 'AWS_', 'B2_', 'AZURE_', 'OS_'))}
   env['RESTIC_REPOSITORY'] = data['repository'].removeprefix('local:')
   env['RESTIC_PASSWORD_FILE'] = '/etc/romper/secrets/backup-password'
   names = data.get('credentials', ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'] if data['repository'].startswith('s3:') else [])
   for name in names:
       env[name] = pathlib.Path('/etc/romper/secrets/backup-' + name.lower()).read_text().strip()
   result = subprocess.run(['/opt/romper/bin/restic', 'snapshots', '--json'], env=env, capture_output=True)
   assert result.returncode == 0, 'Independent restic snapshot read failed'
   rows = json.loads(result.stdout)
   independent_ids = {row['id'] for row in rows}
   assert cli_ids <= independent_ids, 'Independent snapshots differ'
   assert any(str(found).startswith(created_id) for found in independent_ids), 'created snapshot missing from independent readback'
   print('PASS independent repository readback agrees with all CLI snapshot IDs')
   print('Independent snapshot count:', len(rows))
   PY
   ```

   The created-ID assertion prevents an older valid snapshot from substituting for this action.
4. `[mac]` Inspect installed schedules and run the monthly check. Capture journal and status privately, not in tool output.

   ```sh
   # [mac]
   ssh "$HOST" systemctl list-timers --all romper-backup.timer romper-restore-check.timer >"$proof/backup-timers.private" 2>&1
   ssh "$HOST" sudo -n systemctl start romper-restore-check.service >"$proof/backup-check-start.private" 2>&1
   ssh "$HOST" "sudo -n journalctl -u romper-restore-check.service --since '10 minutes ago' --no-pager" >"$proof/backup-journal.private" 2>&1
   ssh "$HOST" sudo -n romper backup status --json >"$proof/backup-status.private" 2>&1
   ```

   Both timers need a future next-run time. The new journal entry must contain `PASS: restored sample checksum matches the repository`. The text sits inside the command's JSON output, so match the substring, not a whole line. Require `restore_check.ok = true`, a fresh `time`, the same PASS `message`, and a nonempty `sha256` in status. The separate marker roundtrip above compares the original and restored digests. A preexisting PASS or a successful unit-file inspection does not prove this invocation.
5. `[host]` When pause behavior is affected, record the initial state, run `sudo romper backup pause`, require both timers disabled, and require `now` and `prune` to report paused without mutation. Run `sudo romper backup resume` only if the initial state was active. Require both next-run times again. `[mac]` Rerun `./setup "$HOST"` privately when installer persistence is affected and recheck schedule and pause state. Restore the initial state before ending the wrapper. Do not prune the live repository for a test.
6. Run the existing isolated retention proof, with restic on PATH and a new output directory. This command is local development work and needs no host.

   ```sh
   uv run --locked python tests/backup_proof.py --out "$proof/backup-local" >"$proof/backup-local.log" 2>&1
   ```

   Require exit zero. `result.json` must have equal `expected_sha256` and `restored_sha256`, `independent_snapshot_readback = true`, and `retention_seeded = 40`. `retention.json` must have `seeded = 40` and equal `expected_ids` and `observed_ids`. The script drives `backup prune --repo` against its own throwaway repository, with a synthetic key. The fixture uses the default 24 hourly, 7 daily, 4 weekly, and 6 monthly policy. If this change alters the policy, update the existing proof to cover it before claiming that policy passed.
7. `[host]` For source-selection changes, run `sudo romper backup sources --json` privately. Use an actual returned label for `backup list --source-machine` and `backup restore latest proof-backup --source-machine` only when that source has the synthetic path. Confirm a separate restore and unchanged source snapshots. Do not select a source for retention. An absent legacy or second source makes that recovery path BLOCKED.
8. Remove only this run's remaining synthetic marker if creation succeeded. Keep the verified restore until owner inspection. The local script removes its temporary data, repositories, and key on exit. Confirm `result.json`, `retention.json`, and the transcript survive. Finish the host session after cleanup and require its comparison PASS.

## Gotchas

- The local proof explicitly prints `INCONCLUSIVE full slice`. It does not verify R2, installed timers, host journal, host diff, or owner key saving. A full slice 4 pass requires every applicable live step too.
- Retention buckets overlap. Do not add the four counts and demand 41 distinct survivors. Compare exact independently computed IDs.
- Shell expansion of `~/` may name the SSH user's home. Use the relative path `proof-backup` with the CLI.
- Raw snapshot JSON and journals can contain personal paths. The older live recipe's raw metadata output must stay private under this skill's stricter output rule.
- Never remove another run's existing proof folder, restore tree, repository, key, snapshots, or pause state to manufacture a clean test.

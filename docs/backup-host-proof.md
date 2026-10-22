# Owner's live backup proof

Run this only during an owner-authorized testing pass. This procedure deploys the current checkout and creates a real encrypted backup. Keep the existing desktop, app sign-ins and unrelated host services intact. Use placeholders below with your own gitignored configuration. Never paste a key into a command, transcript or proof report.

1. `[mac]` Confirm that the reviewed backup branch is checked out. Add the `[backup]` example to `romper.toml`, supply the R2 destination, and add `proof-backup` to `includes`. Create the bucket and a bucket-scoped Object Read and Write token in R2. Do not enter credentials on the Mac.
2. `[mac]` Record the before state, run setup in an interactive terminal, then record the after state:

   ```sh
   ssh HOST sudo bash -s < remote/host-diff.sh > before.txt
   ./setup HOST
   ssh HOST sudo bash -s < remote/host-diff.sh > after.txt
   ssh HOST bash -s deps /var/lib/romper/packages < remote/host-diff.sh > deps.txt
   ssh HOST romper apps expected > expected.txt
   bash remote/host-diff.sh compare before.txt after.txt deps.txt expected.txt
   ```

   Attribute transient packagekit or fwupd activity if it appears. Do not change unrelated services to make the comparison pass. Stop if any unexplained change remains.
3. `[host]` Run `sudo romper backup save-key` in a private, unrecorded terminal. Follow SHOW and SAVED prompts. Record only that the owner saved the key, never its value.
4. `[host]` Create a marker as the desktop account, then record its digest. The command refuses an existing proof folder:

   ```sh
   sudo -u romper bash -c 'set -euo pipefail; mkdir /home/romper/proof-backup; head -c 1024 /dev/urandom > /home/romper/proof-backup/marker; sha256sum /home/romper/proof-backup/marker'
   sudo romper backup now
   sudo romper backup list --json
   sudo -u romper rm /home/romper/proof-backup/marker
   sudo -u romper rmdir /home/romper/proof-backup
   sudo bash -c 'umask 077; exec romper backup restore latest proof-backup'
   ```

   `[host]` Run `sudo -u romper sha256sum` against the exact restored marker path returned by the CLI. It must equal the first digest. This read must succeed as the desktop account. A root read does not prove access. The original folder must remain absent. An already-existing private restore parent must also become traversable after restore; do not change the live parent's mode just to manufacture this test.
5. `[host]` Independently invoke restic without printing credentials. This root Python process loads the named credential files into the child's environment. It prints only snapshot metadata:

   ```sh
   sudo /usr/bin/python3 - <<'PY'
   import json, os, pathlib, subprocess, tomllib
   data = tomllib.loads(pathlib.Path('/etc/romper/romper.toml').read_text())['backup']
   env = {k: v for k, v in os.environ.items() if not k.startswith(('RESTIC_', 'AWS_', 'B2_', 'AZURE_', 'OS_'))}
   env['RESTIC_REPOSITORY'] = data['repository']
   env['RESTIC_PASSWORD_FILE'] = '/etc/romper/secrets/backup-password'
   names = data.get('credentials', ['AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'] if data['repository'].startswith('s3:') else [])
   for name in names:
       env[name] = pathlib.Path('/etc/romper/secrets/backup-' + name.lower()).read_text().strip()
   result = subprocess.run(['/opt/romper/bin/restic', 'snapshots', '--json'], env=env, capture_output=True)
   if result.returncode:
       raise SystemExit('Independent restic snapshot read failed; no diagnostics printed.')
   print(json.dumps(json.loads(result.stdout), indent=2))
   PY
   ```

   Confirm that the snapshot ID matches the CLI result. Do not attach raw metadata with personal paths to an outward post.
6. `[host]` Read installed schedules and drive the monthly check:

   ```sh
   systemctl list-timers --all romper-backup.timer romper-restore-check.timer
   sudo systemctl start romper-restore-check.service
   sudo journalctl -u romper-restore-check.service --since '10 minutes ago' --no-pager
   sudo romper backup status --json
   ```

   Both timers need a next-run time. The journal and status must show PASS and a matching sample digest.
7. `[host]` Run `sudo romper backup pause`, check that both timers are disabled, then run `sudo romper backup resume` and read their next-run times again. Rerun setup once from `[mac]` and confirm that schedule and pause state are predictable. Do not perform app remove or reinstall proof.
8. For the isolated retention proof, run `uv run python tests/backup_proof.py --out /tmp/romper-backup-proof` in a development checkout with restic on PATH. It seeds 40 dated snapshots and compares the exact surviving IDs with independently derived overlapping calendar buckets.

Record the reviewed head SHA, make-check result, marker digests, sanitized snapshot IDs, timer results, restore-check journal result and host comparison. Until every applicable live check above is observed, the slice verdict remains INCONCLUSIVE. Pause the timers if the owner wants the implementation installed without scheduling backups after the test.

# Encrypted backup

Backup is optional. Without `[backup]`, setup asks for no backup credentials and enables no backup timers. All backup commands run on the Ubuntu host and require sudo. The CLI requests sudo when needed.

## Set up

1. Create an R2 bucket and an API token with Object Read and Write permission scoped to that bucket. Keep the Access Key ID and Secret Access Key for the host prompts. See [Cloudflare's R2 token instructions](https://developers.cloudflare.com/r2/api/tokens/).
2. `[mac]` Append [config/backup.example.toml](../config/backup.example.toml) to your gitignored `romper.toml`. Replace ACCOUNT and BUCKET in the repository destination. Include no credentials in that file or destination.
3. `[mac]` Run `./setup HOST` in an interactive terminal. The host prompts for the backend credentials, generates an encryption key and initializes or checks the repository. An existing repository must use the key already stored on this host. Setup never changes an existing key.
4. `[host]` In a private terminal, run `sudo romper backup save-key`. Type SHOW to display the generated encryption key, save it in your password manager, then type SAVED. This explicit step is the only key display. It requires a terminal and refuses another display after confirmation. Do not record this terminal or run the step through an agent.
5. `[host]` Run `sudo romper backup now`, then `sudo romper backup list`. Setup enables the hourly backup and monthly restore-check timers unless backup is paused.

The encryption key and credentials are root-owned, mode 0600 files named `backup-*` under `/etc/romper/secrets`. Keep the saved encryption key even if you uninstall romper. Losing both copies makes the encrypted repository unrecoverable. A replacement host needs the saved key installed privately as `/etc/romper/secrets/backup-password` before setup.

R2 is the documented default. `repository` accepts other [restic destinations](https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html), including a local absolute path or SSH. `credentials = []` needs no backend prompt. The allowed credential names cover S3, B2, Azure, Swift and authenticated REST repositories. External helpers, SSH trust and backend prerequisites must already be available to root. The installer grants the services write access to an explicitly configured local repository and keeps their filesystem protection enabled.

## Configure

`includes` contains literal paths relative to the romper home. Missing paths are skipped. The defaults include agent state, `projects`, app settings, the Chrome profile under `.config`, and the keyring. `excludes` accepts restic patterns. Caches, `node_modules`, build output and the `restored` folder are excluded. Backups of running applications are filesystem copies. Close an application before backing it up when its files need a consistent state.

`schedule` is a systemd calendar expression, `hourly` by default. Setup validates it before enabling timers. Retention defaults to 24 hourly, 7 daily, 4 weekly and 6 monthly snapshots. These calendar buckets overlap. They do not imply 41 distinct surviving snapshots. When there are fewer periods than requested, restic also keeps the oldest snapshot. Retention groups romper-tagged snapshots by host and tags, so changed include lists do not start another retention group. Unrelated snapshots are left alone.

## Isolate machines and recover another source

Each machine gets a random source label such as `romper-` followed by 32 hexadecimal characters. It is stored separately from the encryption key in `/var/lib/romper/backup/machine-id`, inside private root-owned backup state. `[host]` `sudo romper backup status` shows the label. Repeated setup keeps it. Normal backup, list, status, restore, prune and sample-check use that machine's label. Retention never selects another machine's snapshots.

The label is independent of the hostname and `/etc/machine-id`. A copied OS identity or default hostname does not select another machine's backup scope. Do not clone the backup state onto a different machine. A replacement host gets a fresh label; share the repository key and backend credentials through the private host setup procedure, then select the former machine only for recovery reads.

Discover repository sources and select one explicitly. All commands below run `[host]`:

```sh
sudo romper backup sources --json
sudo romper backup list --source-machine MACHINE --json
sudo romper backup restore latest projects --source-machine MACHINE
```

Source selection is available only for list and restore. Backup, prune and scheduled checks always use the current machine. Losing the local identity file creates a fresh scope; it never authorizes deletion from an old scope. Use sources to discover and recover the old data. Preserve the state file when continuing the same machine through setup or reinstall.

Snapshots written before machine scoping have source `romper`. Their origin cannot be established if the repository was shared. They remain untouched by normal retention. An upgraded machine's default list can therefore be empty until it creates a new snapshot. To inspect or recover legacy snapshots, run `[host]` `sudo romper backup list --source-machine romper` or `sudo romper backup restore latest projects --source-machine romper`. This explicit selection changes no snapshot and does not migrate or adopt legacy snapshots for deletion. A replacement host uses the same read-only procedure with the source label returned by sources.

## Pause and resume

`paused = true` prevents snapshot creation, retention and restore checks. `[host]` `sudo romper backup pause` also saves a persistent runtime pause and disables both timers. Repeated setup preserves that pause. To resume, set `paused = false` in the configuration, rerun setup if you changed the Mac copy, then `[host]` run `sudo romper backup resume`. If systemd fails, the command reports failure and keeps the saved pause state. Rerun pause or resume to reconcile the schedules.

Removing `[backup]` and rerunning setup disables owned backup timers. It preserves repository data and keys. A running operation finishes under its existing configuration. Backup operations use an exclusive host lock, and restic also locks its repository. A busy command fails with a retry message.

## Use and restore

Every command below runs `[host]`. Add `--json` to read the result as JSON.

```sh
sudo romper backup now
sudo romper backup list
sudo romper backup status
sudo romper backup restore latest ~/projects
sudo romper backup restore SNAPSHOT .config/google-chrome
sudo romper backup prune
sudo romper backup restore-check
sudo romper backup pause
sudo romper backup resume
```

Quote `~/projects` if your shell expands it to the SSH user's home rather than the romper home. Relative paths such as `projects` always refer to the romper home. Restore accepts `latest` or an unambiguous hexadecimal snapshot ID. It always creates a unique folder under `/home/romper/restored/<time>-<id>/` and reports the exact destination. It never writes to the original path. Restores reject traversal, paths outside the home, symlinks and special files. Inspect the restored data and copy it back yourself after stopping any application that uses it.

Restore explicitly gives its validated root-owned parent safe traverse permissions, including an existing private parent left by an earlier version. The desktop account owns the restored result and can read it even when the command runs under umask 077. The parent remains root-owned and non-writable by other accounts.

Monthly restore-check selects a nonempty regular file up to 1 MiB, restores it privately, verifies restic's checksums and compares SHA256 with the repository's copy. The source file may have changed since backup. The check removes its temporary files and records PASS or FAIL in the journal and in `backup status`. A failed check exits nonzero. No suitable sample is a failure. This sample check does not validate every file in the repository.

The timer also runs retention after a successful backup. `[host]` `sudo romper backup prune --repo /mnt/throwaway` applies the configured policy and key to an explicit alternate repository. This removes snapshots and unused data. Use it only for a repository you intend to prune.

Backup has no service runtime limit, so a long initial upload can finish. The monthly sample-check service retains its six-hour timeout. The backup lock prevents overlapping operations.

## Verify an installation

The reproducible local drive is `uv run python tests/backup_proof.py --out /tmp/romper-backup-proof`. It creates only synthetic data, drives the CLI, compares a restore digest, independently lists snapshots and tests retention with 40 controlled dates. It requires restic on PATH and never prints the ephemeral key.

The live-host proof requires an owner-controlled deployment and credentials. The owner-only secret handling stays in [the host proof recipe](backup-host-proof.md). Contributor steps and the host diff are in [verify-romper](../.agents/skills/verify-romper/SKILL.md). Unit-file inspection and local restic results do not prove that installed timers fired or that R2 is reachable.

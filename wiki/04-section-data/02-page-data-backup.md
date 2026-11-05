---
title: "Backup & Restore Flow"
wiki_page_id: "page-data-backup"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/backup.py](romper/backup.py)
- [romper/config.py](romper/config.py)
- [config/backup.example.toml](config/backup.example.toml)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [remote/install.d/70-backup.sh](remote/install.d/70-backup.sh)
- [tests/backup_proof.py](tests/backup_proof.py)
- [tests/test_backup.py](tests/test_backup.py)
</details>

# Backup & Restore Flow

The Backup & Restore Flow provides encrypted, automated, and isolated data protection for the romper environment. The system uses **restic** as the underlying engine to perform snapshots of the `romper` user's home directory and store them in an external repository.

This module automates the scheduling of backups via systemd timers, manages repository credentials, and enforces data retention policies. It prioritizes safety by ensuring restores are isolated from live data and verifies backup integrity through periodic restore checks.
Sources: [romper/backup.py:1-25](romper/backup.py#L1-L25), [ARCHITECTURE.md:46-50](ARCHITECTURE.md#L46-L50)

## Architecture and Components

The backup system consists of a Python manager class, a configuration structure, and systemd units for scheduling.

### Key Components

*  **Backup Class**: Orchestrates restic commands, manages locks, and handles credential environment setup.
*  **Paths Object**: Defines the filesystem structure, including the source home, state directory, and secrets storage.
*  **Systemd Timers**: `romper-backup.timer` triggers periodic backups, while `romper-restore-check.timer` triggers integrity audits.
*  **Secrets Storage**: Backup passwords and cloud credentials reside in `/etc/romper/secrets/` with strict 0600 permissions.

Sources: [romper/backup.py:53-70](romper/backup.py#L53-L70), [romper/backup.py:28-30](romper/backup.py#L28-L30), [ARCHITECTURE.md:46-50](ARCHITECTURE.md#L46-L50)

### System Data Flow

The following diagram illustrates how the Backup manager interacts with the host filesystem and the restic binary to reach the remote repository.

```mermaid
flowchart TD
    subgraph Host_Machine
        Config[romper.toml] --> Manager[Backup Manager]
        Secrets[/etc/romper/secrets/] --> Manager
        Home[/home/romper/] -- Source --> Restic[restic binary]
        Manager -- Exec --> Restic
        Lock[/run/romper-backup/lock] -- Mutual Exclusion --> Manager
    end
    Restic -- Encrypted Data --> Repo[Remote Repository]
```

Sources: [romper/backup.py:157-190](romper/backup.py#L157-L190), [config/backup.example.toml:1-15](config/backup.example.toml#L1-L15)

## Configuration

Backup behavior is defined in the `[backup]` section of `romper.toml`.

| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `repository` | String | (Required) | The restic destination (e.g., S3, B2, or local path). |
| `credentials` | List | `["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]` | Environment variables required for backend access. |
| `schedule` | String | `"hourly"` | Systemd calendar expression for backup frequency. |
| `includes` | List | See below | Literal paths relative to romper home to include. |
| `excludes` | List | See below | Path patterns to ignore during backup. |
| `paused` | Boolean | `false` | If true, stops all scheduled backup activity. |

### Default Paths
*  **Includes**: `.claude`, `.codex`, `.grok`, `.hermes`, `.cursor`, `projects`, `.config`, `.local/share/keyrings`.
*  **Excludes**: `**/.cache`, `**/node_modules`, `**/build`, `**/dist`, `**/__pycache__`.

Sources: [romper/config.py:16-36](romper/config.py#L16-L36), [config/backup.example.toml:1-22](config/backup.example.toml#L1-L22)

## Core Operations

### Backup Initialization (`configure`)
When you run setup, the system generates a random 48-character encryption key if one does not exist. It prompts for required backend credentials (like S3 keys) and stores them as root-owned files.
Sources: [romper/backup.py:202-225](romper/backup.py#L202-L225), [remote/install.d/70-backup.sh:31-33](remote/install.d/70-backup.sh#L31-L33)

### Performing Backups (`now`)
The backup process follows these steps:
1.  Checks if backups are globally paused.
2.  Identifies existing source paths from the `includes` list.
3.  Executes `restic backup` using a unique `machine-id` as the host identifier.
4.  Excludes the `restored/` directory to avoid recursive backups.

Sources: [romper/backup.py:252-280](romper/backup.py#L252-L280)

```mermaid
sequenceDiagram
    participant CLI as backup now
    participant Lock as flock
    participant Restic as restic binary
    participant Repo as Remote Repository

    CLI->>Lock: Acquire exclusive lock
    CLI->>CLI: Filter existing includes
    CLI->>Restic: Run backup command
    Restic->>Repo: Upload encrypted snapshots
    Repo-->>Restic: Snapshot ID
    Restic-->>CLI: Summary JSON
    CLI->>Lock: Release lock
```

Sources: [romper/backup.py:133-155](romper/backup.py#L133-L155), [romper/backup.py:252-280](romper/backup.py#L252-L280)

### Retention and Pruning (`prune`)
The system maintains a specific number of snapshots to manage storage costs. The default policy keeps 24 hourly, 7 daily, 4 weekly, and 6 monthly snapshots. Pruning occurs by grouping snapshots by host and tag.
Sources: [romper/config.py:48-53](romper/config.py#L48-L53), [romper/backup.py:339-364](romper/backup.py#L339-L364)

## Restore Mechanism

Restores are "isolated," meaning they never overwrite original files.

1.  **Selection**: You select a snapshot by its ID or the `latest` tag.
2.  **Staging**: The system restores the requested path to a temporary directory under `/var/lib/romper/backup`.
3.  **Verification**: The restic `restore` command uses the `--verify` flag.
4.  **Publishing**: The files are moved to a timestamped folder inside `/home/romper/restored/`.

### Security Checks
*  The system rejects restore paths containing `..` or escaping the home directory.
*  The system refuses to publish the restore if it contains symlinks or special device files.
*  The destination directory must be owned by the backup operator and not world-writable.

Sources: [romper/backup.py:382-446](romper/backup.py#L382-L446), [tests/test_backup.py:99-120](tests/test_backup.py#L99-L120)

## Integrity Audits (`restore-check`)

A dedicated timer runs a monthly restore check to ensure data is actually recoverable.
1.  It picks a random file under 1 MiB from the latest snapshot.
2.  It dumps the file content to calculate an expected SHA256 hash.
3.  It performs a full restore of that file to a temporary location.
4.  It compares the restored file's hash against the expected hash.
5.  It writes the result to `restore-check.json` for visibility on the status wall.

Sources: [romper/backup.py:482-518](romper/backup.py#L482-L518), [romper/wall.py:192-210](romper/wall.py#L192-L210)

## Implementation Details

### The Machine ID
To distinguish between different machines using the same repository, romper generates a persistent `machine-id` (e.g., `romper-af01...`). This ID is stored in the state directory and passed to restic via the `--host` flag.
Sources: [romper/backup.py:145-163](romper/backup.py#L145-L163)

### Lock Management
To prevent data corruption, only one backup or restore operation can run at a time. The system uses `fcntl.flock` on `/run/romper-backup/lock`.
Sources: [romper/backup.py:133-155](romper/backup.py#L133-L155), [tests/test_backup.py:276-288](tests/test_backup.py#L276-L288)

```python
# romper/backup.py:133-155
@contextmanager
def lock(self):
    _private_directory(self.paths.state)
    _private_directory(self.paths.lock.parent)
    fd = os.open(self.paths.lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise BackupError("unsafe backup lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError(
                "another backup operation is running; retry later"
            ) from None
        yield
    finally:
        os.close(fd)
```

## Summary
The Backup & Restore flow automates the complex task of securing agent data. By combining restic's encryption with systemd's reliability and strict isolation rules for restores, it ensures that your agent's environment can be recovered without risk to current operations. The periodic `restore-check` provides proactive confidence that the backup repository remains healthy and accessible.

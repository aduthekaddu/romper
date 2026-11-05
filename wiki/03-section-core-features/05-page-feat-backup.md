---
title: "Encrypted Backups"
wiki_page_id: "page-feat-backup"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/backup.py](romper/backup.py)
- [config/backup.example.toml](config/backup.example.toml)
- [romper/config.py](romper/config.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [remote/install.d/70-backup.sh](remote/install.d/70-backup.sh)
- [romper/wall.py](romper/wall.py)
- [tests/backup_proof.py](tests/backup_proof.py)
</details>

# Encrypted Backups

The Encrypted Backup system provides automated, secure snapshots of the romper environment to remote or local storage. It uses **restic** as the underlying engine to perform deduplicated, encrypted backups of specific paths within the user's home directory.

Backups run on a systemd-controlled schedule (defaulting to hourly) and store credentials securely on the host. The system supports various backends, including Cloudflare R2 via S3 compatibility, local disks, and SSH repositories.

Sources: [ARCHITECTURE.md:46-49](ARCHITECTURE.md#L46-L49), [config/backup.example.toml:1-12](config/backup.example.toml#L1-L12)

## Configuration

You configure backups by adding a `[backup]` section to your `romper.toml` file. This configuration defines the repository location, the credentials needed to access it, and the retention policy for old snapshots.

### Configuration Parameters

| Parameter | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `repository` | String | Required | The restic backend URL (e.g., `s3:https://...` or `/path/to/repo`). |
| `credentials` | List | `["AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"]` | Environment variables for backend authentication. |
| `schedule` | String | `"hourly"` | A systemd calendar expression for the backup timer. |
| `includes` | List | See below | Literal relative paths from the romper home to include. |
| `excludes` | List | See below | Patterns to exclude from the backup. |
| `paused` | Boolean | `false` | If true, prevents the backup timer from starting. |

Sources: [config/backup.example.toml:1-17](config/backup.example.toml#L1-L17), [romper/config.py:18-50](romper/config.py#L18-L50)

### Default Paths
The system includes sensitive agent data and configurations by default while excluding transient cache directories:
*  **Includes:** `.claude`, `.codex`, `.grok`, `.hermes`, `.cursor`, `projects`, `.config`, etc.
*  **Excludes:** `**/.cache`, `**/node_modules`, `**/__pycache__`, `**/dist`.

Sources: [romper/config.py:18-37](romper/config.py#L18-L37)

## Architecture and Data Flow

The backup system runs as a root-owned process on the host to ensure it can read all necessary files within the `romper` user's home. It uses a file-based locking mechanism to prevent concurrent backup operations.

```mermaid
flowchart TD
    subgraph Host
        Timer[romper-backup.timer] --> Service[romper-backup.service]
        Service --> CLI[romper backup now]
        CLI --> Lock[Acquire /run/romper-backup/lock]
        Lock --> Secrets[Read /etc/romper/secrets/]
        Secrets --> Restic[restic backup]
    end
    subgraph Storage
        Restic --> Remote[Cloudflare R2 / S3 / Local]
    end
```

*The diagram shows the trigger flow from a systemd timer to the final restic execution reaching remote storage.*

Sources: [romper/backup.py:108-124](romper/backup.py#L108-L124), [ARCHITECTURE.md:46-49](ARCHITECTURE.md#L46-L49), [remote/install.d/70-backup.sh:10-30](remote/install.d/70-backup.sh#L10-L30)

## Security and Secrets

Romper prioritizes security by keeping all backup credentials and encryption keys strictly on the host.
*  **Secrets Storage:** Credentials (like AWS keys) and the restic repository password are stored in `/etc/romper/secrets/`.
*  **Permissions:** These files are owned by `root` with `0600` permissions (read/write by owner only).
*  **Machine ID:** Each host generates a unique ID (e.g., `romper-uuid`) stored in `/var/lib/romper/backup/machine-id` to identify its snapshots in a shared repository.

Sources: [romper/backup.py:75-98](romper/backup.py#L75-L98), [romper/backup.py:138-154](romper/backup.py#L138-L154), [ARCHITECTURE.md:47-49](ARCHITECTURE.md#L47-L49)

### The save-key Procedure
Because romper generates a random repository password, you must manually save this key to prevent data loss if the host is destroyed.
1. Run `[host] sudo romper backup save-key`.
2. Type `SHOW` to display the password.
3. Copy the password to a secure manager.
4. Type `SAVED` to confirm and mark the process as complete.

Sources: [romper/backup.py:209-228](romper/backup.py#L209-L228), [remote/install.d/70-backup.sh:55](remote/install.d/70-backup.sh#L55)

## Operations

### Automated Maintenance (Pruning)
To manage storage costs, the system automatically prunes old snapshots based on a retention policy.

```python
# Default Retention Policy
# romper/config.py:53-57
@dataclass(frozen=True)
class Retention:
    hourly: int = 24
    daily: int = 7
    weekly: int = 4
    monthly: int = 6
```

Sources: [romper/config.py:53-57](romper/config.py#L53-L57), [romper/backup.py:339-361](romper/backup.py#L339-L361)

### Restore Process
Restores are designed to be safe and non-destructive.
1. You select a snapshot (e.g., `latest` or a specific ID).
2. You specify a path relative to the romper home.
3. The system extracts files into `/home/romper/restored/[timestamp]-[uuid]/`.
4. It **never** replaces live files automatically.

Sources: [romper/backup.py:377-436](romper/backup.py#L377-L436), [ARCHITECTURE.md:48-49](ARCHITECTURE.md#L48-L49)

### Health Monitoring
The system performs a monthly "Restore Check" via `romper-restore-check.timer`. It dumps a small sample file from the latest snapshot and verifies its SHA256 checksum against the repository to ensure data integrity. The current status is visible on the **Wall** interface.

| State | Description |
| :--- | :--- |
| `ok` | Last backup and restore check succeeded. |
| `running` | A backup operation is currently in progress. |
| `failed` | The last operation exited with an error. |
| `paused` | Backups are explicitly disabled by the user. |

Sources: [romper/backup.py:488-518](romper/backup.py#L488-L518), [romper/wall.py:157-175](romper/wall.py#L157-L175)

## Conclusion
The Encrypted Backup system ensures that agent states, projects, and configurations are resilient against host failure. By leveraging restic's encryption and deduplication, romper provides a secure, efficient backup solution that remains under the user's total control.

Sources: [romper/backup.py:15-20](romper/backup.py#L15-L20), [README.md:9](README.md#L9)

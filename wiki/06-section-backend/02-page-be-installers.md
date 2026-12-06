---
title: "Provisioning & Installation Scripts"
wiki_page_id: "page-be-installers"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [remote/install.sh](remote/install.sh)
- [remote/lib.sh](remote/lib.sh)
- [romper/apps.py](romper/apps.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [remote/uninstall.sh](remote/uninstall.sh)
- [romper/commands/node.py](romper/commands/node.py)
</details>

# Provisioning & Installation Scripts

Provisioning and installation scripts transform a fresh Ubuntu 24.04 x86_64 machine into a browser-accessible remote desktop environment. The system uses a combination of Bash scripts for low-level host configuration and Python modules for high-level application management and service orchestration.

The provisioning process follows a structured sequence: initial setup via SSH from a local machine, root-level installation on the host, and iterative configuration through specialized scripts. This modular approach ensures that each component—such as the firewall, desktop environment, and Cloudflare tunnel—is configured in a predictable and repeatable manner.
Sources: [ARCHITECTURE.md:4-9](ARCHITECTURE.md#L4-L9), [remote/install.sh:8-13](remote/install.sh#L8-L13)

## Installation Architecture

The installation logic is split between the local machine (Mac/Source) and the remote host. The local machine orchestrates the transfer and initiates the process, while the host executes the actual provisioning.

### Orchestration Flow
The high-level flow of a romper installation involves building the software package locally and executing the remote installer over SSH.

```mermaid
flowchart TD
    Local[Local Machine] -->|ssh.install| Build[Build Romper Wheel]
    Build -->|scp| Host[Remote Host]
    Host -->|remote/install.sh| Core[Install Core: uv, romper]
    Core -->|remote/install.d/*.sh| Scripts[Run Numbered Scripts]
    Scripts -->|romper start| Services[Start Systemd Services]
```

This diagram represents the progression from local initiation to the final service startup on the host.
Sources: [ARCHITECTURE.md:4-9](ARCHITECTURE.md#L4-L9), [romper/commands/node.py:65-71](romper/commands/node.py#L65-L71)

### Key Components
The following table describes the primary scripts and directories involved in provisioning:

| Component | Path | Description |
| :--- | :--- | :--- |
| **Main Installer** | `remote/install.sh` | Orchestrates the root-level setup on the host. |
| **Helper Library** | `remote/lib.sh` | Contains shared Bash functions for locking, package management, and file operations. |
| **Provisioning Modules** | `remote/install.d/` | Numbered Bash scripts that configure specific subsystems (e.g., `10-base.sh`). |
| **Python Installer** | `romper/apps.py` | Manages the application catalog, including binary, deb, and script installs. |
| **Uninstaller** | `remote/uninstall.sh` | Removes romper-managed resources while preserving user data. |

Sources: [remote/install.sh:10-14](remote/install.sh#L10-L14), [remote/lib.sh:5-20](remote/lib.sh#L5-L20), [ARCHITECTURE.md:4-7](ARCHITECTURE.md#L4-L7)

## Host Setup Logic

The `remote/install.sh` script serves as the entry point for host-side provisioning. It performs environment validation, installs the `uv` package manager, and deploys the romper Python package.

### Environment Validation
Before making changes, the script validates that the host is running Ubuntu 24.04 on x86_64 architecture and that the script is running with root privileges. It also executes a `preflight` check to ensure romper-named resources do not already exist on the host unless romper created them.
Sources: [remote/install.sh:15-20](remote/install.sh#L15-L20), [remote/lib.sh:186-205](remote/lib.sh#L186-L205)

### Idempotency and Locking
The system enforces single-process execution using a host-wide lock file located at `/run/romper.lock`. This prevents concurrent installations or uninstalls from damaging the system state.
Sources: [remote/lib.sh:142-146](remote/lib.sh#L142-L146), [romper/apps.py:46-47](romper/apps.py#L46-L47)

```bash
# Example of host locking in remote/lib.sh
lock_host() {
  exec 9>"${LOCK:-/run/romper.lock}"
  flock -n 9 || die 'another romper setup, uninstall or apps change is running on this host.'
  export ROMPER_LOCK_FD=9
}
```

Sources: [remote/lib.sh:142-146](remote/lib.sh#L142-L146)

## Application Provisioning

Once the core romper package is installed, the `romper/apps.py` module manages the installation of pinned agent applications and CLIs.

### Installation Formats
Romper supports multiple installation formats to accommodate different vendor delivery methods:
*  **deb**: Installs Debian packages via `apt-get` with non-interactive settings.
*  **binary**: Downloads a single binary and places it in `/opt/romper/apps/`.
*  **tar**: Unpacks a tar archive, supporting both single-member extraction and full bundles.
*  **script**: Runs a vendor-provided installation script as the non-privileged `romper` user.
*  **build**: Executes a build command as the `romper` user and moves the output to root-owned directories.

Sources: [romper/apps.py:1-10](romper/apps.py#L1-L10), [romper/apps.py:480-580](romper/apps.py#L480-L580)

### Security Constraints
Applications are installed into `/opt/romper/apps/`, where only root can modify them. For vendor scripts or builds, romper uses `setpriv --no-new-privs` to ensure these processes cannot gain root access.
Sources: [romper/apps.py:1-10](romper/apps.py#L1-L10), [romper/apps.py:176-187](romper/apps.py#L176-L187)

```mermaid
flowchart TD
    AppReq[App Install Request] --> Resolve[Resolve Dependencies]
    Resolve --> Preflight[Check for Existing Files]
    Preflight --> Fetch[Fetch & Verify SHA256]
    Fetch --> Install[Install to /opt/romper/apps]
    Install --> Wrapper[Create Binary Wrapper]
    Wrapper --> Desktop[Generate Desktop Entry]
```

This diagram shows the lifecycle of an application installation managed by the Python module.
Sources: [romper/apps.py:408-468](romper/apps.py#L408-L468)

## Uninstallation and Cleanup

The `remote/uninstall.sh` script reverses the provisioning process. It is designed to be safe, only removing resources that were explicitly recorded in the romper ownership ledger.

### Ownership Ledger
Romper maintains a ledger at `/var/lib/romper/owned`. This file contains a list of every path, systemd unit, or firewall table created by the project. The uninstaller reads this ledger to determine what can be safely deleted.
Sources: [remote/lib.sh:22-24](remote/lib.sh#L22-L24), [remote/uninstall.sh:17-21](remote/uninstall.sh#L17-L21)

### Preservation of Data
The uninstaller intentionally leaves certain components to avoid data loss:
*  The `romper` user account and its home directory.
*  Tailscale installation and identity.
*  Backup repositories, encryption keys, and credentials.
*  The private audit log and token hashes.

Sources: [remote/uninstall.sh:100-112](remote/uninstall.sh#L100-L112)

## Summary

The Provisioning & Installation Scripts provide a robust, idempotent framework for deploying romper. By combining Bash for host-level tasks and Python for application management, the system ensures that the remote desktop environment is secure, manageable, and easily updatable. The use of an ownership ledger and host-wide locking protects the integrity of the host machine during lifecycle operations.
Sources: [ARCHITECTURE.md:4-9](ARCHITECTURE.md#L4-L9), [remote/lib.sh:186-205](remote/lib.sh#L186-L205), [romper/apps.py:1-10](romper/apps.py#L1-L10)

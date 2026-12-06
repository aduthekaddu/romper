---
title: "Getting Started & Installation"
wiki_page_id: "page-setup"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [README.md](README.md)
- [config/romper.example.toml](config/romper.example.toml)
- [remote/install.sh](remote/install.sh)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [remote/lib.sh](remote/lib.sh)
- [romper/commands/node.py](romper/commands/node.py)
- [romper/provision/ssh.py](romper/provision/ssh.py)
</details>

# Getting Started & Installation

romper transforms a single Ubuntu machine into a browser-accessible desktop environment optimized for both human users and AI agents. It integrates a remote Xfce desktop, automated application management, and Model Context Protocol (MCP) tools into a cohesive system secured by Cloudflare Access and Tailscale.

Sources: [README.md:3-8](README.md#L3-L8), [ARCHITECTURE.md:3-8](ARCHITECTURE.md#L3-L8)

## System Requirements

The installation requires specific environments for the local controller (Mac) and the target server (Host).

| Component | Requirement | Purpose |
| :--- | :--- | :--- |
| **Host OS** | Ubuntu 24.04 x86_64 | Target machine for the desktop. |
| **Host SSH** | Key-based authentication | Passwordless SSH access for the installer. |
| **Local OS** | macOS | Controller machine for running setup scripts. |
| **Local Tool** | `uv` | Python package manager and build tool. |
| **Infrastructure** | Cloudflare Domain | Domain for the desktop address (e.g., `romper.example.com`). |
| **Connectivity** | Tailscale | Required for secure MCP and fast-lane access. |

Sources: [README.md:10-21](README.md#L10-L21)

## Installation Architecture

The installation process follows a controller-agent pattern. You run the setup from your Mac, which builds the software and provisions the remote host.

```mermaid
flowchart TD
    subgraph Local_Mac
        A[Clone Repo] --> B[Edit romper.toml]
        B --> C[Run ./setup HOST]
        C --> D[uv build wheel]
    end
    subgraph Remote_Ubuntu_Host
        E[Receive Wheel & Scripts] --> F[remote/install.sh]
        F --> G[Provision User Accounts]
        G --> H[Configure Cloudflare Tunnel]
        H --> I[Start systemd Services]
    end
    D -- SSH/SFTP --> E
```

The `./setup` command performs three primary tasks: it builds a Python wheel of the romper package, copies it to the host over SSH, and executes `remote/install.sh` as the root user.

Sources: [ARCHITECTURE.md:3-5](ARCHITECTURE.md#L3-L5), [romper/provision/ssh.py:101-112](romper/provision/ssh.py#L101-L112)

## Installation Procedure

Follow these steps to deploy romper to your host.

### 1. Local Configuration
Clone the repository and prepare your configuration file.

```bash
git clone https://github.com/aduthekaddu/romper.git
cd romper
cp config/romper.example.toml romper.toml
```

Edit `romper.toml` to specify your Cloudflare domain, your email for Access, and which apps to install.

Sources: [README.md:27-32](README.md#L27-L32), [config/romper.example.toml:1-55](config/romper.example.toml#L1-L55)

### 2. Cloudflare API Token
Create a custom Cloudflare API token with the following permissions:
*  Account, Access: Apps and Policies (Edit)
*  Account, Access: Organizations (Edit)
*  Account, Cloudflare Tunnel (Edit)
*  Zone, Zone (Read)
*  Zone, DNS (Edit)

Sources: [README.md:33-39](README.md#L33-L39)

### 3. Execute Setup
Run the setup script from your Mac, providing the SSH target.

```bash
./setup user@host-ip
```

The script prompts you for the Cloudflare API token and a Tailscale auth key if Tailscale is not yet configured on the host. It stores these secrets in `/etc/romper/secrets/` on the host, readable only by root.

Sources: [README.md:41-47](README.md#L41-L47), [romper/commands/node.py:107-112](romper/commands/node.py#L107-L112)

## Host Provisioning Logic

When `remote/install.sh` runs, it executes a series of scripts in `remote/install.d/` to configure the system.

```mermaid
sequenceDiagram
    participant I as install.sh
    participant L as lib.sh
    participant H as Host System
    I->>L: lock_host()
    Note over I,L: Prevents concurrent installs
    I->>L: preflight()
    Note over I,L: Checks for existing unowned files
    I->>H: Create /opt/romper
    I->>H: Install uv & romper wheel
    I->>H: Create 'romper' & 'romper-tunnel' accounts
    I->>H: Configure nftables firewall
    I->>H: Start systemd units
```

### Preflight Checks
Before changing the system, romper ensures it does not overwrite existing configuration. It checks for:
*  Existing accounts named `romper` or `romper-tunnel`.
*  Existing files in `/opt/romper` not marked as romper-owned.
*  Existing systemd units shadowing romper service names (e.g., `romper-desktop.service`).

Sources: [remote/lib.sh:185-207](remote/lib.sh#L185-L207), [remote/install.sh:17-21](remote/install.sh#L17-L21)

### User Accounts and Permissions
The installer creates two specific accounts:
*  `romper`: Owns the Xfce desktop session and agent applications.
*  `romper-tunnel`: Runs the `cloudflared` process with minimal privileges.

If `agent_root = true` is set in `romper.toml`, the installer adds a sudoers entry and Polkit rule to allow the `romper` user passwordless root access.

Sources: [ARCHITECTURE.md:6-9](ARCHITECTURE.md#L6-L9), [remote/lib.sh:221-240](remote/lib.sh#L221-L240)

## Configuration Options

Primary configuration resides in `/etc/romper/romper.toml` on the host.

| Section | Option | Description | Default |
| :--- | :--- | :--- | :--- |
| `[access]` | `hostname` | The domain used to access the desktop. | N/A |
| `[desktop]` | `agent_root` | Grants the `romper` user passwordless sudo access. | `false` |
| `[desktop]` | `max_width` | Maximum horizontal resolution for the X server. | `3840` |
| `[apps]` | `install` | List of app IDs or "all" to install from the catalog. | `"all"` |
| `[ports]` | `web` | Internal loopback port for romper web pages. | `8783` |

Sources: [config/romper.example.toml:1-40](config/romper.example.toml#L1-L40)

## Security and Verification

Installation creates an ownership ledger at `/var/lib/romper/owned`. This file tracks every path and nftables table created by the installer.

*  **Firewall**: The installer configures `nftables` to reset TCP connections to romper's loopback ports unless the user is `romper` or `romper-tunnel`.
*  **Secrets**: API tokens and keys are never stored on the Mac; they are passed directly to the host via SSH and stored with `0600` permissions.
*  **Update**: Running `./setup` again updates the host. It only prompts for missing secrets and restarts services if `romper.env` changes.

Sources: [ARCHITECTURE.md:10-15](ARCHITECTURE.md#L10-L15), [remote/lib.sh:25-35](remote/lib.sh#L25-L35), [remote/install.sh:58-67](remote/install.sh#L58-L67)

Installation is complete once you can navigate to `https://HOSTNAME` and authenticate via Cloudflare Access. After the first login, you must sign in to each application within the browser-streamed desktop.

Sources: [README.md:48-52](README.md#L48-L52)

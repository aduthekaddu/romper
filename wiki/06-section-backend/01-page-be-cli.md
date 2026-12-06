---
title: "CLI Commands Structure"
wiki_page_id: "page-be-cli"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/cli.py](romper/cli.py)
- [romper/commands/\_\_init\_\_.py](romper/commands/__init__.py)
- [romper/commands/node.py](romper/commands/node.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [CONTRIBUTING.md](CONTRIBUTING.md)
- [AGENTS.md](AGENTS.md)
</details>

# CLI Commands Structure

The romper CLI (Command Line Interface) provides the primary interface for managing browser-based desktops on Ubuntu hosts. It handles host provisioning, application management, and system control through a modular command structure. The system operates as a single Python package that users execute on both local Mac machines and remote Ubuntu hosts.

Sources: [ARCHITECTURE.md:4](ARCHITECTURE.md#L4), [README.md:1](README.md#L1)

## Command Architecture

The CLI uses a decentralized plugin-based architecture. A central loader in `romper/cli.py` automatically imports every module located in the `romper/commands/` directory. This design allows developers to add new features or subcommands without modifying the core entry point.

### Automatic Command Registration
Each module in `romper/commands/` must define a `register(subparsers)` function. The main CLI entry point calls this function to attach the module's subcommands to the primary `argparse` parser.

```mermaid
graph TD
    Main[romper.cli:main] --> Loader[Module Loader]
    Loader --> ModA[romper/commands/node.py]
    Loader --> ModB[romper/commands/apps.py]
    Loader --> ModC[romper/commands/usage.py]
    ModA -- register --> Parser[Argparse Subparsers]
    ModB -- register --> Parser
    ModC -- register --> Parser
    Parser --> Execute[Dispatch command]
```

The diagram shows how `cli.py` loads modules to populate the command tree. 
Sources: [ARCHITECTURE.md:8-10](ARCHITECTURE.md#L8-L10), [CONTRIBUTING.md:14-17](CONTRIBUTING.md#L14-L17)

## Core Command Categories

Commands are classified by their target environment, marked as `[mac]` or `[host]` in documentation and help text.

| Command Group | Environment | Purpose |
| :--- | :--- | :--- |
| `node` | `[mac]` / `[host]` | Provisions the host, configures Cloudflare, and manages Tailscale. |
| `apps` | `[host]` | Installs, updates, removes, or launches catalog applications. |
| `usage` | `[host]` | Manages the SQLite usage ledger and serves the usage web portal. |
| `stop`/`start` | `[host]` | Controls the tunnel, desktop display, and Selkies streams. |
| `sync` | `[mac]` | Synchronizes usage data from the host to the local machine. |

Sources: [ARCHITECTURE.md:19-21](ARCHITECTURE.md#L19-L21), [AGENTS.md:13](AGENTS.md#L13), [romper/commands/node.py:12-45](romper/commands/node.py#L12-L45)

## Implementing a New Command

To add a new command to romper, you must create a new Python file in the `romper/commands/` directory.

### Requirements for Command Modules
1. **Filename**: Must be descriptive (e.g., `feature.py`).
2. **Register Function**: Must accept a `subparsers` object from `argparse`.
3. **Execution Logic**: Should map actions to handler functions using `set_defaults(run=handler_function)`.

### Implementation Example
The following snippet demonstrates the structure required for a command module.

```python
# romper/commands/example.py

import argparse

def register(subparsers) -> None:
    parser = subparsers.add_parser("greet", help="Print a greeting.")
    parser.add_argument("name")
    parser.set_defaults(run=run_greet)

def run_greet(args: argparse.Namespace) -> int:
    print(f"Hello, {args.name}")
    return 0
```

Sources: [CONTRIBUTING.md:14-17](CONTRIBUTING.md#L14-L17), [romper/commands/node.py:12-23](romper/commands/node.py#L12-L23)

## Execution Flow

When a user runs a command, the CLI follows a specific sequence to validate environment settings and dispatch logic.

```mermaid
sequenceDiagram
    participant User as User/Agent
    participant CLI as romper.cli
    participant Cmd as Command Module
    participant Host as Host System
    
    User->>CLI: romper node install HOST
    CLI->>CLI: Load all modules in romper/commands/
    CLI->>Cmd: node.register(subparsers)
    CLI->>CLI: Parse Arguments
    CLI->>Cmd: run_install(args)
    Cmd->>Host: SSH/Provisioning Actions
    Host-->>Cmd: Success/Error
    Cmd-->>User: Result Output
```

The sequence diagram illustrates the lifecycle of a single CLI command from invocation to execution.
Sources: [romper/cli.py](romper/cli.py), [romper/commands/node.py:53-58](romper/commands/node.py#L53-L58)

## Security and Permissions

The CLI structure enforces specific security boundaries:
* **Root Access**: Commands that modify system files, firewall rules, or systemd units require `sudo`.
* **Secret Handling**: Secrets are never stored on the Mac; they are typed at a prompt and sent to the host's `/etc/romper/secrets/` directory.
* **Agent Root**: If `agent_root` is enabled in `romper.toml`, the `romper` user account (which the CLI often operates under) gains passwordless sudo privileges.

Sources: [ARCHITECTURE.md:10-12](ARCHITECTURE.md#L10-L12), [AGENTS.md:16-17](AGENTS.md#L16-L17), [README.md:46-48](README.md#L46-L48)

## Summary

The romper CLI structure promotes extensibility through its dynamic loading of command modules. By decoupling the central parser from individual feature logic, it allows for a clean separation between provisioning, application management, and system auditing. This design supports both manual developer use and automated interaction by AI agents.

Sources: [ARCHITECTURE.md:8-10](ARCHITECTURE.md#L8-L10), [CONTRIBUTING.md:14-17](CONTRIBUTING.md#L14-L17)

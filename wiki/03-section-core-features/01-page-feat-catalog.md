---
title: "App Catalog & Management"
wiki_page_id: "page-feat-catalog"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/catalog.py](romper/catalog.py)
- [romper/apps.py](romper/apps.py)
- [romper/commands/apps.py](romper/commands/apps.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/test_catalog.py](tests/test_catalog.py)
- [tests/test_apps.py](tests/test_apps.py)
</details>

# App Catalog & Management

App Catalog & Management provides a structured system to define, install, and maintain software within the Romper environment. It uses a "pinned recipe" approach where every application version and its cryptographic hash are explicitly defined in TOML files. This ensures that the environment remains predictable and secure, especially when driven by automated agents.

The system handles both Graphical User Interface (GUI) applications, which run within an Xfce desktop, and Command Line Interface (CLI) tools. It manages the full lifecycle of an application, including dependency resolution, sandboxing via AppArmor, and verifying sign-in states for the user.
Sources: [romper/catalog.py:1-7](romper/catalog.py#L1-L7), [ARCHITECTURE.md:1-5](ARCHITECTURE.md#L1-L5), [README.md:1-10](README.md#L1-L10)

## The Catalog System

The catalog acts as the source of truth for all available applications. Each application is defined by a `Recipe` stored in a `.toml` file located in `catalog/`.

### Recipe Data Structure

A `Recipe` contains all metadata required to fetch, install, and run an app. This includes its `id`, `name`, `version`, and the `Source` format (e.g., `.deb`, `binary`, `tar`, `script`, or `build`).

```mermaid
classDiagram
    class Recipe {
        +str id
        +str name
        +str kind
        +str version
        +Source source
        +SignIn signin
        +tuple extras
        +tuple launch
        +str apparmor
    }
    class Source {
        +str format
        +Download download
        +str package
        +str binary
        +tuple build
    }
    class Download {
        +str url
        +str sha256
        +str binary_sha256
    }
    class SignIn {
        +tuple files
        +str json_file
        +str sqlite_file
        +bool needed
    }
    Recipe *-- Source
    Recipe *-- SignIn
    Source *-- Download
```

The `Download` class ensures integrity by pinning the URL and the expected SHA256 hash. For formats like `.deb` or `tar`, the system also tracks a `binary_sha256` to verify the main executable after extraction.
Sources: [romper/catalog.py:34-118](romper/catalog.py#L34-L118), [tests/test_catalog.py:100-115](tests/test_catalog.py#L100-L115)

### Application Formats

The catalog supports five distinct installation formats:

| Format | Description | Source File Reference |
| :--- | :--- | :--- |
| **deb** | Installed via `apt-get` using a downloaded `.deb` package. | [romper/catalog.py:165](romper/catalog.py#L165) |
| **binary** | A single executable file downloaded and placed in `/opt/romper/apps`. | [romper/catalog.py:182](romper/catalog.py#L182) |
| **tar** | An archive where a specific `member` is extracted or the whole `bundle` is kept. | [romper/catalog.py:184](romper/catalog.py#L184) |
| **script** | A vendor install script run as the `romper` user (e.g., Claude Code). | [romper/catalog.py:192](romper/catalog.py#L192) |
| **build** | Compiled on the host from a source app (e.g., Hermes Desktop). | [romper/catalog.py:202](romper/catalog.py#L202) |

Sources: [romper/catalog.py:24](romper/catalog.py#L24), [romper/apps.py:13-20](romper/apps.py#L13-L20)

## App Management Lifecycle

The `Installer` class in `romper/apps.py` manages the installation, update, and removal of applications on the host machine.

### Installation Process

When you install an application, the system follows a strict sequence to ensure the host remains stable. It resolves dependencies first, ensuring required apps are installed in the correct order.

```mermaid
flowchart TD
    Start[Request Install] --> Resolve[Resolve Dependencies]
    Resolve --> Preflight[Preflight Checks]
    Preflight --> Fetch[Fetch & Verify Download]
    Fetch --> Begin[Record Pending Install]
    Begin --> Install[Execute Format-Specific Install]
    Install --> Verify[Verify Binary SHA256]
    Verify --> Wrap[Create Launcher Wrapper]
    Wrap --> State[Write Final State to apps.json]
    State --> End[Success]
```

Preflight checks prevent overwriting files that Romper does not own. The `apps.json` file at `/var/lib/romper/apps.json` tracks exactly what was added, including secondary packages installed by `apt`.
Sources: [romper/apps.py:539-600](romper/apps.py#L539-L600), [romper/apps.py:1125-1140](romper/apps.py#L1125-L1140)

### Security and Sandboxing

Security is a primary choice in Romper's architecture. Most desktop apps require an AppArmor profile or a setuid helper to maintain their internal sandboxes (specifically for Chromium-based apps).

1.  **AppArmor Profiles:** Profiles are stored in `/opt/romper/share/apparmor` and loaded into `/etc/apparmor.d/`.
2.  **Binary Ownership:** Programs are installed under `/opt/romper/apps/ID/VERSION`, where only `root` can modify them.
3.  **User Isolation:** Vendor scripts and builds run as the `romper` user with `no-new-privs` set, preventing them from gaining root access via Romper's `sudo`.

Sources: [romper/apps.py:46-55](romper/apps.py#L46-L55), [romper/apps.py:355-365](romper/apps.py#L355-L365), [ARCHITECTURE.md:10-15](ARCHITECTURE.md#L10-L15)

### Removal and Cleanup

Removing an app stops all running processes associated with that app's root folders first. The system then removes the binaries, wrappers, and `.desktop` files. For `.deb` packages, it performs a `purge` and uses `autoremove` to clean up dependencies that were only added for that specific app.
Sources: [romper/apps.py:892-945](romper/apps.py#L892-L945)

## CLI Usage

Application management is exposed through the `romper apps` command on the host.

| Command | Action |
| :--- | :--- |
| `romper apps list` | Shows version, status, and sandbox state of all catalog apps. |
| `romper apps install ID` | Downloads and installs the specified app ID. |
| `romper apps update --all` | Moves all installed apps to the versions pinned in the catalog. |
| `romper apps launch ID` | Opens the app on the desktop and waits for its window to appear. |
| `romper apps remove ID` | Uninstalls the app and cleans up its host changes. |

Sources: [romper/commands/apps.py:17-68](romper/commands/apps.py#L17-L68)

### Verification Logic

The `apps.check` function validates the integrity of installed applications. If you pass the `--verify` flag, it re-hashes every installed binary. Otherwise, it trusts files that have not changed their size or modification time since installation.
Sources: [romper/apps.py:1022-1065](romper/apps.py#L1022-L1065)

## Summary

Romper's App Catalog & Management system prioritizes **predictability** through pinning and **safety** through ownership ledgers and sandboxing. By centralizing all app definitions in TOML recipes, it allows developers and agents to manage a complex browser-based desktop environment with high confidence that every binary matches its intended version and cryptographic identity.
Sources: [romper/catalog.py:1-5](romper/catalog.py#L1-L5), [romper/apps.py:13-25](romper/apps.py#L13-L25)

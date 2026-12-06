---
title: "Adding New Apps to Catalog"
wiki_page_id: "page-ext-apps"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/catalog.py](romper/catalog.py)
- [romper/apps.py](romper/apps.py)
- [romper/commands/apps.py](romper/commands/apps.py)
- [tests/test_catalog.py](tests/test_catalog.py)
- [remote/install.d/60-apps.sh](remote/install.d/60-apps.sh)
- [ARCHITECTURE.md](ARCHITECTURE.md)
</details>

# Adding New Apps to Catalog

The romper app catalog defines how applications are installed, verified, and launched on the host machine. Each app is represented by a single TOML recipe file located in the `catalog/` directory. These recipes pin specific versions and SHA256 hashes to ensure deterministic environments for both human users and AI agents.

Sources: [romper/catalog.py:1-7](romper/catalog.py#L1-L7), [ARCHITECTURE.md:10-12](ARCHITECTURE.md#L10-L12)

## Recipe Structure and Types

You define an app by creating a TOML file where the filename (excluding `.toml`) becomes the unique `app_id`. The catalog supports two main categories: `gui` (Graphical User Interface) and `cli` (Command Line Interface).

### Core Fields
Every recipe must include fundamental metadata and source information:

| Field | Description | Constraints |
| :--- | :--- | :--- |
| `name` | The display name of the application. | Non-empty string. |
| `kind` | The type of application. | Must be `gui` or `cli`. |
| `version` | The specific version of the app. | Alphanumeric string. |
| `window` | Regex pattern to identify the app window. | Required for GUI apps. |
| `icon` | The icon used in the desktop dock. | Must exist in `share/icons`. |
| `source` | Table defining how to download and verify the app. | Includes format and architecture specifics. |

Sources: [romper/catalog.py:75-100](romper/catalog.py#L75-L100), [romper/catalog.py:305-325](romper/catalog.py#L305-L325), [tests/test_catalog.py:10-25](tests/test_catalog.py#L10-L25)

### Distribution Formats
Romper supports five distinct installation formats defined in `romper/catalog.py`:

1.  **deb**: Installed via `apt-get` from a remote `.deb` file. Requires `binary_sha256` for the installed executable.
2.  **binary**: A single executable file downloaded and placed in `/opt/romper/apps`.
3.  **tar**: A compressed archive where romper extracts a specific `member`.
4.  **script**: A vendor-provided shell script that runs as the `romper` user.
5.  **build**: A custom build process that requires another catalog app as a dependency (`requires`).

Sources: [romper/catalog.py:31-32](romper/catalog.py#L31-L32), [romper/catalog.py:170-200](romper/catalog.py#L170-L200), [romper/apps.py:10-15](romper/apps.py#L10-L15)

## Data Flow: Recipe to Installation

When a developer adds a recipe, the system validates it before installation. The following diagram illustrates the flow from the catalog file to the running application on the host.

```mermaid
graph TD
    A[catalog/*.toml] --> B[catalog.load]
    B --> C{catalog.parse Validation}
    C -- Valid --> D[apps.Installer.install]
    C -- Invalid --> E[CatalogError]
    D --> F[Download & SHA256 Verify]
    F --> G[Placement /opt/romper/apps]
    G --> H[Wrapper Creation /opt/romper/apps/bin]
    H --> I[Desktop Entry /opt/romper/share/applications]
```

The `catalog.parse` function enforces strict validation rules, such as requiring HTTPS URLs and specific SHA256 lengths.

Sources: [romper/catalog.py:277-380](romper/catalog.py#L277-L380), [romper/apps.py:488-518](romper/apps.py#L488-L518), [romper/commands/apps.py:146-160](romper/commands/apps.py#L146-L160)

## Sandboxing and Security

Security is maintained through AppArmor profiles and specific user privileges. Every GUI app must name a mechanism to keep its sandbox active, typically via an AppArmor profile or a setuid helper.

*  **AppArmor**: Profiles are stored in `remote/apparmor/` and loaded during installation. Recipes use the `sandbox.apparmor` field to specify a profile.
*  **Setuid Helpers**: Some apps (like Chromium-based ones) use a `setuid_helper` to manage sandboxing.
*  **Wrappers**: Romper writes shell wrappers in `/opt/romper/apps/bin` that set environment variables and execute the pinned binary. This ensures the `romper` user uses the correct version via their `PATH`.

```mermaid
classDiagram
    class Recipe {
        +String id
        +String kind
        +Source source
        +SignIn signin
        +String apparmor
        +String setuid_helper
    }
    class Source {
        +String format
        +Download download
        +String binary
        +String package
    }
    class Download {
        +String url
        +String sha256
        +String binary_sha256
    }
    Recipe *-- Source
    Source *-- Download
```

Sources: [romper/catalog.py:46-73](romper/catalog.py#L46-L73), [romper/apps.py:157-165](romper/apps.py#L157-L165), [tests/test_catalog.py:55-65](tests/test_catalog.py#L55-L65), [remote/install.d/60-apps.sh:31-36](remote/install.d/60-apps.sh#L31-L36)

## Adding a Sign-In Check

For AI agents to function, romper needs to know if the owner has signed into the app. You define this in the `signin` table of the recipe.

| Sign-in Type | Mechanism | Required Fields |
| :--- | :--- | :--- |
| **files** | Checks for the existence of non-empty files. | `files = ["~/path/to/token"]` |
| **json** | Validates a specific key in a JSON file. | `json = { file = "...", key = "..." }` |
| **sqlite** | Executes a query against a local database. | `sqlite = { file = "...", query = "..." }` |

Sources: [romper/catalog.py:65-73](romper/catalog.py#L65-L73), [romper/catalog.py:255-275](romper/catalog.py#L255-L275), [romper/apps.py:734-760](romper/apps.py#L734-L760)

## Implementation Example: CLI Binary

A typical CLI tool recipe (e.g., `agy.toml`) defines a binary download for the `x86_64` architecture.

```toml
name = "Agy"
kind = "cli"
version = "0.1.5"
command = "agy"
icon = "romper-agy"

[source]
format = "binary"
[source.x86_64]
url = "https://example.com/agy-v0.1.5-linux-x86_64"
sha256 = "..." # hash of download
binary_sha256 = "..." # hash of the binary itself
```

Sources: [catalog/agy.toml](catalog/agy.toml), [romper/catalog.py:348-350](romper/catalog.py#L348-L350)

## Procedural Steps to Add an App

1.  **Create Recipe**: Add `catalog/your-app.toml`.
2.  **Verify Hashes**: Use `sha256sum` to get the hashes for the `url` and the `binary`.
3.  **Add Icons**: If using a custom icon, place the SVG in `remote/desktop/dock/icons/romper-your-app.svg`.
4.  **Define Sandboxing**: Create a profile in `remote/apparmor/romper-your-app` if it is a GUI app or needs specific permissions.
5.  **Test Locally**: Run `romper apps list` on the host to ensure the recipe parses.
6.  **Install**: Run `romper apps install your-app` as root on the host.

Sources: [romper/commands/apps.py:118-140](romper/commands/apps.py#L118-L140), [tests/test_catalog.py:75-80](tests/test_catalog.py#L75-L80), [remote/install.d/60-apps.sh:22-30](remote/install.d/60-apps.sh#L22-L30)

The catalog serves as the single source of truth for the application layer. By strictly validating SHA256 hashes and providing environment-isolated wrappers, romper ensures that applications remain stable and secure across host updates.

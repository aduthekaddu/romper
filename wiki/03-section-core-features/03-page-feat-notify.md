---
title: "Notifications & Phone Pushes"
wiki_page_id: "page-feat-notify"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/notify.py](romper/notify.py)
- [romper/commands/notify.py](romper/commands/notify.py)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [tests/test_notify.py](tests/test_notify.py)
- [config/romper.example.toml](config/romper.example.toml)
- [README.md](README.md)
</details>

# Notifications & Phone Pushes

The notification system converts agent waiting events into phone pushes via a central relay. It specifically targets scenarios where an agent, such as Claude Code or Codex, requires user permission or is idling and waiting for user input on the host machine. By using a relay that alone holds the sensitive `ntfy` topic, the system keeps secrets away from individual agent processes.

Sources: [romper/notify.py:1-3](romper/notify.py#L1-L3), [README.md:12-12](README.md#L12)

## System Architecture

The notification system utilizes a relay-based architecture to handle push messages. The `romper-notify` service runs as root and listens on a local Unix socket at `/run/romper-notify/notify.sock`. This relay accepts connections only from root and the `romper` user.

### Components and Flow

1.  **Agent Hook**: A command-line hook (e.g., `romper notify hook claude`) receives JSON payloads from agent events via stdin.
2.  **Relay Communication**: The hook sends an `Event` object to the Unix socket.
3.  **Rate Limiting**: The relay applies a 30-second interval limit per agent to prevent notification spam.
4.  **Delivery**: The relay converts the `Event` into a `Push` and publishes it to a configured `ntfy` server.

```mermaid
flowchart TD
    Agent[Agent: Claude/Codex] -->|JSON via stdin| Hook[romper notify hook]
    Hook -->|Unix Socket| Relay[romper-notify Relay]
    Relay -->|Rate Limit Check| Limiter{Limiter}
    Limiter -->|Allow| Deliver[Deliverer Thread]
    Deliver -->|POST JSON| Ntfy[ntfy.sh Server]
    Ntfy -->|Push| Phone[User Phone]
```

The diagram shows the path from an agent event on the host to the final push notification on a mobile device.

Sources: [romper/notify.py:270-340](romper/notify.py#L270-L340), [ARCHITECTURE.md:65-68](ARCHITECTURE.md#L65-L68), [romper/commands/notify.py:65-75](romper/commands/notify.py#L65-L75)

## Data Models

The system uses three primary data structures to represent the lifecycle of a notification.

### Event
An `Event` represents the raw signal from an agent. It must match a known entry in the message table.
| Field | Type | Description |
| :--- | :--- | :--- |
| `agent` | `str` | Name of the agent (e.g., "claude", "codex"). |
| `kind` | `str` | Action type (e.g., "permission", "idle"). |
| `tool` | `str \| None` | The specific tool requesting permission. |
| `project` | `str \| None` | Base name of the current working directory. |
| `said` | `str \| None` | Last text or command snippet from the agent. |

Sources: [romper/notify.py:60-95](romper/notify.py#L60-L95)

### Push
A `Push` is the formatted message sent to the `ntfy` server.
| Field | Type | Description |
| :--- | :--- | :--- |
| `title` | `str` | Combined agent name and action description. |
| `message` | `str` | Body text including machine name and context. |
| `click` | `str` | URL to open when the notification is tapped. |

Sources: [romper/notify.py:100-104](romper/notify.py#L100-L104)

## Agent Payload Processing

The system extracts context from unstructured or semi-structured agent outputs to provide meaningful notifications.

### Claude Code Processing
For Claude Code, the system reads the last 256 KB of the transcript file to find the specific tool requesting permission or the last text reply.
*  **Permission Events**: Extracts the specific command or file path being requested.
*  **Idle Events**: Extracts the last text block sent by the assistant.

### Codex Processing
Codex triggers notifications on `agent-turn-complete`. The relay extracts the `thread-id` for session context and the `last-assistant-message` for the notification body.

Sources: [romper/notify.py:140-200](romper/notify.py#L140-L200), [tests/test_notify.py:102-120](tests/test_notify.py#L102-L120)

## Configuration and Secrets

Notification settings are defined in the `[notify]` section of `romper.toml`. Secrets are stored on the host in `/etc/romper/secrets/`.

### Configuration Options
| Option | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `server` | `str` | `https://ntfy.sh` | The ntfy server address. |
| `token` | `bool` | `false` | Whether to use a Bearer token for auth. |
| `details` | `bool` | `false` | If true, includes agent text/tools in the push. |

Sources: [config/romper.example.toml:47-56](config/romper.example.toml#L47-L56), [romper/commands/notify.py:38-45](romper/commands/notify.py#L38-L45)

### Secret Files
*  `ntfy-topic`: A required alphanumeric string (letters, digits, `-`, `_`) that acts as the secret channel ID.
*  `ntfy-token`: An optional access token for private ntfy servers.

Sources: [romper/commands/notify.py:14-15](romper/commands/notify.py#L14-L15), [romper/notify.py:228-232](romper/notify.py#L228-L232)

## Command Line Interface

The `romper notify` command provides tools for management and debugging.

### Commands Table
| Command | Usage | Description |
| :--- | :--- | :--- |
| `configure` | `romper notify configure` | Prompts for the ntfy topic and token. |
| `serve` | `romper notify serve` | Starts the root relay process. |
| `hook` | `romper notify hook <agent>` | Entry point for agents to trigger notifications. |
| `recent` | `romper notify recent [--since 10m]` | Lists pushes recently sent to the topic. |
| `status` | `romper notify status` | Shows relay state and agent hook wiring. |

Sources: [romper/commands/notify.py:19-35](romper/commands/notify.py#L19-L35)

### Hook Wiring
The system can detect if agents are "wired" to the romper notification hook by checking their local configuration files (e.g., `.claude/settings.json`, `.codex/config.toml`).

```python
HOOK_CONFIGS = {
    "claude": Path(".claude/settings.json"),
    "codex": Path(".codex/config.toml"),
    "grok": Path(".grok/config.toml"),
    "cursor-agent": Path(".cursor/hooks.json"),
    "agy": Path(".gemini/config/hooks.json"),
}
```

Sources: [romper/notify.py:53-57](romper/notify.py#L53-L57), [romper/commands/notify.py:103-115](romper/commands/notify.py#L103-L115)

## Security Considerations

The architecture is designed to minimize secret exposure:
*  **Isolation**: Agent processes never see the `ntfy` topic or token. They only have permission to write to a local Unix socket.
*  **Validation**: The relay validates that the `Event` data fits expected patterns (e.g., project names limited to 64 characters, session IDs to 4 hex digits) before processing.
*  **Permissions**: The Unix socket is restricted to mode `0660`, allowing only the `romper` user and root to send signals.

Sources: [romper/notify.py:300-320](romper/notify.py#L300-L320), [ARCHITECTURE.md:65-68](ARCHITECTURE.md#L65-L68)

The notification system provides a secure bridge between autonomous agents running on a remote host and the user's mobile device, ensuring timely intervention for permission prompts and task completion.

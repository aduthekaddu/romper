---
title: "Threat Model & Security"
wiki_page_id: "page-security"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [SECURITY.md](SECURITY.md)
- [AGENTS.md](AGENTS.md)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [README.md](README.md)
- [romper/provision/cloudflare.py](romper/provision/cloudflare.py)
- [config/romper.example.toml](config/romper.example.toml)
</details>

# Threat Model & Security

Romper is a self-hosted tool that provides a remote browser desktop and Model Context Protocol (MCP) access on an Ubuntu machine. The security model relies on multiple layers of authentication including Cloudflare Access, Tailscale, and revocable bearer tokens to protect the host machine from unauthorized access.

The system treats three specific "doors" as equivalent to root access on the host when `agent_root` is enabled: passing Cloudflare Access, holding an MCP token, or controlling the `romper` user account. Security relies on keeping these doors closed to unauthorized parties.

Sources: [SECURITY.md:5-10](SECURITY.md#L5-L10), [ARCHITECTURE.md:12-14](ARCHITECTURE.md#L12-L14), [README.md:82-85](README.md#L82-L85)

## Primary Access Controls

Security for the remote desktop and API relies on external identity providers and internal firewall rules.

### Cloudflare Access & Tunnel
A request for the desktop must pass through Cloudflare Access before it reaches the `cloudflared` tunnel. Cloudflare Access verifies the user's identity via a one-time PIN (OTP) sent to a configured email address. The Python web processes do not perform authentication themselves; they rely on the tunnel to enforce Access policies.

The tunnel ingress rules route traffic based on path:
- `/romper`: Directed to the internal web service.
- All other paths: Directed to the Selkies stream.
- Unauthorized paths: Return an HTTP 404.

Sources: [ARCHITECTURE.md:16-21](ARCHITECTURE.md#L16-L21), [romper/provision/cloudflare.py:101-125](romper/provision/cloudflare.py#L101-L125)

### Network & Firewall Security
The host uses `nftables` to restrict loopback access. The `inet romper` table resets TCP connections to internal ports (like 8780 for streaming or 8782 for MCP) unless the connecting user is `romper` or `romper-tunnel`. This prevents other users on the same machine from interfering with Romper services.

Sources: [ARCHITECTURE.md:24-27](ARCHITECTURE.md#L24-L27), [remote/lib.sh:16-21](remote/lib.sh#L16-L21)

### Data Flow Diagram
This diagram shows how different actors reach the host through various security gates.

```mermaid
flowchart TD
    User[Browser User] -- "OTP Email" --> CF[Cloudflare Access]
    CF -- "Tunnel" --> Host[Ubuntu Host]
    Agent[Mac Agent] -- "Tailnet" --> TS[Tailscale Serve]
    TS -- "Unix Socket" --> MCP[MCP Server]
    
    subgraph Host Security
    Firewall[nftables inet romper]
    MCP
    Web[Romper Web]
    end
    
    Host --> Firewall
    Firewall --> Web
```

Sources: [ARCHITECTURE.md:58-69](ARCHITECTURE.md#L58-L69)

## MCP Token Security

The Model Context Protocol (MCP) server facilitates agent control of the desktop. It does not sit on the Cloudflare tunnel and is instead exposed via Tailscale.

### Token Verification
Requests to the MCP server at `https://TAILNET_HOST:8443` must include an `Authorization: Bearer` header. The server performs the following checks:
- **Scope Verification**: The `/mcp` route requires a token with the `mcp` scope.
- **Strict Rejection**: Missing tokens, unknown tokens, or `usage-sync` tokens result in an HTTP 401 error.
- **Immediate Revocation**: Revoking a token takes effect on the next request.

Sources: [ARCHITECTURE.md:36-43](ARCHITECTURE.md#L36-L43), [tests/usage_smoke.py:270-300](tests/usage_smoke.py#L270-L300)

### Audit and Execution
The MCP server runs as `root` to manage the environment but executes tools (like `click`, `type`, or `launch_app`) as the `romper` user. Crucially, the system writes an audit log *before* performing any desktop action. If the audit write fails, the action is aborted.

Sources: [ARCHITECTURE.md:43-47](ARCHITECTURE.md#L43-L47)

### MCP Request State Machine
This diagram represents the lifecycle of an MCP request and the points of failure/refusal.

```mermaid
stateDiagram-v2
    [*] --> Auth: Request Received
    Auth --> Refused: Missing/Bad Token
    Auth --> Admitted: Valid MCP Token
    Admitted --> Audit: Record Action
    Audit --> Stopped: Audit Write Failed
    Audit --> Execute: Audit Success
    Execute --> Finished: Action Complete
    Execute --> Failed: Action Error
    
    Refused --> [*]
    Stopped --> [*]
    Finished --> [*]
```

Sources: [ARCHITECTURE.md:73-108](ARCHITECTURE.md#L73-L108)

## Secrets Management

Romper minimizes secret exposure by storing sensitive data only on the host machine.

- **Storage Location**: Secrets are stored in `/etc/romper/secrets/`.
- **Permissions**: Secret files are owned by `root` with mode `0600` (read/write for owner only).
- **Types of Secrets**: This includes Cloudflare API tokens, tunnel tokens, Tailscale auth keys, and MCP tokens.
- **NTFY Topics**: The `ntfy` topic is considered a secret. Anyone with the topic can read pushed notifications.

Sources: [AGENTS.md:20-22](AGENTS.md#L20-L22), [SECURITY.md:5-10](SECURITY.md#L5-L10), [README.md:70-75](README.md#L70-L75)

## Privilege Escalation Risk

The `agent_root` configuration significantly impacts the host's security posture.

| Setting | Value | Impact |
| :--- | :--- | :--- |
| `agent_root` | `false` (default) | The `romper` user has standard restricted permissions. |
| `agent_root` | `true` | Setup writes passwordless `sudo` and a `polkit` rule for the `romper` user. |

When `agent_root` is true, the following entities gain effective root access:
1. Anyone who passes Cloudflare Access.
2. Anyone holding a valid MCP token.
3. Anyone who controls the `romper` system account.

Sources: [ARCHITECTURE.md:12-14](ARCHITECTURE.md#L12-L14), [README.md:82-85](README.md#L82-L85), [config/romper.example.toml:14-19](config/romper.example.toml#L14-L19)

## Safety Guidelines for Contributors

To prevent accidental disclosure of private information, the project enforces specific documentation and coding standards:

- **Placeholders**: Use `HOST`, `TAILNET_HOST`, `TOPIC`, `example.com`, and `you@example.com` in all tracked files.
- **Gitignore**: Real hostnames, emails, and tokens must remain in the gitignored `romper.toml`.
- **Public Issues**: Never post tokens, hostnames, email addresses, ntfy topics, or desktop screenshots in public issues.

Sources: [AGENTS.md:14-18](AGENTS.md#L14-L18), [SECURITY.md:7-10](SECURITY.md#L7-L10)

---
title: "Cloudflare Integration"
wiki_page_id: "page-infra-cloudflare"
---

<details>
<summary>Relevant source files</summary>

The following files were used as context for generating this wiki page:

- [romper/provision/cloudflare.py](romper/provision/cloudflare.py)
- [remote/install.d/50-tunnel.sh](remote/install.d/50-tunnel.sh)
- [ARCHITECTURE.md](ARCHITECTURE.md)
- [README.md](README.md)
- [romper/commands/node.py](romper/commands/node.py)
- [config/romper.example.toml](config/romper.example.toml)
</details>

# Cloudflare Integration

The Cloudflare Integration module secures the romper desktop and web services behind Cloudflare Access and a Cloudflare Tunnel. It automates the provisioning of DNS records, Zero Trust applications, authentication policies, and tunnel configurations to ensure the host is only accessible to authorized users via a secure, encrypted connection.

This integration removes the need to open inbound firewall ports on the host. Instead, a local `cloudflared` daemon establishes an outbound connection to Cloudflare, routing traffic based on host-defined ingress rules.

Sources: [romper/provision/cloudflare.py:1-6](romper/provision/cloudflare.py#L1-L6), [ARCHITECTURE.md:14-20](ARCHITECTURE.md#L14-L20)

## Architecture and Data Flow

The integration follows a layered security model. A browser request first hits Cloudflare Access for identity verification. Once authenticated, traffic passes through the Cloudflare Tunnel to the `cloudflared` process on the host.

```mermaid
flowchart TD
    User[Browser User] --> Access[Cloudflare Access]
    Access -- One-Time PIN --> Access
    Access --> Tunnel[Cloudflare Tunnel]
    Tunnel --> Daemon[cloudflared daemon]
    Daemon --> Web[Web Service :8783]
    Daemon --> Stream[Selkies Stream :8780]
```

The `cloudflared` daemon runs as the `romper-tunnel` user. It routes the `/romper` path to the internal web service and all other paths to the Selkies desktop stream. Both routes require a valid Access token.

Sources: [ARCHITECTURE.md:14-23](ARCHITECTURE.md#L14-L23), [romper/provision/cloudflare.py:114-131](romper/provision/cloudflare.py#L114-L131)

## Provisioning Logic

The `Provisioner` class in `romper/provision/cloudflare.py` manages the lifecycle of Cloudflare resources. It performs a sequence of checks and API calls to ensure the environment matches the desired state defined in `romper.toml`.

### Resource Sequence
The system provisions resources in a specific order to satisfy dependencies:
1. **Zone and Account**: Validates that the provided API token can read the target DNS zone.
2. **Organization**: Ensures a Zero Trust team domain exists (e.g., `label.cloudflareaccess.com`).
3. **Identity Provider (IdP)**: Configures a One-time PIN (OTP) login method if not already present.
4. **Access Application**: Creates a self-hosted application covering the target hostname.
5. **Tunnel**: Configures a Cloudflare-managed tunnel with specific ingress rules.
6. **DNS Record**: Creates a CNAME record pointing the hostname to the tunnel endpoint.

Sources: [romper/provision/cloudflare.py:321-329](romper/provision/cloudflare.py#L321-L329), [romper/provision/cloudflare.py:168-230](romper/provision/cloudflare.py#L168-L230)

### Ingress Rules
The tunnel is configured with strict ingress rules. The system serves the web service and the desktop stream on separate loopback ports but protects both with the same Access AUD (Audience) tag.

| Path | Internal Service | Logic |
| :--- | :--- | :--- |
| `^/romper(?:/.*)?$` | `http://127.0.0.1:{web_port}` | Requires Access Token |
| `(Any other)` | `http://127.0.0.1:{stream_port}` | Requires Access Token |
| `(Fallback)` | `http_status:404` | Deny all other traffic |

Sources: [romper/provision/cloudflare.py:114-131](romper/provision/cloudflare.py#L114-L131)

## Configuration and Secrets

The integration requires a Cloudflare API token with specific permissions. This token is stored only on the host in `/etc/romper/secrets/cloudflare-api-token` with `0600` permissions (root-only).

### Required API Permissions
The API token must have the following capabilities:
* **Account**: Access (Apps, Policies, Organizations, Groups) - Edit
* **Account**: Cloudflare Tunnel - Edit
* **Zone**: Zone - Read
* **Zone**: DNS - Edit

Sources: [README.md:32-38](README.md#L32-L38), [romper/provision/cloudflare.py:23-27](romper/provision/cloudflare.py#L23-L27)

### State Management
Romper tracks the resources it creates in `/etc/romper/cloudflare.json`. This prevents the `romper uninstall --cloudflare` command from deleting resources that were reused rather than created by the tool.

```python
# Example of state tracking for deletion safety
DELETABLE = ("dns_record", "tunnel", "access_app")

def mark(self, kind: str, resource_id: str, created: bool) -> None:
    if self.state.get(f"{kind}_id") != resource_id:
        self.state["created"][kind] = created
    elif created:
        self.state["created"][kind] = True
    self.save(**{f"{kind}_id": resource_id})
```

Sources: [romper/provision/cloudflare.py:29](romper/provision/cloudflare.py#L29), [romper/provision/cloudflare.py:157-162](romper/provision/cloudflare.py#L157-L162)

## Installation and Deployment

Cloudflare integration is deployed via the `romper node cloudflare` command, which is typically called by the `./setup` script.

### Deployment Process
1. **Binary Installation**: The `remote/install.d/50-tunnel.sh` script downloads the `cloudflared` binary, verifying it against a pinned SHA256 hash.
2. **Provisioning**: It runs `romper node cloudflare` to configure the Cloudflare side.
3. **Service Management**: It installs and starts the `romper-tunnel.service` systemd unit.

Sources: [remote/install.d/50-tunnel.sh:10-25](remote/install.d/50-tunnel.sh#L10-L25), [romper/commands/node.py:101-114](romper/commands/node.py#L101-L114)

### Systemd Integration
The `cloudflared` daemon is managed by systemd. If the tunnel token (retrieved during provisioning) changes, the service is automatically restarted to apply the new credentials.

Sources: [remote/install.d/50-tunnel.sh:27-30](remote/install.d/50-tunnel.sh#L27-L30)

## Security Considerations

The Cloudflare integration is a critical security boundary for the host. 

* **Access Control**: The Access policy is hardcoded to allow only the email address specified in `romper.toml` using the One-time PIN method.
* **AUD Verification**: The system verifies that the tunnel ingress rules correctly require the specific AUD tag associated with the Access Application.
* **Firewall Interaction**: The host uses `nftables` to reset TCP connections to loopback ports unless the connecting user is `romper` or `romper-tunnel`.

Sources: [romper/provision/cloudflare.py:270-285](romper/provision/cloudflare.py#L270-L285), [ARCHITECTURE.md:20-23](ARCHITECTURE.md#L20-L23), [SECURITY.md:7-12](SECURITY.md#L7-L12)

## Summary

Cloudflare Integration provides a zero-trust entry point to the romper host. By combining Cloudflare Access for identity and Cloudflare Tunnels for connectivity, the system ensures that the browser-based Xfce desktop remains private and encrypted. The automated provisioning logic ensures that DNS, Tunnels, and Access policies are correctly configured and verified without manual intervention in the Cloudflare dashboard.

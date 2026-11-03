# romper

romper turns one Ubuntu machine into a browser desktop for its owner and their agents.

## Read before you edit

- Current behavior and boundaries. [ARCHITECTURE.md](ARCHITECTURE.md)
- Why a choice was made. [docs/decisions.md](docs/decisions.md)
- What is implemented, and the only unbuilt slice. [docs/plan.md](docs/plan.md)
- How to change the repository. [CONTRIBUTING.md](CONTRIBUTING.md)
- How to prove the change. [verify-romper](.agents/skills/verify-romper/SKILL.md)

## Every change

- `make check` passes before a push.
- Tracked files use the placeholders `HOST`, `HOSTNAME`, `TAILNET_HOST`, `TOPIC`, `example.com`, and `you@example.com`. Real hostnames, emails, and zones stay in the gitignored `romper.toml`. The ntfy topic is a secret on the host. In docs, call it `TOPIC`.
- In user docs and help text, mark a command that operates romper with `[mac]` or `[host]`.
- With `agent_root = true`, passing Cloudflare Access, holding an MCP token, or controlling the `romper` account each means root on the host. Keep those three doors closed to everyone else. See [docs/threat-model.md](docs/threat-model.md).
- A secret is typed at a prompt and stored only on the host, in `/etc/romper/secrets/`, owned by root with mode 0600.
- On the host, change only the packages, units, ports, firewall rules, and Tailscale settings that romper created.

<!-- agent-workflow:begin -->
## Agent workflow

- proof-home: pr-comment
<!-- agent-workflow:end -->

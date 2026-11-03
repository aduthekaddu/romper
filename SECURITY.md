# Security

romper is a tool you install on a machine you control. It is not a hosted service. This repository does not publish a security contact. Do not open a public issue that contains a token, a hostname, an email address, an ntfy topic, or a desktop screenshot. The topic is a secret. Anyone who knows it can read the pushes.

What an MCP token can do, and what it cannot do, is in [the threat model](docs/threat-model.md). With `agent_root = true`, passing Cloudflare Access, holding an MCP token, or controlling the `romper` account each means root on the host.

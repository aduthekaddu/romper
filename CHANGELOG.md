# Changelog

The package version in `pyproject.toml` is `0.1.0.dev0`. There is no release tag. This file records behavior in the tree. It does not copy pull request subjects, and a design-only pull request is not a feature.

## Unreleased

### Added

- `./setup HOST` installs an Xfce desktop on Ubuntu 24.04 and streams it to a browser behind Cloudflare Access.
- A pinned catalog installs the agent apps and CLIs, checks each download, and leaves vendor updaters off.
- restic backups, when `[backup]` is configured, with a separate restore directory and a monthly sample check.
- A computer-use MCP server on Tailscale, with one revocable token per client and an audit log.
- A usage ledger with manual sync from the Mac, and pages under `https://HOSTNAME/romper/`.
- A machine wall and a root relay that can push to ntfy when Claude Code or Codex on the host is waiting.
- An optional WebRTC fast lane over Tailscale.
- Extra desktops for agents, and a screen recorder.
- Coding runs: a root service gives a coding agent a copy of an approved repository in a sandbox, and `[host] sudo romper run`, REST, MCP and signed webhooks start, follow, steer and stop it. Claude, Codex, Grok, Hermes, OpenCode, and any ACP or command-line program can be the worker.

### Not in this tree

- A publisher that opens a draft pull request from a run.
- Pushes for a failed backup and a low plan quota.

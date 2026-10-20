# romper

A remote desktop where you and your agents work on a whole Linux machine from a browser.

romper sets up an Ubuntu machine with a full desktop, streams it to your browser behind Cloudflare Access, and installs agent apps such as Claude Desktop, ChatGPT/Codex, Cursor and Hermes, along with their CLIs. Agents on other machines can drive the desktop through a computer-use MCP server over Tailscale. romper also keeps encrypted backups and tracks usage and cost across your agents and machines.

Status: early development. Nothing is installable yet. See [docs/plan.md](docs/plan.md) for the slices and [docs/decisions.md](docs/decisions.md) for the reasons behind them.

## Develop

You need [uv](https://docs.astral.sh/uv/) 0.12 or later, [ShellCheck](https://www.shellcheck.net/) 0.11, and [gitleaks](https://github.com/gitleaks/gitleaks) 8.19 or later, the first release with `gitleaks git`. CI uses uv 0.12.10, ShellCheck 0.11.0 and gitleaks 8.30.1. Then run:

```sh
make check
```

It runs ShellCheck, Ruff, pytest, and gitleaks over the full git history. CI runs the same target on every pull request.

## License

MIT. See [LICENSE](LICENSE).

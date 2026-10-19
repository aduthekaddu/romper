# romper

A remote desktop where you and your agents work on a whole Linux machine from a browser.

romper sets up an Ubuntu machine with a full desktop, streams it to your browser behind Cloudflare Access, and installs agent apps such as Claude Desktop, ChatGPT/Codex, Cursor and Hermes, along with their CLIs. Agents on other machines can drive the desktop through a computer-use MCP server over Tailscale. romper also keeps encrypted backups and tracks usage and cost across your agents and machines.

Status: planning. Nothing is installable yet. See [docs/plan.md](docs/plan.md) for the slices and [docs/decisions.md](docs/decisions.md) for the reasons behind them.

## License

MIT. See [LICENSE](LICENSE).

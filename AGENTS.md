# Working on romper

romper turns one Ubuntu machine into a browser desktop for its owner and their agents. [docs/plan.md](docs/plan.md) is the build order, one slice per pull request, and [docs/decisions.md](docs/decisions.md) records the agreed choices. Read the slice you are building before you change anything.

## Check

`make check` passes before every push. CI runs the same target on every pull request. `make fmt` fixes lint and formatting.

For every change, follow [verify-romper](.agents/skills/verify-romper/SKILL.md) to choose the proof level, run the affected feature recipes, and prepare sanitized evidence for the PR comment.

`make public-check` must pass before the repository is made public. On top of `make check`, it fails on any commit, local or recorded by GitHub as a pull request's merge commit, whose author or committer email is not a GitHub noreply address, and on any public IP address or personal email anywhere in the history. A merge commit it cannot read from GitHub also fails it, unless its full SHA is listed in `scripts/purged-commits.txt` after GitHub Support purged it. It needs `gh` signed in.

## Branches and pull requests

- Work on a `type/slug` branch: `feat/`, `fix/`, `chore/`, `docs/`, `refactor/`, `perf/` or `test/`. `main` changes only through pull requests, and the owner merges them.
- Each pull request runs its slice's proof recipe at its head and posts the result as a PR comment.

## Conventions

- Tracked files use placeholders: `HOST`, `HOSTNAME`, `TAILNET_HOST`, `example.com` and `you@example.com`. Real values live only in the gitignored `romper.toml`. The hygiene test fails on any public IPv4 or IPv6 address, or any non-placeholder email, in the repository's files.
- Commits use a GitHub noreply address.
- In user docs and help text, say where each command that operates romper runs: `[mac]` (the owner's Mac) or `[host]` (the Ubuntu machine). Development commands such as `make check` need no mark.
- Threat model: when `agent_root = true`, passing Cloudflare Access, holding an MCP token, or controlling the `romper` account each means root on the host. Every slice keeps those three doors closed to everyone else.
- Secrets are typed at a prompt and stored on the host in `/etc/romper/secrets/`, owned by root with mode 0600. They stay out of the Mac, logs, URLs and commits.
- On the host, change only packages, units, ports, firewall rules and Tailscale settings that romper created, and prove it with a before-and-after diff of the host.
- The Mac runs nothing on a schedule. Mac-side work runs only when the owner types a command.
- A new subcommand is a new module in `romper/commands/` that defines `register(subparsers)`. `romper/cli.py` finds it without edits.
- Shell scripts start with `#!/usr/bin/env bash` and `set -euo pipefail`. `make check` finds every file that ends in `.sh` or starts with a shell shebang, rejects any other shebang, and runs ShellCheck on them.

<!-- agent-workflow:begin -->
## Agent workflow

- proof-home: pr-comment
<!-- agent-workflow:end -->

# Contributing

Work on a `type/slug` branch. The type is `feat`, `fix`, `chore`, `docs`, `refactor`, `perf`, or `test`. `main` changes only through pull requests.

## Set up

You need uv 0.12 or later, ShellCheck 0.11, and gitleaks 8.19 or later, the first release with `gitleaks git`. Backup integration tests also need restic on `PATH`. CI uses uv 0.12.10, ShellCheck 0.11.0, gitleaks 8.30.1, and restic 0.19.1.

```sh
make check
```

`make check` runs ShellCheck, Ruff, pytest, and `gitleaks git` over the full history. CI runs the same target on every pull request. The repository variable `CI_RUNNER` sends the job to the owner's self-hosted runner pool, described in orbit's `docs/ci-runners.md`. With the variable unset, the job runs on GitHub's `ubuntu-24.04` runner. `make fmt` fixes the Ruff findings.

`make public-check` is the extra gate before this repository is made public. It runs `make check`, then fails on a commit whose author or committer email is not a GitHub noreply address, and on a public IP address or personal email anywhere in the history. A merge commit it cannot read from GitHub also fails it, unless its full SHA is listed in `scripts/purged-commits.txt` after GitHub Support purged it. It needs `gh` signed in.

## While you change the tree

- Commits use a GitHub noreply address.
- The Mac runs nothing on a schedule. Mac-side work runs only when you type a command.
- A new subcommand is a new module in `romper/commands/` that defines `register(subparsers)`. `romper/cli.py` loads each module. Do not edit `cli.py` to register one command.
- Shell scripts start with `#!/usr/bin/env bash` and `set -euo pipefail`. `scripts/check-shell.sh` finds every file that ends in `.sh` or starts with a shell shebang, rejects any other shebang, and runs ShellCheck.
- On the host, prove a setup change with a before-and-after diff. The commands are in [What setup changes on the host](docs/host.md).

## Prove the change

Follow [verify-romper](.agents/skills/verify-romper/SKILL.md). Pick the proof level, run the affected feature recipes, and post sanitized evidence as a pull request comment. Do not commit proof, and do not put a secret, a public address, or a personal email in the comment.

Each pull request runs its slice's proof recipe at its head.

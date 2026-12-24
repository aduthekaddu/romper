# Contributing

Work on a `type/slug` branch. The type is `feat`, `fix`, `chore`, `docs`, `refactor`, `perf`, or `test`. `main` changes only through pull requests.

## Set up

You need uv 0.12 or later, ShellCheck 0.11, and gitleaks 8.19 or later, the first release with `gitleaks git`. Backup integration tests also need restic on `PATH`. CI uses uv 0.12.10, ShellCheck 0.11.0, gitleaks 8.30.1, and restic 0.19.1.

```sh
make check
```

`make check` runs ShellCheck, Ruff, pytest, and `gitleaks git` over the full history. GitHub Actions runs the same target on every pull request and each push to `main` using the GitHub-hosted `ubuntu-24.04` runner. `make fmt` fixes the Ruff findings.

The run sandbox tests in `tests/test_runs_sandbox_e2e.py` and `tests/test_runs_private_home_e2e.py` need Linux and a configured bubblewrap that can create a user namespace. They skip when that check fails, unless `ROMPER_REQUIRE_BWRAP=1`. The launcher rejects a configured binary whose `--help` omits `--bind-fd`, `--disable-userns`, `--unshare-net`, `--file`, `--perms`, `--symlink`, or `--ro-bind-data`. CI installs `bubblewrap`, copies it to `/opt/romper/libexec/romper-run-bwrap`, loads `remote/apparmor/romper-run-bwrap` so that copy alone may create a user namespace, and sets `ROMPER_TEST_BWRAP` to the copy and `ROMPER_REQUIRE_BWRAP=1`, which makes those tests fail instead of skip. To run them where unprivileged user namespaces are allowed, set `ROMPER_TEST_BWRAP=/usr/bin/bwrap`. Where they are restricted, such as on Ubuntu with `kernel.apparmor_restrict_unprivileged_userns=1`, do what CI does: copy the binary and load the profile on the copy.

The run egress tests in `tests/test_runs_egress_e2e.py` need that bubblewrap and, beside it, the egress helper `slirp4netns`: a sandboxed worker has its own network namespace, so a helper in the host namespace is its only way out. Without the helper they skip by name. CI installs the package and sets `ROMPER_REQUIRE_EGRESS=1`, which makes them fail instead of skip. To run them yourself, install `slirp4netns`; they use it at `/usr/bin/slirp4netns`, the path a romper host installs it at and the one path Ubuntu's own AppArmor profile grants the user namespaces it needs. A machine that keeps it elsewhere names that path in `ROMPER_TEST_EGRESS`. A local root asks for the same way out in its own config: `[runs.sandbox] egress` names the helper, and `resolver` the one address each worker's `/etc/resolv.conf` is rendered from. A host takes both from its egress plan instead.

The screen and recorder tests in `tests/test_runs_gui_e2e.py` and `tests/test_runs_artifacts_e2e.py` use `Xvfb`, `xauth`, `xdpyinfo`, `ffmpeg` and `ffprobe`. On Ubuntu, install `xvfb`, `xauth`, `x11-utils` and `ffmpeg`. CI installs these packages and stops if a tool is missing. On your own machine, a test whose tool is missing skips by name.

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

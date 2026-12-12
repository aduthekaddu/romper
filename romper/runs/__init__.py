"""Local-root run configuration and boundary checks."""

import os
import re
import stat
import tempfile
import tomllib
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from romper.runs import webhooks
    from romper.runs.layout import RunsLayout
    from romper.runs.tokens import Grant

MAX_CONFIG_BYTES = 64 * 1024
MAX_IDEMPOTENCY_KEY_LENGTH = 128
# The longest prompt any transport accepts, as UTF-8 bytes. The
# operations layer holds the bound, so the CLI, REST and MCP take the
# same prompts.
MAX_PROMPT_BYTES = 64 * 1024
# `[runs] turn_timeout`, in whole minutes.
DEFAULT_TURN_TIMEOUT_MINUTES = 120
MIN_TURN_TIMEOUT_MINUTES = 1
MAX_TURN_TIMEOUT_MINUTES = 1440
DEFAULT_MAX_CONCURRENT = 2
DEFAULT_AGENT_MAX_CONCURRENT = 1
MAX_CONCURRENCY_LIMIT = 16
# `[runs.gui] size`: the screen a run's display starts at. Xvfb cannot grow
# past the size it starts with, and a fixed size is what keeps a run display
# from needing anything of the desktop account to measure.
DEFAULT_GUI_SIZE = "1280x800"
GUI_SIZE_RE = re.compile(r"[1-9][0-9]{2,3}x[1-9][0-9]{2,3}")
# `[runs.gui] max_recording_seconds`: how long one turn's recording may run.
# One file per turn is bounded by this and by the recorder's own byte cap
# (O6), and there is no retention budget past the run's own directory (O7).
DEFAULT_RECORDING_SECONDS = 3600
MAX_RECORDING_SECONDS = 86400
# Why a run that asked for a screen is refused: this root gives none.
GUI_UNAVAILABLE = "gui_unavailable"
# Why a run that may have a screen gets none: the display did not come up as
# romper's own, or it is no longer the one the run was given.
DISPLAY_UNAVAILABLE = "display_unavailable"
# Why a run whose scope would not drain is failed closed: a process of it may
# still be writing and spending.
SCOPE_UNDRAINED = "scope_undrained"
# Why a recovery fails a run closed: its worker lock was still held when the
# bounded wait for it ran out.
WORKER_HELD_REASON = "worker_unavailable"
# The reasons a run settles closed with a process of it possibly still alive.
# Either settle keeps the run's agent slot until something proves the worker
# gone, and they are also the two reasons a store written before that column
# existed recorded for exactly that state, which is what the upgrade to it
# reads. The three readers are the driver, the daemon's recovery and that
# upgrade, so the codes live here rather than in one of them.
UNPROVED_WORKER_REASONS = (SCOPE_UNDRAINED, WORKER_HELD_REASON)
REPO_SLUG = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RUN_ID_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}")
# A cursor or a limit as a caller wrote it: ASCII digits, no sign, no spaces.
COUNT_RE = re.compile(r"[0-9]{1,19}")
# A worker's own thread id, as the pinned protocol shapes it.
THREAD_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
# Why a launch failed when the thread it was to resume has no rollout.
THREAD_MISSING = "thread_missing"
SHA40_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
BASE_REF_PREFIXES = ("refs/heads/", "refs/tags/")
# The coding agents a run can name, and the workers one of them can run on:
# romper's own bundled fixture, or the agent's real CLI.
FIXTURE_WORKER = "fixture"
CODEX_WORKER = "codex"
CLI_WORKER = "cli"
ACP_WORKER = "acp"
COMMAND_WORKERS = (CLI_WORKER, ACP_WORKER)
WORKERS = (FIXTURE_WORKER, CODEX_WORKER, *COMMAND_WORKERS)


class RunError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        run_id: str | None = None,
        state: str | None = None,
        run: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.run_id = run_id
        self.state = state
        # The whole run, for a refusal that has one to report (Q12).
        self.run = run


class Transport(StrEnum):
    """The door a mutation came through. Every mutation's audit record names
    one, so the log says which surface asked for a change."""

    CLI = "cli"
    REST = "rest"
    MCP = "mcp"


@dataclass(frozen=True)
class Caller:
    """Who asked for a mutation, and through which door. The actor scopes a
    replay key and names the audit record: `local-cli` for the command line
    (3A's value, unchanged) and `token:<name>` for a run token."""

    actor: str
    transport: Transport
    # What this caller's bearer may do, for a caller that holds one. A local
    # command holds none: it is root, or it owns the local root it names, so
    # the scope matrix has nothing to judge it by (`romper/runs/authz.py`).
    grant: "Grant | None" = None


# The command line's own caller. There is one, because a local command has no
# other principal to be.
LOCAL_CLI = Caller(actor="local-cli", transport=Transport.CLI)


@dataclass(frozen=True)
class RepoConfig:
    """One [runs.repos.<slug>] table: the repository and the ref runs start from."""

    slug: str
    path: Path
    base_ref: str


@dataclass(frozen=True)
class SandboxEgress:
    """The way out a local root gives its sandboxed workers: the helper that
    carries their traffic, and the one resolver their `/etc/resolv.conf` names.
    One value, because a worker with a way out and no resolver could reach only
    numeric addresses. A host reads both from its own egress plan."""

    helper: Path
    resolver: str


@dataclass(frozen=True)
class SandboxConfig:
    """The [runs.sandbox] table: the bubblewrap copy every worker of this local
    root runs inside, and the way out those workers are given. A host run uses
    the installed copy and the host's own egress plan instead."""

    bwrap: Path
    egress: SandboxEgress | None = None


@dataclass(frozen=True)
class AgentConfig:
    """One `[runs.agents.<agent>]` table: which worker that agent's runs use,
    and the binary this root pins for it.

    With no table an agent runs on the bundled fixture, as every root did
    before this version. `binary` and `binary_sha256` name a build of the
    agent's own CLI to run instead of the one the app catalog pins, and a root
    that names one names its digest too: romper runs a pinned binary only when
    it checked the digest first.
    """

    agent: str
    worker: str = FIXTURE_WORKER
    binary: Path | None = None
    binary_sha256: str | None = None
    max_concurrent: int = DEFAULT_AGENT_MAX_CONCURRENT
    arguments: tuple[str, ...] = ()
    credential_path: Path | None = None


@dataclass(frozen=True)
class GuiConfig:
    """The `[runs.gui]` table: whether this root gives a run a screen at all,
    and the size the screen starts at.

    Off by default. A display and the data it leaves are a second kind of
    resource on a host, so a run that asks for one needs both the request and
    an operator who configured one; without the table every GUI request is
    refused with `gui_unavailable` and nothing is stored.
    """

    enabled: bool = False
    size: str = DEFAULT_GUI_SIZE
    # The bound on one turn's recording. The recording itself is E11's.
    max_recording_seconds: int = DEFAULT_RECORDING_SECONDS


@dataclass(frozen=True)
class RunsConfig:
    """One local runs config: the approved repositories, and the sandbox when
    the config asks for one."""

    repos: dict[str, RepoConfig]
    sandbox: SandboxConfig | None
    # How long one turn may run, in minutes, before the driver interrupts it.
    turn_timeout: int = DEFAULT_TURN_TIMEOUT_MINUTES
    agents: dict[str, AgentConfig] = field(default_factory=dict)
    # The one destination signed event deliveries go to, when the config
    # names one. Nothing a client sends can reach this field.
    webhooks: "webhooks.WebhookConfig | None" = None
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    # What this root gives a run that asks for a screen.
    gui: GuiConfig = field(default_factory=GuiConfig)

    def agent(self, name: str) -> AgentConfig:
        """What this config says about one agent, named or not."""
        configured = self.agents.get(name)
        return AgentConfig(agent=name) if configured is None else configured


def valid_repo_slug(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(REPO_SLUG.fullmatch(value))
        and ".." not in value
    )


def valid_run_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(RUN_ID_RE.fullmatch(value))
        and ".." not in value
    )


def parse_count(text: str) -> int | None:
    """A whole number a caller sent as text, in ASCII digits only, or None for
    anything else.

    Every surface that takes a cursor or a limit as text parses it here, so a
    command-line argument and a query parameter are read by one rule.
    `RunStore` holds the range each field allows; 19 digits reach past every
    bound it has, so a longer value is refused rather than clamped.
    """
    if not isinstance(text, str) or COUNT_RE.fullmatch(text) is None:
        return None
    return int(text)


def valid_thread_id(value: object) -> bool:
    return isinstance(value, str) and bool(THREAD_ID_RE.fullmatch(value))


def valid_sha40(value: object) -> bool:
    return isinstance(value, str) and bool(SHA40_RE.fullmatch(value))


def valid_idempotency_key(value: object) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_IDEMPOTENCY_KEY_LENGTH
        and all(33 <= ord(char) <= 126 for char in value)
    )


def check_idempotency_key(value: object) -> None:
    """Refuse a replay key no caller may use. Every command that takes one
    refuses it in the same words, so a caller learns the rule once."""
    if not valid_idempotency_key(value):
        raise RunError(
            "invalid_idempotency_key",
            f"idempotency key must be 1 to {MAX_IDEMPOTENCY_KEY_LENGTH} "
            "printable non-whitespace ASCII characters",
        )


def valid_git_ref_name(ref: str) -> bool:
    if (
        not ref.startswith("refs/")
        or ref == "refs/replace"
        or ref.startswith("refs/replace/")
        or ref.endswith(("/", ".", ".lock"))
        or "//" in ref
        or ".." in ref
        or "@{" in ref
        or "\\" in ref
    ):
        return False
    for char in ref:
        code = ord(char)
        if code <= 32 or code == 127 or char in "~^:?*[":
            return False
    parts = ref.split("/")
    if len(parts) < 2:
        return False
    return all(
        part and not part.startswith(".") and not part.endswith(".lock")
        for part in parts
    )


def valid_base_ref(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith(BASE_REF_PREFIXES)
        and valid_git_ref_name(value)
    )


def _valid_absolute_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("/")
        and not value.startswith("//")
        and value == value.strip()
        and ".." not in Path(value).parts
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _parse_sandbox_table(sandbox: object) -> SandboxConfig:
    """Check the shape of a [runs.sandbox] table. Only a local root may set
    one, so this is not part of the shared [runs] check.

    `egress` and `resolver` stand in for a host's egress plan: a local root has
    no firewall rules of its own, so it names the helper and the one resolver
    its workers get instead of reading them off this machine.
    """
    from romper.runs.egress import plain_address

    if not isinstance(sandbox, dict) or not {"bwrap"} <= set(sandbox) <= {
        "bwrap",
        "egress",
        "resolver",
    }:
        raise RunError(
            "invalid_config",
            "[runs.sandbox] must set bwrap and may set only egress and "
            "resolver beside it",
        )
    bwrap = sandbox["bwrap"]
    if not _valid_absolute_path(bwrap):
        raise RunError(
            "invalid_config", "[runs.sandbox].bwrap must be an absolute binary path"
        )
    egress = sandbox.get("egress")
    resolver = sandbox.get("resolver")
    if (egress is None) != (resolver is None):
        raise RunError(
            "invalid_config",
            "[runs.sandbox] egress and resolver go together: a worker with a "
            "helper and no resolver resolves no name, and a resolver with no "
            "helper is out of its reach (runs.sandbox.egress)",
        )
    if egress is None:
        return SandboxConfig(bwrap=Path(str(bwrap)))
    if not _valid_absolute_path(egress):
        raise RunError(
            "invalid_config",
            "[runs.sandbox] egress must be an absolute binary path "
            "(runs.sandbox.egress)",
        )
    return SandboxConfig(
        bwrap=Path(str(bwrap)),
        egress=SandboxEgress(
            helper=Path(str(egress)),
            resolver=plain_address(resolver, "runs.sandbox.resolver"),
        ),
    )


PROMPT_FILE_ARG = "{prompt_file}"
SESSION_ARG = "{session}"
COMMAND_FIELD_RE = re.compile(r"\{prompt_file\}|\{session\}")


def _parse_command(
    command: object, key: str, worker: str
) -> tuple[str, tuple[str, ...]]:
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(arg, str) or "\0" in arg for arg in command)
    ):
        raise RunError("invalid_config", f"{key}.command must be an argv array")
    binary, *arguments = command
    if "{" in binary or "}" in binary:
        raise RunError(
            "invalid_config",
            f"{key}.command cannot use a placeholder as its executable",
        )
    fields = [field for arg in arguments for field in COMMAND_FIELD_RE.findall(arg)]
    if worker == ACP_WORKER:
        if any("{" in arg or "}" in arg for arg in arguments):
            raise RunError("invalid_config", f"{key}.command uses no ACP placeholders")
        return binary, tuple(arguments)
    if (
        fields.count(PROMPT_FILE_ARG) != 1
        or fields.count(SESSION_ARG) > 1
        or any(re.search(r"[{}]", COMMAND_FIELD_RE.sub("", arg)) for arg in arguments)
    ):
        raise RunError(
            "invalid_config",
            f"{key}.command needs one {{prompt_file}} and may use {{session}} once",
        )
    return binary, tuple(arguments)


def parse_agents_table(runs: object) -> dict[str, AgentConfig]:
    """Check the shape of the `[runs.agents]` tables, and return them.

    Reads no path from disk, so a host path passes on any machine, and the
    owner's Mac refuses a bad table before it reaches a host.
    """
    if not isinstance(runs, dict) or "agents" not in runs:
        return {}
    global_limit = _parse_max_concurrent(runs)
    agents = runs["agents"]
    if not isinstance(agents, dict) or not agents:
        raise RunError(
            "invalid_config", "[runs.agents] must declare at least one agent"
        )
    from romper.runs.adapters import ADAPTERS, AGENT_KEYS
    from romper.runs.layout import HOME_MOUNT

    catalog_workers = {spec.key for spec in ADAPTERS.values() if spec.catalog_id}
    workers = (*WORKERS, *sorted(catalog_workers.difference(WORKERS)))
    parsed: dict[str, AgentConfig] = {}
    for name, section in agents.items():
        key = f"runs.agents.{name}"
        if not isinstance(section, dict) or not set(section) <= {
            "worker",
            "binary",
            "binary_sha256",
            "command",
            "credential_path",
            "max_concurrent",
        }:
            raise RunError("invalid_config", f"[{key}] has unknown fields")
        limit_key = f"{key}.max_concurrent"
        max_concurrent = _concurrency_limit(
            section.get("max_concurrent", DEFAULT_AGENT_MAX_CONCURRENT), limit_key
        )
        if max_concurrent > global_limit:
            raise RunError(
                "invalid_config", f"{limit_key} must not exceed runs.max_concurrent"
            )
        default_worker = CLI_WORKER if "command" in section else FIXTURE_WORKER
        worker = section.get("worker", default_worker)
        if name not in AGENT_KEYS and (
            worker not in COMMAND_WORKERS or not valid_repo_slug(name)
        ):
            raise RunError("invalid_config", f"[runs.agents] names no agent {name!r}")
        if worker not in workers:
            raise RunError(
                "invalid_config",
                f"{key}.worker must be one of {', '.join(workers)}",
            )
        if worker in catalog_workers and worker != name:
            raise RunError("invalid_config", f"{key}.worker belongs to another agent")
        path = section.get("credential_path")
        if path is not None and (
            worker not in COMMAND_WORKERS
            or not _valid_absolute_path(path)
            or Path(path) == Path(HOME_MOUNT)
            or not Path(path).is_relative_to(HOME_MOUNT)
        ):
            raise RunError(
                "invalid_config",
                f"{key}.credential_path must name a file below {HOME_MOUNT} for a cli or acp worker",
            )
        binary = section.get("binary")
        arguments: tuple[str, ...] = ()
        if worker in COMMAND_WORKERS:
            if binary is not None:
                raise RunError(
                    "invalid_config", f"[{key}] use command with the {worker} worker"
                )
            binary, arguments = _parse_command(section.get("command"), key, worker)
        elif "command" in section:
            raise RunError(
                "invalid_config", f"{key}.command requires the cli or acp worker"
            )
        digest = section.get("binary_sha256")
        if (binary is None) != (digest is None):
            raise RunError(
                "invalid_config",
                f"[{key}] binary and binary_sha256 go together: romper runs a "
                f"pinned binary only when it checked its digest first "
                f"({key}.binary_sha256)",
            )
        if binary is not None:
            if not _valid_absolute_path(binary):
                raise RunError(
                    "invalid_config", f"{key}.binary must be an absolute binary path"
                )
            if not isinstance(digest, str) or not SHA256_RE.fullmatch(digest):
                raise RunError(
                    "invalid_config",
                    f"{key}.binary_sha256 must be 64 lowercase hex characters",
                )
        parsed[name] = AgentConfig(
            agent=name,
            worker=str(worker),
            binary=None if binary is None else Path(str(binary)),
            binary_sha256=None if digest is None else str(digest),
            max_concurrent=max_concurrent,
            arguments=arguments,
            credential_path=None if path is None else Path(path),
        )
    return parsed


def parse_gui_table(runs: object) -> GuiConfig:
    """Check the shape of the `[runs.gui]` table, and return it. With no table
    a root gives no run a screen."""
    if not isinstance(runs, dict) or "gui" not in runs:
        return GuiConfig()
    gui = runs["gui"]
    if not isinstance(gui, dict) or not set(gui) <= {
        "enabled",
        "size",
        "max_recording_seconds",
    }:
        raise RunError(
            "invalid_config",
            "[runs.gui] may set only enabled, size and max_recording_seconds "
            "(runs.gui)",
        )
    enabled = gui.get("enabled", False)
    if not isinstance(enabled, bool):
        raise RunError("invalid_config", "runs.gui.enabled must be true or false")
    size = gui.get("size", DEFAULT_GUI_SIZE)
    if not isinstance(size, str) or not GUI_SIZE_RE.fullmatch(size):
        raise RunError(
            "invalid_config",
            "runs.gui.size must be a screen size like 1280x800, from 100 to 9999 "
            "pixels each way",
        )
    seconds = gui.get("max_recording_seconds", DEFAULT_RECORDING_SECONDS)
    if (
        not isinstance(seconds, int)
        or isinstance(seconds, bool)
        or not 1 <= seconds <= MAX_RECORDING_SECONDS
    ):
        raise RunError(
            "invalid_config",
            "runs.gui.max_recording_seconds must be a whole number of seconds "
            f"from 1 to {MAX_RECORDING_SECONDS}",
        )
    return GuiConfig(enabled=enabled, size=size, max_recording_seconds=seconds)


def _concurrency_limit(value: object, key: str) -> int:
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not 1 <= value <= MAX_CONCURRENCY_LIMIT
    ):
        raise RunError(
            "invalid_config",
            f"{key} must be a whole number from 1 to {MAX_CONCURRENCY_LIMIT}",
        )
    return value


def _parse_max_concurrent(runs: dict[str, object]) -> int:
    return _concurrency_limit(
        runs.get("max_concurrent", DEFAULT_MAX_CONCURRENT), "runs.max_concurrent"
    )


def parse_turn_timeout(runs: dict[str, object]) -> int:
    """`[runs] turn_timeout`: whole minutes from 1 to 1440, 120 when unset."""
    value = runs.get("turn_timeout", DEFAULT_TURN_TIMEOUT_MINUTES)
    if (
        not isinstance(value, int)
        or isinstance(value, bool)
        or not MIN_TURN_TIMEOUT_MINUTES <= value <= MAX_TURN_TIMEOUT_MINUTES
    ):
        raise RunError(
            "invalid_config",
            f"runs.turn_timeout must be a whole number of minutes from "
            f"{MIN_TURN_TIMEOUT_MINUTES} to {MAX_TURN_TIMEOUT_MINUTES}",
        )
    return value


def parse_runs_table(runs: object) -> dict[str, RepoConfig]:
    """Check the shape of a [runs] table, and return its repositories. Reads
    no file, so a host path passes on any machine.

    It checks [runs.egress] as well, so every reader of this table refuses a
    bad resolver list, the owner's Mac included. The import is deferred
    because the egress rules read this module's own RunError.
    """
    from romper.runs.egress import parse_egress_table
    from romper.runs.webhooks import parse_webhooks_table

    if not isinstance(runs, dict) or not set(runs) <= {
        "repos",
        "egress",
        "agents",
        "turn_timeout",
        "webhooks",
        "max_concurrent",
        "gui",
    }:
        raise RunError(
            "invalid_config",
            "[runs] may contain only turn_timeout, max_concurrent, [runs.repos], "
            "[runs.egress], [runs.agents], [runs.webhooks] and [runs.gui]",
        )
    parse_egress_table(runs)
    parse_webhooks_table(runs)
    parse_agents_table(runs)
    parse_turn_timeout(runs)
    parse_gui_table(runs)
    _parse_max_concurrent(runs)
    if "repos" not in runs:
        raise RunError(
            "invalid_config", "[runs.repos] must declare at least one repository"
        )
    repos = runs["repos"]
    if not isinstance(repos, dict) or not repos:
        raise RunError(
            "invalid_config", "[runs.repos] must declare at least one repository"
        )
    parsed: dict[str, RepoConfig] = {}
    for slug, section in repos.items():
        if not valid_repo_slug(slug):
            raise RunError(
                "invalid_config", "[runs.repos] has an invalid repository slug"
            )
        key = f"runs.repos.{slug}"
        if not isinstance(section, dict) or not set(section) <= {"path", "base_ref"}:
            raise RunError("invalid_config", f"{key} may set only path and base_ref")
        path = section.get("path")
        if not _valid_absolute_path(path):
            raise RunError(
                "invalid_config", f"{key}.path must be an absolute directory path"
            )
        base_ref = section.get("base_ref")
        if not valid_base_ref(base_ref):
            raise RunError(
                "invalid_config",
                f"{key}.base_ref must be a full refs/heads/ or refs/tags/ name",
            )
        parsed[slug] = RepoConfig(slug=slug, path=Path(path), base_ref=base_ref)
    return parsed


def check_private_dir(fd: int, label: str = "directory") -> None:
    info = os.fstat(fd)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
        raise OSError(f"{label} must be private and owned by this user")


def open_private_subdir(
    parent_fd: int,
    name: str,
    *,
    create: bool = False,
    exclusive: bool = False,
) -> int:
    if name in ("", ".", "..") or "/" in name or "\x00" in name:
        raise OSError("unsafe directory component")
    check_private_dir(parent_fd)
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
        except FileExistsError:
            if exclusive:
                raise
    dir_fd = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        dir_fd=parent_fd,
    )
    try:
        check_private_dir(dir_fd)
        info = os.fstat(dir_fd)
        entry = os.lstat(name, dir_fd=parent_fd)
        if not stat.S_ISDIR(entry.st_mode) or (entry.st_dev, entry.st_ino) != (
            info.st_dev,
            info.st_ino,
        ):
            raise OSError("directory changed while opening")
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def _temp_roots() -> tuple[tuple[Path, Path], ...]:
    roots: list[tuple[Path, Path]] = []
    seen: set[tuple[Path, Path]] = set()
    for candidate in (Path(tempfile.gettempdir()), Path("/tmp"), Path("/var/tmp")):
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved == Path("/") or not resolved.is_dir():
            continue
        pair = (candidate, resolved)
        if pair not in seen:
            seen.add(pair)
            roots.append(pair)
    return tuple(roots)


def _os_sticky_temp_anchors() -> frozenset[Path]:
    anchors: set[Path] = set()
    for candidate in (Path("/tmp"), Path("/var/tmp")):
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if resolved != Path("/") and resolved.is_dir():
            anchors.add(resolved)
    return frozenset(anchors)


def _is_inside_temp_root(canonical_root: Path) -> bool:
    for _, resolved_base in _temp_roots():
        if (
            canonical_root.is_relative_to(resolved_base)
            and canonical_root.relative_to(resolved_base).parts
        ):
            return True
    return False


def _open_dir_chain(start_fd: int, parts: tuple[str, ...]) -> int:
    euid = os.geteuid()
    current_fd = os.dup(start_fd)
    try:
        for part in parts:
            if part in ("", ".", "..") or "/" in part or "\x00" in part:
                raise OSError("unsafe path component")
            next_fd = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=current_fd,
            )
            try:
                info = os.fstat(next_fd)
                entry = os.lstat(part, dir_fd=current_fd)
                if (
                    not stat.S_ISDIR(entry.st_mode)
                    or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != euid
                    or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino)
                ):
                    raise OSError("directory must be owned by this user")
            except BaseException:
                os.close(next_fd)
                raise
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def _relative_under_root(
    path: Path, local_root: Path, resolved_root: Path
) -> tuple[str, ...] | None:
    if not path.is_absolute() or ".." in path.parts:
        return None
    for root in (resolved_root, local_root):
        if path.is_relative_to(root):
            parts = path.relative_to(root).parts
            if parts:
                return parts
    return None


def _open_validated_local_root(canonical_root: Path) -> int:
    if not canonical_root.is_absolute() or ".." in canonical_root.parts:
        raise RunError(
            "invalid_local_root",
            "local root must be an absolute path inside a temporary directory",
        )
    if not _is_inside_temp_root(canonical_root):
        raise RunError(
            "invalid_local_root",
            "local root must be inside a user temporary directory",
        )
    parts = canonical_root.parts[1:]
    if not parts:
        raise RunError(
            "invalid_local_root",
            "local root must be inside a user temporary directory",
        )
    euid = os.geteuid()
    sticky_anchors = _os_sticky_temp_anchors()
    try:
        current_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        raise RunError(
            "invalid_local_root",
            "local root ancestry could not be opened",
        ) from None
    try:
        root_info = os.fstat(current_fd)
        if (
            not stat.S_ISDIR(root_info.st_mode)
            or root_info.st_uid != 0
            or root_info.st_mode & 0o022
        ):
            raise RunError(
                "invalid_local_root",
                "local root ancestry has untrusted root permissions",
            )
        current_path = Path("/")
        entered_user_space = False
        last_index = len(parts) - 1
        for index, part in enumerate(parts):
            if part in ("", ".", "..") or "/" in part or "\x00" in part:
                raise RunError(
                    "invalid_local_root",
                    "local root contains an unsafe path component",
                )
            try:
                next_fd = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=current_fd,
                )
            except OSError:
                raise RunError(
                    "invalid_local_root",
                    "local root must be an existing symlink-free directory",
                ) from None
            try:
                info = os.fstat(next_fd)
                entry_info = os.lstat(part, dir_fd=current_fd)
            except OSError:
                os.close(next_fd)
                raise RunError(
                    "invalid_local_root",
                    "local root ancestry could not be verified",
                ) from None
            os.close(current_fd)
            current_fd = next_fd
            current_path = current_path / part
            if (
                not stat.S_ISDIR(entry_info.st_mode)
                or not stat.S_ISDIR(info.st_mode)
                or (entry_info.st_dev, entry_info.st_ino) != (info.st_dev, info.st_ino)
            ):
                raise RunError(
                    "invalid_local_root",
                    "local root ancestry changed while opening",
                )
            if index == last_index:
                if info.st_uid != euid or info.st_mode & 0o077:
                    raise RunError(
                        "invalid_local_root",
                        "local root must be a private directory owned by this user",
                    )
                continue
            if not entered_user_space and current_path in sticky_anchors:
                if info.st_uid != 0 or (
                    info.st_mode & 0o022 and not (info.st_mode & stat.S_ISVTX)
                ):
                    raise RunError(
                        "invalid_local_root",
                        "temporary directory anchor has untrusted ownership or permissions",
                    )
                entered_user_space = True
                continue
            if info.st_mode & 0o022:
                raise RunError(
                    "invalid_local_root",
                    "local root ancestor directory must not be group- or world-writable",
                )
            if entered_user_space:
                if info.st_uid != euid:
                    raise RunError(
                        "invalid_local_root",
                        "local root ancestor directory must be owned by this user",
                    )
            else:
                if info.st_uid not in (0, euid):
                    raise RunError(
                        "invalid_local_root",
                        "local root ancestor directory has untrusted ownership",
                    )
                if info.st_uid == euid and euid != 0:
                    entered_user_space = True
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def open_validated_local_root(resolved_root: Path) -> int:
    return _open_validated_local_root(resolved_root)


def verify_local_root_path(root_fd: int, resolved_root: Path) -> None:
    try:
        expected = os.fstat(root_fd)
    except OSError:
        raise RunError(
            "invalid_local_root",
            "local root descriptor is no longer valid",
        ) from None
    if (
        not stat.S_ISDIR(expected.st_mode)
        or expected.st_uid != os.geteuid()
        or expected.st_mode & 0o077
    ):
        raise RunError(
            "invalid_local_root",
            "local root must be a private directory owned by this user",
        )
    check_fd = _open_validated_local_root(resolved_root)
    try:
        current = os.fstat(check_fd)
    finally:
        os.close(check_fd)
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        raise RunError(
            "invalid_local_root",
            "local root path changed since opening",
        )


def open_local_root(local_root: Path) -> tuple[int, Path]:
    if not local_root.is_absolute() or ".." in local_root.parts:
        raise RunError(
            "invalid_local_root",
            "local root must be an absolute path inside a temporary directory",
        )
    match: tuple[Path, tuple[str, ...]] | None = None
    for raw_base, resolved_base in _temp_roots():
        for base in (resolved_base, raw_base):
            if local_root.is_relative_to(base):
                rel = local_root.relative_to(base).parts
                if rel:
                    match = (resolved_base, rel)
                    break
        if match is not None:
            break
    if match is None:
        raise RunError(
            "invalid_local_root",
            "local root must be inside a user temporary directory",
        )
    resolved_base, rel_parts = match
    canonical_root = resolved_base.joinpath(*rel_parts)
    root_fd = _open_validated_local_root(canonical_root)
    return root_fd, canonical_root


def _read_local_toml(layout: "RunsLayout", local_root: Path, config_path: Path) -> dict:
    rel_parts = _relative_under_root(config_path, local_root, layout.root)
    if rel_parts is None:
        raise RunError("invalid_config", "config must be inside the local root")
    try:
        parent_fd = _open_dir_chain(layout.root_fd, rel_parts[:-1])
        try:
            cfg_fd = os.open(
                rel_parts[-1],
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=parent_fd,
            )
        finally:
            os.close(parent_fd)
    except OSError:
        raise RunError(
            "invalid_config",
            "config must be an existing symlink-free file inside the local root",
        ) from None
    try:
        info = os.fstat(cfg_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_nlink != 1
            or info.st_size > MAX_CONFIG_BYTES
        ):
            raise RunError(
                "invalid_config",
                "config must be a regular single-link file owned by this user",
            )
        with os.fdopen(cfg_fd, "rb") as handle:
            cfg_fd = -1
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except RunError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise
    except OSError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise RunError("invalid_config", "config could not be read") from None
    return _decode_config(raw)


def _decode_config(raw: bytes) -> dict:
    if len(raw) > MAX_CONFIG_BYTES:
        raise RunError("invalid_config", "config exceeds size limit")
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise RunError("invalid_config", "config is not valid UTF-8 TOML") from None
    if not isinstance(data, dict):
        raise RunError("invalid_config", "config must be a TOML table")
    return data


def read_host_settings(path: Path, trusted_uid: int = 0) -> dict:
    """Read the host's settings file. It belongs to root alone, so the check is
    the file itself: a regular single-link file nobody else can read.

    It takes the path and the owner, not a layout, because the installer reads
    the settings before the host has a run state directory to check.
    """
    try:
        cfg_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise RunError(
            "invalid_config", f"{path} must be an existing symlink-free file"
        ) from None
    try:
        info = os.fstat(cfg_fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != trusted_uid
            or info.st_nlink != 1
            or info.st_mode & 0o077
            or info.st_size > MAX_CONFIG_BYTES
        ):
            raise RunError(
                "invalid_config",
                f"{path} must be a single-link regular file owned by uid "
                f"{trusted_uid} that nobody else can read",
            )
        with os.fdopen(cfg_fd, "rb") as handle:
            cfg_fd = -1
            raw = handle.read(MAX_CONFIG_BYTES + 1)
    except RunError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise
    except OSError:
        if cfg_fd >= 0:
            os.close(cfg_fd)
        raise RunError("invalid_config", f"{path} could not be read") from None
    return _decode_config(raw)


def load_host_config(layout: "RunsLayout") -> RunsConfig:
    """The approved repositories of a host. The [runs] section is optional: a
    host without one answers for the runs it already has and approves no
    repository. Only a local root may name a sandbox binary, so a host config
    that names one is refused with the rest of the section."""
    data = read_host_settings(layout.settings, layout.trusted_uid)
    if "runs" not in data:
        return RunsConfig(repos={}, sandbox=None)
    return RunsConfig(
        repos={
            slug: _host_repo(layout, repo)
            for slug, repo in parse_runs_table(data["runs"]).items()
        },
        sandbox=None,
        turn_timeout=parse_turn_timeout(data["runs"]),
        agents=parse_agents_table(data["runs"]),
        webhooks=_webhooks(data["runs"]),
        max_concurrent=_parse_max_concurrent(data["runs"]),
        gui=parse_gui_table(data["runs"]),
    )


def _host_repo(layout: "RunsLayout", repo: RepoConfig) -> RepoConfig:
    """Hold a configured repository to the part of the host rule that is in
    the config itself: an absolute path under the root, outside the
    directories that hold run data.

    The rest of the rule is about the directories, which can change after this
    is read: every one of them from the root down must belong to the trusted
    user, be no symlink, and be writable by nobody else. Each run holds them
    to it where it reaches for the repository (`resolve_source_repo`), so a
    repository that has been moved or deleted fails its own runs with
    `invalid_repo` instead of stopping the daemon from serving the rest.
    """
    if layout.repo_rel_parts(repo.path) is None:
        raise RunError(
            "invalid_repo",
            f"approved repository {repo.path} must be an absolute directory "
            f"under {layout.root}",
        )
    return repo


def load_local_config(
    layout: "RunsLayout", local_root: Path, config_path: Path
) -> RunsConfig:
    data = _read_local_toml(layout, local_root, config_path)
    if set(data.keys()) != {"runs"}:
        raise RunError(
            "invalid_config", "local runs config may contain only the [runs] section"
        )
    runs = data["runs"]
    if not isinstance(runs, dict):
        raise RunError("invalid_config", "[runs] must be a table")
    sandbox = runs.get("sandbox")
    repos = parse_runs_table(
        {key: value for key, value in runs.items() if key != "sandbox"}
    )
    return RunsConfig(
        repos={
            slug: _local_repo(layout, local_root, repo) for slug, repo in repos.items()
        },
        sandbox=None if sandbox is None else _parse_sandbox_table(sandbox),
        turn_timeout=parse_turn_timeout(runs),
        agents=parse_agents_table(runs),
        webhooks=_webhooks(runs),
        max_concurrent=_parse_max_concurrent(runs),
        gui=parse_gui_table(runs),
    )


def _webhooks(runs: object) -> "webhooks.WebhookConfig | None":
    """The `[runs.webhooks]` table of one config, parsed by its own module.
    The import is deferred because that module reads this one's RunError."""
    from romper.runs.webhooks import parse_webhooks_table

    return parse_webhooks_table(runs)


def _local_repo(layout: "RunsLayout", local_root: Path, repo: RepoConfig) -> RepoConfig:
    repo_rel = _relative_under_root(repo.path, local_root, layout.root)
    if repo_rel is None or repo_rel[0] in layout.reserved_dirs:
        raise RunError(
            "invalid_config",
            "approved repository path must live inside the local root outside logs/ and state/",
        )
    try:
        repo_fd = _open_dir_chain(layout.root_fd, repo_rel)
    except OSError:
        raise RunError(
            "invalid_config",
            "approved repository must be an existing symlink-free directory inside the local root",
        ) from None
    try:
        info = os.fstat(repo_fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise RunError(
                "invalid_config",
                "approved repository must be a directory owned by this user",
            )
    finally:
        os.close(repo_fd)
    return replace(repo, path=layout.root.joinpath(*repo_rel))

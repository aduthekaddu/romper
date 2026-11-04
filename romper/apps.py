"""Install, update, remove and check the catalog's apps on the host.

Every app lands where root alone can change it: a deb through apt, any other
program under /opt/romper/apps/ID/VERSION behind a wrapper in
/opt/romper/apps/bin, which only the romper account has on its PATH. The one
exception is a vendor install script, which runs as the romper user and
writes into that user's home; romper then checks the commit it installed.
romper records what each install added in /var/lib/romper/apps.json, so
remove takes away exactly that, and it records every root file it writes in
the ownership ledger.
"""

import contextlib
import datetime
import fcntl
import hashlib
import json
import os
import pwd
import select
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from romper import catalog
from romper import signin as agent_signin
from romper.catalog import Recipe
from romper.provision import host

USER = "romper"
HOME = Path("/home/romper")
APPS = Path("/opt/romper/apps")
BIN = APPS / "bin"
APPLICATIONS = Path("/opt/romper/share/applications")
ICONS = Path("/opt/romper/share/icons")
APPARMOR = Path("/etc/apparmor.d")
PROFILES = Path("/opt/romper/share/apparmor")
STATE = Path("/var/lib/romper/apps.json")
PACKAGES = Path("/var/lib/romper/packages")
ROMPER = "/opt/romper/bin/romper"
# What a vendor script or build sees: no sudo (no_new_privs) and only this
# PATH, which leaves out /usr/local, where other software on the host lives.
USER_PATH = f"{BIN}:/usr/bin:/bin"
# setup and uninstall hold this lock; app changes take it too. setup names
# its descriptor in ROMPER_LOCK_FD, so its own apps install shares the lock.
LOCK = Path("/run/romper.lock")
# apt's own locks, in the order apt takes them.
APT_LOCKS = (
    Path("/var/lib/dpkg/lock-frontend"),
    Path("/var/lib/apt/lists/lock"),
    Path("/var/cache/apt/archives/lock"),
)
LOCK_FD = "ROMPER_LOCK_FD"
# A vendor script or build that runs longer than this is stopped.
SCRIPT_HOURS = 1

Runner = Callable[..., subprocess.CompletedProcess]


class AppError(RuntimeError):
    pass


def expand(path: str, home: Path | None = None) -> Path:
    """A recipe path, with ~ meaning the romper user's home."""
    if not path.startswith("~/"):
        return Path(path)
    return (HOME if home is None else home) / path[2:]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def bundle_sha256(folder: Path) -> str:
    """Digest of every entry in an installed bundle, so a damaged companion
    file fails the check instead of hiding behind the launcher's hash."""
    digest = hashlib.sha256()
    for path in sorted(folder.rglob("*")):
        name = path.relative_to(folder).as_posix()
        if path.is_symlink():
            digest.update(f"link\0{name}\0{os.readlink(path)}\0".encode())
        elif path.is_dir():
            digest.update(f"dir\0{name}\0".encode())
        else:
            mode = path.stat().st_mode & 0o777
            digest.update(f"file\0{name}\0{mode:o}\0{sha256_file(path)}\0".encode())
    return digest.hexdigest()


def now() -> str:
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextlib.contextmanager
def host_lock(path: Path | None = None):
    """One change to the host at a time: setup, uninstall or an app change."""
    inherited = os.environ.get(LOCK_FD, "")
    try:
        if inherited.isdigit():
            # flock on setup's own open file succeeds: it already holds it.
            fcntl.flock(int(inherited), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
            return
        with (path or LOCK).open("a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    except BlockingIOError:
        raise AppError(
            "another romper setup, uninstall or apps change is running on this host."
        ) from None


def read_doc(path: Path = STATE) -> dict:
    """The apps romper installed, and every package their installs added."""
    data = host.read_json(path)
    apps = data.get("apps", {})
    packages = data.get("packages", [])
    if not isinstance(apps, dict) or not isinstance(packages, list):
        raise AppError(f"{path} is damaged")
    return {"apps": apps, "packages": sorted(set(packages))}


def read_state(path: Path = STATE) -> dict:
    return read_doc(path)["apps"]


def write_state(apps: dict, path: Path = STATE) -> None:
    doc = read_doc(path)
    doc["apps"] = apps
    write_doc(doc, path)


def write_doc(doc: dict, path: Path = STATE) -> None:
    """Readable by the romper user, which reads it to build its dock."""
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    data = json.dumps(doc, indent=2, sort_keys=True).encode() + b"\n"
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def app_roots(recipe: Recipe, record: dict) -> list[Path]:
    """The folders an installed app runs its programs from."""
    fmt = record.get("format", recipe.source.format)
    if fmt == "deb":
        return [Path(record.get("binary") or recipe.source.binary).parent]
    if fmt == "script":
        return [Path(record["checkout"])] if record.get("checkout") else []
    return [APPS / recipe.id]


def write_file(path: Path, text: str, mode: int) -> None:
    """Replace path atomically. Files under /opt/romper need no ledger entry:
    uninstall removes the whole folder, which romper's marker proves it owns."""
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.romper")
    temp.unlink(missing_ok=True)
    temp.write_text(text, encoding="utf-8")
    os.chmod(temp, mode)
    os.replace(temp, path)


def binary_path(recipe: Recipe, version: str | None = None) -> Path:
    """Where the app's main program is once installed."""
    source = recipe.source
    if source.format == "deb":
        return Path(source.binary)
    if source.format == "script":
        return expand(source.binary)
    name = source.binary if source.format == "build" else recipe.command
    if source.bundle:
        name = source.member
    return APPS / recipe.id / (version or recipe.version) / name


def wrapper_text(recipe: Recipe, target: Path) -> str:
    lines = [
        "#!/bin/sh",
        f"# romper: {recipe.name} {recipe.version}. romper apps update changes it.",
    ]
    lines += [f"export {name}={shlex.quote(value)}" for name, value in recipe.env]
    argv = shlex.join([str(target), *recipe.args])
    lines.append(f'exec {argv} "$@"')
    return "\n".join(lines) + "\n"


def desktop_entry(recipe: Recipe) -> str:
    """The dock and menu entry. It runs romper apps launch, so it stays valid
    across updates; the menu lists CLIs, and the vendor lists its own apps."""
    icon = recipe.icon
    if icon.startswith("romper-"):
        icon = str(ICONS / f"{icon}.svg")
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name={recipe.name}",
        f"Exec={ROMPER} apps launch --no-wait {recipe.id}",
        f"Icon={icon}",
        "Terminal=false",
        f"NoDisplay={'true' if recipe.source.format == 'deb' else 'false'}",
        f"X-Romper-App={recipe.id}",
    ]
    if recipe.kind == "cli":
        lines.append("Categories=Development;")
    return "\n".join(lines) + "\n"


def unpack(archive: Path, name: str, dest: Path) -> None:
    """Copy one regular file out of a tar archive, and nothing else."""
    with tarfile.open(archive) as tar:
        try:
            member = tar.getmember(name)
        except KeyError:
            raise AppError(f"{name} is not in {archive.name}") from None
        if not member.isfile():
            raise AppError(f"{name} in the archive is not a file")
        with tar.extractfile(member) as packed, dest.open("wb") as unpacked:
            shutil.copyfileobj(packed, unpacked)


def _exited(handles: list[int], seconds: float) -> set[int]:
    """The pidfds whose process has exited within seconds."""
    poller = select.poll()
    for handle in handles:
        poller.register(handle, select.POLLIN)
    done: set[int] = set()
    deadline = time.monotonic() + seconds
    while len(done) < len(handles):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        for handle, _ in poller.poll(int(left * 1000)):
            done.add(handle)
            poller.unregister(handle)
    return done


def _romper_uid() -> int:
    return pwd.getpwnam(USER).pw_uid


class System:
    """The host's commands, behind one runner so tests can replace them."""

    def __init__(self, runner: Runner = subprocess.run, ledger: Path | None = None):
        self.runner = runner
        self.ledger = ledger
        self.apt_updated = False
        self.frontend = None
        self.arch: str | None = None

    def run(self, argv: list[str], *, quiet: bool = True, **kwargs) -> str:
        """Run a command and return its stdout; fail with its stderr."""
        if quiet:
            kwargs.setdefault("capture_output", True)
            kwargs.setdefault("text", True)
        result = self.runner(argv, **kwargs)
        if result.returncode:
            detail = (result.stderr or "").strip() if quiet else ""
            raise AppError(
                f"{shlex.join(argv)} failed{': ' + detail if detail else ''}"
            )
        return result.stdout if quiet else ""

    def ok(self, argv: list[str]) -> bool:
        return self.runner(argv, capture_output=True).returncode == 0

    def as_user(self, argv: list[str], *, quiet: bool = False, stdout=None) -> str:
        """Run argv as the romper user with a clean environment and no way to
        gain privileges, so a vendor script cannot use romper's sudo. timeout
        stops it, and everything it started, after SCRIPT_HOURS."""
        env = [
            f"HOME={HOME}",
            f"USER={USER}",
            f"LOGNAME={USER}",
            f"PATH={USER_PATH}",
            "LANG=C.UTF-8",
            f"TERM={os.environ.get('TERM', 'dumb')}",
        ]
        wrapped = ["runuser", "-u", USER, "--", "setpriv", "--no-new-privs"]
        wrapped += ["env", "-i", *env]
        wrapped += ["timeout", "--kill-after=60", f"{SCRIPT_HOURS}h", *argv]
        extra = {} if stdout is None else {"stdout": stdout}
        return self.run(
            wrapped, quiet=quiet, cwd=HOME, stdin=subprocess.DEVNULL, **extra
        )

    def stop_processes(
        self,
        roots: list[Path],
        *,
        proc: Path = Path("/proc"),
        wait: float = 10,
        pidfd_open=None,
        send=None,
        exited=None,
    ) -> int:
        """Stop the romper account's processes that run a program from one
        of roots: TERM, then KILL after wait seconds. Returns how many.

        Each process is pinned with a pidfd before it is checked, and is
        signalled through that pidfd, so a process that exits meanwhile
        cannot hand its number to another account's process."""
        pidfd_open = pidfd_open or os.pidfd_open
        send = send or signal.pidfd_send_signal
        exited = exited or _exited
        uid = os.getuid() if os.geteuid() != 0 else _romper_uid()
        handles = []
        for entry in proc.iterdir():
            if not entry.name.isdigit() or int(entry.name) == os.getpid():
                continue
            try:
                handle = pidfd_open(int(entry.name))
            except OSError:
                continue
            try:
                ours = entry.stat().st_uid == uid and any(
                    Path(
                        os.readlink(entry / "exe").removesuffix(" (deleted)")
                    ).is_relative_to(root)
                    for root in roots
                )
            except OSError:
                ours = False
            if ours:
                handles.append(handle)
            else:
                os.close(handle)
        try:
            alive = list(handles)
            for number in (signal.SIGTERM, signal.SIGKILL):
                for handle in list(alive):
                    try:
                        send(handle, number)
                    except ProcessLookupError:
                        alive.remove(handle)
                alive = [h for h in alive if h not in exited(alive, wait)]
                if not alive:
                    break
        finally:
            for handle in handles:
                os.close(handle)
        return len(handles)

    def checkout_head(self, checkout: Path) -> str | None:
        """The commit a checkout is at, read by the romper user, who owns the
        tree, so root never follows a link or ref that account controls.
        Anything but a commit id counts as unknown."""
        argv = ["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet"]
        argv.append("HEAD^{commit}")
        try:
            if os.geteuid() == 0:
                output = self.as_user(argv, quiet=True)
            else:
                output = self.run(argv)
        except AppError:
            return None
        head = output.strip()
        return head if catalog.COMMIT.fullmatch(head) else None

    def owned(self, path: Path) -> bool:
        return host.owned(path, ledger=self.ledger)

    def own(self, path: Path) -> None:
        host.own(path, ledger=self.ledger)

    def forget(self, path: Path) -> None:
        ledger = self.ledger or host.OWNED
        try:
            lines = ledger.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        kept = [line for line in lines if line != str(path)]
        ledger.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")

    def fetch(self, url: str, sha256: str, dest: Path) -> None:
        """Download url to dest and keep it only when its SHA256 matches."""
        temp = dest.with_name(dest.name + ".part")
        self.run(["curl", "-fsSL", "--retry", "3", "-o", str(temp), url])
        actual = sha256_file(temp)
        if actual != sha256:
            temp.unlink(missing_ok=True)
            raise AppError(f"{url} has SHA256 {actual}, not the pinned {sha256}")
        temp.rename(dest)

    def dpkg_version(self, package: str) -> str | None:
        result = self.runner(
            ["dpkg-query", "-W", "-f", "${db:Status-Status} ${Version}", package],
            capture_output=True,
            text=True,
        )
        status, _, version = result.stdout.partition(" ")
        return version if result.returncode == 0 and status == "installed" else None

    def installed_packages(self) -> dict[str, str]:
        """Each installed package, as name:arch, and its version."""
        output = self.run(
            [
                "dpkg-query",
                "-W",
                "-f",
                "${db:Status-Status} ${Package}:${Architecture} ${Version}\n",
            ]
        )
        return {
            parts[1]: parts[2]
            for parts in (line.split() for line in output.splitlines())
            if len(parts) == 3 and parts[0] == "installed"
        }

    def apt_env(self) -> dict[str, str]:
        return dict(
            os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_SUSPEND="1"
        )

    def apt_update(self) -> None:
        if not self.apt_updated:
            self.run(["apt-get", "update", "-qq"], env=self.apt_env())
            self.apt_updated = True

    def apt(self, *args: str) -> str:
        """apt-get, inside romper's hold on dpkg's frontend lock: apt is told
        the lock is held, and no other package manager can run meanwhile."""
        if self.frontend is None:
            raise AppError("apt-get runs only inside package_lock()")
        env = self.apt_env() | {"DPKG_FRONTEND_LOCKED": "1"}
        return self.run(["apt-get", "-o", "Debug::NoLocking=true", *args], env=env)

    @contextlib.contextmanager
    def package_lock(self, paths: tuple[Path, ...] = APT_LOCKS, wait: float = 300):
        """Hold apt's own locks, as apt does: dpkg's frontend lock, the
        package lists' and the download cache's. apt runs inside with its
        locking turned off, so its simulation and the real run see the same
        packages and the same indexes, and another package manager, or an
        apt-get update, waits until romper is done. The locks are taken all
        together or not at all, so romper never holds one while waiting."""
        self.apt_update()
        deadline = time.monotonic() + wait
        while True:
            handles = []
            try:
                for path in paths:
                    handle = path.open("a")
                    handles.append(handle)
                    fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                for handle in handles:
                    handle.close()
                if time.monotonic() > deadline:
                    raise AppError(
                        "another package manager holds apt's locks; try again later"
                    ) from None
                time.sleep(2)
        self.frontend = handles[0]
        try:
            yield
        finally:
            self.frontend = None
            for handle in handles:
                handle.close()

    def deb_identity(self, deb: Path) -> str:
        """The name:arch a .deb file installs as, read from the file."""
        fields = dict(
            line.split(": ", 1)
            for line in self.run(
                ["dpkg-deb", "--field", str(deb), "Package", "Architecture"]
            ).splitlines()
            if ": " in line
        )
        return f"{fields.get('Package')}:{fields.get('Architecture')}"

    def native_arch(self) -> str:
        if self.arch is None:
            self.arch = self.run(["dpkg", "--print-architecture"]).strip()
        return self.arch

    def package_status(self, key: str) -> str | None:
        """dpkg's status for name:arch, such as installed or config-files."""
        result = self.runner(
            ["dpkg-query", "-W", "-f", "${db:Status-Status}", key],
            capture_output=True,
            text=True,
        )
        status = result.stdout.strip()
        return status if result.returncode == 0 and status != "not-installed" else None

    def simulate(self, *args: str) -> dict[str, set[str]]:
        """What apt-get would install, upgrade and remove, without doing it,
        each package as name:arch."""
        installed = self.installed_packages()
        native = self.native_arch()
        plan: dict[str, set[str]] = {
            "install": set(),
            "upgrade": set(),
            "remove": set(),
        }
        for line in self.apt("-s", *args).splitlines():
            parts = line.split()
            if len(parts) < 2 or parts[0] not in ("Inst", "Remv", "Purg"):
                continue
            name = parts[1]
            if ":" not in name:
                arch = (
                    line.rsplit("[", 1)[-1].rstrip("])") if parts[0] == "Inst" else ""
                )
                if arch not in ("", "all") and "/" not in arch:
                    name = f"{name}:{arch}"
                elif f"{name}:all" in installed:
                    name = f"{name}:all"
                else:
                    name = f"{name}:{native}"
            if parts[0] == "Inst":
                upgrade = len(parts) > 2 and parts[2].startswith("[")
                plan["upgrade" if upgrade else "install"].add(name)
            else:
                plan["remove"].add(name)
        return plan

    def autoremovable(self) -> set[str]:
        """Packages apt would remove as no longer needed (simulated only)."""
        return self.simulate("autoremove")["remove"]


class Installer:
    def __init__(
        self,
        system: System | None = None,
        recipes: dict[str, Recipe] | None = None,
        state_path: Path = STATE,
        packages_path: Path = PACKAGES,
        log: Callable[[str], None] | None = None,
    ):
        self.system = system or System()
        self.recipes = recipes if recipes is not None else catalog.load()
        self.state_path = state_path
        self.packages_path = packages_path
        # Flushed: setup's output is a pipe, and its owner watches progress.
        self.log = log or (lambda line: print(line, flush=True))

    # -- records ---------------------------------------------------------

    def state(self) -> dict:
        return read_state(self.state_path)

    def save(self, app_id: str, record: dict | None) -> None:
        doc = read_doc(self.state_path)
        if record is None:
            doc["apps"].pop(app_id, None)
        else:
            doc["apps"][app_id] = record
        write_doc(doc, self.state_path)

    def owned_packages(self) -> set[str]:
        """Every package an app install added, whichever app added it."""
        return set(read_doc(self.state_path)["packages"])

    def set_owned_packages(self, names: set[str]) -> None:
        doc = read_doc(self.state_path)
        doc["packages"] = sorted(names)
        write_doc(doc, self.state_path)

    def mine(self, installed: dict[str, str], allowed: set[str]) -> set[str]:
        """Packages, as name:arch, that romper may change: allowed, what app
        installs added, and what setup installed by name."""
        native = self.system.native_arch()
        node = {
            f"{name}:{arch}" for name in self._packages() for arch in (native, "all")
        }
        return allowed | self.owned_packages() | node

    def check_apt_plan(self, plan: dict[str, set[str]], allowed: set[str], what: str):
        """Refuse an apt transaction that removes, or upgrades, a package that
        romper did not install: the host is shared."""
        mine = self.mine(self.system.installed_packages(), allowed)
        removes = plan["remove"] - allowed
        upgrades = plan["upgrade"] - mine
        if removes or upgrades:
            parts = []
            if removes:
                parts.append("remove " + ", ".join(sorted(removes)))
            if upgrades:
                parts.append("upgrade " + ", ".join(sorted(upgrades)))
            raise AppError(
                f"{what} would {' and '.join(parts)}, which romper did not "
                "install. Nothing was changed. Handle those packages yourself, "
                "then run this again."
            )

    def check_changes(
        self,
        before: dict[str, str],
        after: dict[str, str],
        allowed: set[str],
        what: str,
    ) -> None:
        """apt may resolve differently from its simulation if another package
        manager ran in between, so read what really changed."""
        removed = set(before) - set(after)
        changed = {key for key in set(before) & set(after) if before[key] != after[key]}
        unplanned = (removed | changed) - self.mine(after | before, allowed)
        if unplanned:
            raise AppError(
                f"{what} changed packages romper did not plan to change: "
                f"{', '.join(sorted(unplanned))}. Check them on the host."
            )

    def record_package(self, package: str) -> None:
        names = self._packages()
        if package not in names:
            self.packages_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            with self.packages_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{package}\n")

    def drop_package(self, package: str) -> None:
        names = [name for name in self._packages() if name != package]
        self.packages_path.write_text(
            "".join(f"{n}\n" for n in names), encoding="utf-8"
        )

    def _packages(self) -> list[str]:
        try:
            return self.packages_path.read_text(encoding="utf-8").split()
        except FileNotFoundError:
            return []

    def put(self, path: Path, text: str, mode: int) -> None:
        """Write a root file outside /opt/romper, refusing one romper did not
        create, and record it in the ownership ledger."""
        if (path.exists() or path.is_symlink()) and not self.system.owned(path):
            raise AppError(
                f"{path} exists, but romper did not create it. romper will not replace it."
            )
        write_file(path, text, mode)
        self.system.own(path)

    def unput(self, path: Path) -> None:
        if self.system.owned(path):
            path.unlink(missing_ok=True)
            self.system.forget(path)

    # -- plan ------------------------------------------------------------

    def resolve(self, ids: Iterable[str]) -> list[Recipe]:
        """The recipes for ids, each after the app it requires."""
        ordered: list[Recipe] = []

        def visit(app_id: str, chain: tuple[str, ...]) -> None:
            if app_id not in self.recipes:
                raise AppError(f"{app_id} is not in the catalog. Run romper apps list.")
            if app_id in chain:
                raise AppError(f"{app_id} requires itself through {' -> '.join(chain)}")
            recipe = self.recipes[app_id]
            if recipe.requires:
                visit(recipe.requires, (*chain, app_id))
            if recipe not in ordered:
                ordered.append(recipe)

        for app_id in ids:
            visit(app_id, ())
        return ordered

    def preflight(self, recipes: list[Recipe]) -> None:
        """Stop before any change when an app's package or files exist
        without romper's record of installing them."""
        state = self.state()
        problems = []
        for recipe in recipes:
            if recipe.id in state:
                continue
            source = recipe.source
            if source.format == "deb":
                if self.system.dpkg_version(source.package) is not None:
                    problems.append(f"the {source.package} package")
                if source.defaults_file:
                    path = Path(source.defaults_file)
                    if path.exists() and not self.system.owned(path):
                        problems.append(str(path))
            if source.format == "script" and expand(source.checkout).exists():
                problems.append(str(expand(source.checkout)))
            # What the vendor package will add must not be there already, or
            # its removal would take something romper did not bring.
            if recipe.adds_apparmor:
                loaded = loaded_profiles()
                if loaded is None:
                    raise AppError(
                        "cannot read the loaded AppArmor profiles; nothing was changed"
                    )
                problems += [
                    f"AppArmor profile {name}"
                    for name in recipe.adds_apparmor
                    if name in loaded
                ]
            problems += [
                path
                for path in (*recipe.adds_keyrings, *recipe.adds_apparmor_files)
                if Path(path).exists() or Path(path).is_symlink()
            ]
        if problems:
            raise AppError(
                "these exist, but romper did not install them, so it will not "
                "replace them: " + ", ".join(problems)
            )

    # -- install ---------------------------------------------------------

    def install(self, ids: Iterable[str], *, update: bool = False) -> list[str]:
        """Install the apps that are missing; with update, also move installed
        ones to the version their recipe pins. Returns the ids it changed."""
        recipes = self.resolve(ids)
        self.preflight(recipes)
        changed = []
        for recipe in recipes:
            record = self.state().get(recipe.id)
            if record is not None and not self.present(recipe, record):
                self.log(
                    f"==> {recipe.name} is recorded but missing; installing it again"
                )
            elif record is not None and (not update or self.current(recipe, record)):
                continue
            verb = "Updating" if record and not record.get("pending") else "Installing"
            self.log(f"==> {verb} {recipe.name} {recipe.version}")
            with tempfile.TemporaryDirectory(prefix="romper-app-") as temp:
                work = Path(temp)
                os.chmod(work, 0o755)
                new = getattr(self, f"_install_{recipe.source.format}")(
                    recipe, work, record
                )
            new |= {
                "version": recipe.version,
                "format": recipe.source.format,
                "installed": now(),
            }
            self.save(recipe.id, new)
            write_file(
                APPLICATIONS / f"romper-{recipe.id}.desktop",
                desktop_entry(recipe),
                0o644,
            )
            changed.append(recipe.id)
        return changed

    def begin(self, recipe: Recipe, record: dict | None, **known) -> None:
        """Record the install just before its first change to the host, so
        what an interrupted install leaves stays romper's to retry or remove,
        while an install refused before that leaves no record at all."""
        if record is None:
            self.save(recipe.id, self.pending(recipe) | known)

    def pending(self, recipe: Recipe) -> dict:
        record = {
            "pending": True,
            "version": recipe.version,
            "format": recipe.source.format,
        }
        if recipe.source.format == "deb":
            record["package"] = recipe.source.package
        if recipe.source.format == "script":
            record["checkout"] = str(expand(recipe.source.checkout))
        return record

    def present(self, recipe: Recipe, record: dict) -> bool:
        """Whether a recorded app is still on the host: uninstall removes
        /opt/romper and keeps the record."""
        if record.get("pending"):
            return False
        fmt = record.get("format")
        if fmt == "deb":
            return self.system.dpkg_version(record.get("package", "")) is not None
        if fmt == "script":
            return (
                Path(record.get("checkout", "")).is_dir()
                and (BIN / recipe.command).exists()
            )
        binary = Path(record.get("binary", ""))
        if recipe.command and not (BIN / recipe.command).exists():
            return False
        extras = [binary.parent / extra.path for extra in recipe.extras]
        if not (binary.is_file() and all(path.is_file() for path in extras)):
            return False
        if not recipe.source.bundle:
            return True
        bundle = record.get("bundle")
        return bundle is not None and (
            bundle_sha256(Path(bundle)) == record.get("bundle_sha256")
        )

    def current(self, recipe: Recipe, record: dict) -> bool:
        if record.get("version") != recipe.version:
            return False
        if recipe.source.format == "script":
            return record.get("commit") == recipe.source.commit
        return True

    def _install_deb(self, recipe: Recipe, work: Path, record: dict | None) -> dict:
        source = recipe.source
        deb = work / f"{source.package}_{recipe.version}.deb"
        self.system.fetch(source.download.url, source.download.sha256, deb)
        os.chmod(deb, 0o644)
        options = ("--no-install-recommends", "--no-remove")
        what = f"installing {recipe.name}"
        key = self.system.deb_identity(deb)
        if key.split(":")[0] != source.package:
            raise AppError(f"{deb.name} installs {key}, not {source.package}")
        app = {key}
        with self.system.package_lock():
            plan = self.system.simulate("install", *options, str(deb))
            # A retry after an install that got as far as the package itself
            # plans nothing; the version check below still applies.
            done = (
                self.system.package_status(key) == "installed"
                and self.system.dpkg_version(source.package) == recipe.version
            )
            if key not in plan["install"] | plan["upgrade"] and not done:
                raise AppError(f"apt's plan for {deb.name} does not install {key}")
            self.check_apt_plan(plan, app, what)
            self.begin(recipe, record, package_key=key)
            # The package's scripts read these, so they go in just before it.
            if source.defaults_file:
                self.put(Path(source.defaults_file), source.defaults_text, 0o644)
            for line in source.debconf:
                self.system.run(["debconf-set-selections"], input=line + "\n")
            before = self.system.installed_packages()
            failure = None
            try:
                self.system.apt("install", "-y", "-qq", *options, str(deb))
            except AppError as error:
                failure = error
            # Recorded even when apt failed part way, so a retry still knows them.
            after = self.system.installed_packages()
            self.set_owned_packages(self.owned_packages() | (set(after) - set(before)))
            self.check_changes(before, after, app, what)
            if failure is not None:
                raise failure
        self.record_package(source.package)
        installed = self.system.dpkg_version(source.package)
        if installed != recipe.version:
            raise AppError(f"{source.package} is at {installed}, not {recipe.version}")
        binary = Path(source.binary)
        self._check_binary(recipe, binary)
        return {"package": source.package, "package_key": key, **self._stamp(binary)}

    def _install_binary(self, recipe: Recipe, work: Path, record: dict | None) -> dict:
        download = work / recipe.command
        self.system.fetch(
            recipe.source.download.url, recipe.source.download.sha256, download
        )
        self.begin(recipe, record)
        return self._place(recipe, download)

    def _install_tar(self, recipe: Recipe, work: Path, record: dict | None) -> dict:
        archive = work / "download.tar.gz"
        self.system.fetch(
            recipe.source.download.url, recipe.source.download.sha256, archive
        )
        if recipe.source.bundle:
            return self._install_bundle(recipe, archive, record)
        program = work / recipe.command
        unpack(archive, recipe.source.member, program)
        self.begin(recipe, record)
        return self._place(recipe, program)

    def _install_bundle(
        self, recipe: Recipe, archive: Path, record: dict | None
    ) -> dict:
        target = APPS / recipe.id / recipe.version
        binary = binary_path(recipe)
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".bundle-", dir=target.parent) as temp:
            staged = Path(temp) / recipe.version
            staged.mkdir(mode=0o755)
            try:
                with tarfile.open(archive) as tar:
                    tar.extractall(staged, filter="data")
            except (tarfile.TarError, OSError) as error:
                raise AppError(
                    f"{recipe.name}: could not unpack bundle: {error}"
                ) from None
            program = staged / recipe.source.member
            if not program.is_file() or program.is_symlink():
                raise AppError(f"{recipe.name}: bundle has no regular launcher")
            self._check_binary(recipe, program)
            program.chmod(0o755)
            self.begin(recipe, record)
            if target.exists():
                shutil.rmtree(target)
            staged.rename(target)
            bundle = bundle_sha256(target)
        write_file(BIN / recipe.command, wrapper_text(recipe, binary), 0o755)
        self._drop_other_versions(recipe)
        return {**self._stamp(binary), "bundle": str(target), "bundle_sha256": bundle}

    def _place(self, recipe: Recipe, program: Path) -> dict:
        """Move a checked program into /opt/romper/apps and point its wrapper at it."""
        self._check_binary(recipe, program)
        target = binary_path(recipe)
        target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(program, 0o755)
        shutil.move(program, target)
        for extra in recipe.extras:
            self._place_extra(recipe, extra, program.parent, target.parent)
        write_file(BIN / recipe.command, wrapper_text(recipe, target), 0o755)
        self._drop_other_versions(recipe)
        return self._stamp(target)

    def _place_extra(
        self, recipe: Recipe, extra: catalog.Extra, work: Path, folder: Path
    ) -> None:
        name = Path(extra.path).name
        download = work / f"extra-{name}.download"
        self.system.fetch(extra.download.url, extra.download.sha256, download)
        unpacked = download
        if extra.member is not None:
            unpacked = work / f"extra-{name}"
            unpack(download, extra.member, unpacked)
        actual = sha256_file(unpacked)
        expected = extra.download.binary_sha256 or extra.download.sha256
        if actual != expected:
            raise AppError(
                f"{recipe.name}: {extra.path} has SHA256 {actual}, not {expected}"
            )
        dest = folder / extra.path
        dest.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        shutil.move(unpacked, dest)
        self.system.run(["chown", f"root:{extra.group}", str(dest)])
        os.chmod(dest, extra.mode)
        if extra.link:
            link = BIN / extra.link
            link.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            temp = link.with_name(f".{link.name}.romper")
            temp.unlink(missing_ok=True)
            temp.symlink_to(dest)
            os.replace(temp, link)
        if extra.apparmor:
            self.install_profile(extra.apparmor)

    def _install_script(self, recipe: Recipe, work: Path, record: dict | None) -> dict:
        source = recipe.source
        script = work / "install.sh"
        self.system.fetch(source.download.url, source.download.sha256, script)
        os.chmod(script, 0o644)
        self.begin(recipe, record)
        self.system.as_user(["bash", str(script), *source.args])
        checkout = expand(source.checkout)
        head = self.system.checkout_head(checkout)
        if head != source.commit:
            raise AppError(f"{checkout} is at {head}, not the pinned {source.commit}")
        binary = expand(source.binary)
        if not binary.is_file():
            raise AppError(f"the {recipe.name} script did not install {binary}")
        write_file(BIN / recipe.command, wrapper_text(recipe, binary), 0o755)
        return {"commit": head, "checkout": str(checkout), "binary": str(binary)}

    def _install_build(self, recipe: Recipe, work: Path, record: dict | None) -> dict:
        source = recipe.source
        self.begin(recipe, record)
        self.system.as_user(list(source.build))
        output = expand(source.output)
        built = output / source.binary
        if not built.is_file() or built.is_symlink():
            raise AppError(f"the {recipe.name} build left no program at {built}")
        # The build tree belongs to the romper user, who could point any part
        # of it at a root-only file. So that user packs it, reading only what
        # it may read, and root unpacks it where only root can change it,
        # refusing links out, devices and setuid bits, then checks the copy.
        archive = work / "build.tar"
        with archive.open("wb") as handle:
            self.system.as_user(
                ["tar", "-C", str(output), "-cf", "-", "."], stdout=handle
            )
        target = binary_path(recipe).parent
        staged = target.with_name(target.name + ".new")
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(mode=0o755, parents=True)
        try:
            with tarfile.open(archive) as tar:
                tar.extractall(staged, filter="data")
        except (tarfile.TarError, OSError) as error:
            shutil.rmtree(staged, ignore_errors=True)
            raise AppError(
                f"the {recipe.name} build could not be copied: {error}"
            ) from None
        self.system.run(["chown", "-R", "-h", "-P", "root:root", str(staged)])
        self.system.run(["chmod", "-R", "u+rwX,go+rX,go-w", str(staged)])
        # Chromium uses a chrome-sandbox helper whenever one sits next to it
        # and aborts when it is not setuid root. Without it, Chromium uses the
        # user-namespace sandbox that romper's AppArmor profile allows.
        (staged / "chrome-sandbox").unlink(missing_ok=True)
        self._check_binary(recipe, staged / source.binary)
        shutil.rmtree(target, ignore_errors=True)
        staged.rename(target)
        self._drop_other_versions(recipe)
        self.install_profile(recipe.apparmor)
        return self._stamp(target / source.binary)

    def install_profile(self, name: str) -> None:
        """Install and load one of romper's AppArmor profiles."""
        path = APPARMOR / name
        self.put(path, (PROFILES / name).read_text(encoding="utf-8"), 0o644)
        self.system.run(["apparmor_parser", "-r", "-W", str(path)])

    def _check_binary(self, recipe: Recipe, path: Path) -> None:
        expected = recipe.source.download.binary_sha256 or recipe.source.download.sha256
        actual = sha256_file(path)
        if actual != expected:
            raise AppError(
                f"{recipe.name}: {path} has SHA256 {actual}, not the pinned {expected}"
            )

    def _stamp(self, path: Path) -> dict:
        info = path.stat()
        return {
            "binary": str(path),
            "binary_sha256": sha256_file(path),
            "binary_size": info.st_size,
            "binary_mtime_ns": info.st_mtime_ns,
        }

    def _drop_other_versions(self, recipe: Recipe) -> None:
        folder = APPS / recipe.id
        for path in folder.iterdir():
            if path.name != recipe.version:
                shutil.rmtree(path, ignore_errors=True)

    # -- remove ----------------------------------------------------------

    def remove(self, app_id: str) -> None:
        recipe = self.recipes.get(app_id)
        record = self.state().get(app_id)
        if recipe is None or record is None:
            raise AppError(f"{app_id} is not installed by romper")
        needed_by = [
            other.name
            for other in self.recipes.values()
            if other.requires == app_id and other.id in self.state()
        ]
        if needed_by:
            raise AppError(
                f"remove {', '.join(needed_by)} first: it needs {recipe.name}"
            )
        self.log(f"==> Removing {recipe.name}")
        fmt = record.get("format", recipe.source.format)
        stopped = self.system.stop_processes(app_roots(recipe, record))
        if stopped:
            self.log(f"    stopped {stopped} running {recipe.name} processes")
        if fmt == "deb":
            package = record["package"]
            key = record.get("package_key") or f"{package}:{self.system.native_arch()}"
            what = f"removing {recipe.name}"
            with self.system.package_lock():
                # Any state but absent: an interrupted install may have left it
                # unpacked or half configured.
                if self.system.package_status(key) is not None:
                    self.purge({key}, self.system.installed_packages(), what)
                left = self.system.package_status(key)
                if left is not None:
                    raise AppError(
                        f"{key} is still {left} after the purge; romper kept its record"
                    )
                self.drop_package(package)
                owned = self.owned_packages() - {key}
                self.set_owned_packages(owned)
                # Then what any app's install added that nothing needs any more.
                leftovers = owned & self.system.autoremovable()
                if leftovers:
                    self.purge(leftovers, self.system.installed_packages(), what)
                    self.set_owned_packages(owned - leftovers)
            if recipe.source.defaults_file:
                self.unput(Path(recipe.source.defaults_file))
        elif fmt == "script":
            checkout = Path(record["checkout"])
            self.system.as_user(["rm", "-rf", "--", str(checkout)])
        else:
            shutil.rmtree(APPS / app_id, ignore_errors=True)
        if recipe.command:
            (BIN / recipe.command).unlink(missing_ok=True)
        for extra in recipe.extras:
            if extra.link:
                (BIN / extra.link).unlink(missing_ok=True)
            if extra.apparmor:
                self.remove_profile(extra.apparmor)
        if fmt == "build" and recipe.apparmor:
            self.remove_profile(recipe.apparmor)
        (APPLICATIONS / f"romper-{app_id}.desktop").unlink(missing_ok=True)
        self.save(app_id, None)

    def purge(self, keys: set[str], before: dict[str, str], what: str) -> None:
        """Purge exactly keys, after apt's plan shows nothing else goes."""
        if not keys:
            return
        plan = self.system.simulate("purge", *sorted(keys))
        self.check_apt_plan(plan, keys, what)
        failure = None
        try:
            self.system.apt("purge", "-y", "-qq", *sorted(keys))
        except AppError as error:
            failure = error
        self.check_changes(before, self.system.installed_packages(), keys, what)
        if failure is not None:
            raise failure

    def remove_profile(self, name: str) -> None:
        path = APPARMOR / name
        if self.system.owned(path):
            self.system.ok(["apparmor_parser", "-R", str(path)])
            self.unput(path)


# -- checks ---------------------------------------------------------------


def signin_state(
    recipe: Recipe, home: Path | None = None, *, system: System | None = None
) -> str:
    if recipe.command:
        state = agent_signin.cli_state(
            recipe.id, home or HOME, BIN / recipe.command, (system or System()).runner
        )
        if state is not None:
            return state
    signin = recipe.signin
    if not signin.needed:
        return "not needed"
    try:
        if signin.files:
            paths = [expand(file, home) for file in signin.files]
            ok = any(path.is_file() and path.stat().st_size > 0 for path in paths)
        elif signin.json_file:
            data = json.loads(
                expand(signin.json_file, home).read_text(encoding="utf-8")
            )
            ok = isinstance(data, dict) and bool(data.get(signin.json_key))
        else:
            path = expand(signin.sqlite_file, home)
            if not path.is_file():
                return "needs sign-in"
            uri = f"file:{path}?mode=ro"
            with sqlite3.connect(uri, uri=True, timeout=2) as db:
                ok = db.execute(signin.sqlite_query).fetchone() is not None
    except FileNotFoundError:
        ok = False
    except (OSError, ValueError, sqlite3.Error):
        return "unknown"
    return "signed in" if ok else "needs sign-in"


def loaded_profiles(
    path: Path = Path("/sys/kernel/security/apparmor/profiles"),
) -> set[str] | None:
    """The names of the loaded AppArmor profiles, or None when unreadable."""
    try:
        return {line.rsplit(" (", 1)[0] for line in path.read_text().splitlines()}
    except OSError:
        return None


def sandbox_state(recipe: Recipe, system: System) -> str:
    """What keeps the app's Chromium sandbox on, if it has one."""
    parts = []
    if recipe.apparmor:
        names = loaded_profiles()
        if names is None:
            # Only root can read the list; romper apps list as romper says so.
            state = "unknown (run as root)"
        else:
            state = "loaded" if recipe.apparmor in names else "missing"
        parts.append(f"apparmor {recipe.apparmor}: {state}")
    if recipe.setuid_helper:
        try:
            info = os.lstat(recipe.setuid_helper)
            good = (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == 0
                and stat.S_IMODE(info.st_mode) == 0o4755
            )
        except OSError:
            good = False
        parts.append(f"setuid helper: {'ok' if good else 'missing'}")
    return "; ".join(parts) or "none"


def check(recipe: Recipe, record: dict | None, *, verify: bool, system: System) -> dict:
    """One app's state as romper apps list reports it."""
    result = {
        "id": recipe.id,
        "name": recipe.name,
        "kind": recipe.kind,
        "pinned": recipe.version,
        "installed": None,
        "status": "not installed",
        "signin": None,
        "sandbox": None,
    }
    if record is None:
        return result
    result["installed"] = record.get("version")
    if record.get("pending"):
        result["status"] = (
            f"install did not finish; run romper apps install {recipe.id}"
        )
        return result
    problems = []
    if record.get("version") != recipe.version:
        problems.append(f"recipe pins {recipe.version}")
    fmt = record.get("format")
    if fmt == "deb":
        actual = system.dpkg_version(record["package"])
        if actual != record.get("version"):
            problems.append(f"dpkg reports {actual}")
    if fmt == "script":
        head = system.checkout_head(Path(record["checkout"]))
        result["commit"] = head
        if head != recipe.source.commit:
            problems.append("checkout is not at the pinned commit")
    if "binary" in record:
        result["binary"] = record["binary"]
    if "binary" in record and fmt != "script":
        path = Path(record["binary"])
        expected = recipe.source.download.binary_sha256 or recipe.source.download.sha256
        actual = _binary_sha(path, record, verify)
        result["binary_sha256"] = actual
        if actual != expected:
            problems.append("binary does not match the recipe")
        for extra in recipe.extras:
            try:
                extra_sha = sha256_file(path.parent / extra.path)
            except OSError:
                extra_sha = None
            result.setdefault("extras", {})[extra.path] = extra_sha
            if extra_sha != (extra.download.binary_sha256 or extra.download.sha256):
                problems.append(f"{extra.path} does not match the recipe")
        if recipe.source.bundle:
            bundle = record.get("bundle")
            actual_bundle = (
                bundle_sha256(Path(bundle))
                if verify and bundle
                else record.get("bundle_sha256")
            )
            result["bundle_sha256"] = actual_bundle
            if actual_bundle != record.get("bundle_sha256"):
                problems.append("bundle does not match the install")
    result["status"] = "ok" if not problems else "; ".join(problems)
    result["signin"] = signin_state(recipe, system=system)
    result["sandbox"] = sandbox_state(recipe, system)
    return result


def _binary_sha(path: Path, record: dict, verify: bool) -> str | None:
    """The binary's SHA256; without verify, reuse the install's when the file
    still has the size and time it had then."""
    try:
        info = path.stat()
    except OSError:
        return None
    unchanged = info.st_size == record.get(
        "binary_size"
    ) and info.st_mtime_ns == record.get("binary_mtime_ns")
    if unchanged and not verify:
        return record.get("binary_sha256")
    return sha256_file(path)


def expected_lines(recipes: dict[str, Recipe], state: dict) -> list[str]:
    """host-diff allow lines for what the installed apps add to the host."""
    lines = []
    for app_id in state:
        recipe = recipes.get(app_id)
        if recipe is None:
            continue
        lines += [f"apparmor-profile {name}" for name in recipe.adds_apparmor]
        lines += [f"keyring {path}" for path in recipe.adds_keyrings]
        lines += [f"apparmor-file {path}" for path in recipe.adds_apparmor_files]
    return sorted(set(lines))

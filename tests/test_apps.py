import base64
import contextlib
import copy
import dataclasses
import fcntl
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest
from test_catalog import ROOT, recipe_data

from romper import apps, catalog, config

# -- wrappers and entries -----------------------------------------------------


def test_the_wrapper_sets_the_recipe_env_and_args():
    recipe = catalog.parse(
        "tool",
        recipe_data(env={"TOOL_NO_UPDATE": "1 2"}, args=["-c", "x=false"]),
    )
    text = apps.wrapper_text(recipe, Path("/opt/romper/apps/tool/1.2.3/tool"))
    assert text.startswith("#!/bin/sh\n")
    assert "export TOOL_NO_UPDATE='1 2'\n" in text
    assert text.endswith('exec /opt/romper/apps/tool/1.2.3/tool -c x=false "$@"\n')


def test_the_desktop_entry_launches_through_romper():
    recipe = catalog.load(ROOT / "catalog")["claude-code"]
    entry = apps.desktop_entry(recipe)
    assert "Exec=/opt/romper/bin/romper apps launch --no-wait claude-code\n" in entry
    assert "Icon=/opt/romper/share/icons/romper-claude-code.svg\n" in entry
    assert "X-Romper-App=claude-code\n" in entry


# -- the installer ------------------------------------------------------------


class FakeSystem(apps.System):
    """Records commands; downloads come from a dict of url -> bytes."""

    def __init__(self, ledger: Path, files: dict[str, bytes]):
        super().__init__(runner=self.refuse, ledger=ledger)
        self.files = files
        self.commands: list[list[str]] = []
        self.installed: dict[str, str] = {}
        self.base = {"libc6"}
        self.removable: set[str] = set()
        self.plans: dict[str, dict] = {}
        self.on_user = None

    def refuse(self, argv, **kwargs):
        raise AssertionError(f"unexpected command {argv}")

    def run(self, argv, *, quiet=True, **kwargs):
        self.commands.append(list(argv))
        return ""

    def as_user(self, argv, *, quiet=False):
        self.commands.append(["as-user", *argv])
        if argv[:2] == ["rm", "-rf"]:
            shutil.rmtree(argv[-1], ignore_errors=True)
        elif self.on_user:
            self.on_user(argv)
        return ""

    def fetch(self, url, sha256, dest):
        data = self.files[url]
        if hashlib.sha256(data).hexdigest() != sha256:
            raise apps.AppError("sha mismatch")
        dest.write_bytes(data)

    @contextlib.contextmanager
    def package_lock(self, **kwargs):
        self.commands.append(["lock"])
        try:
            yield
        finally:
            self.commands.append(["unlock"])

    def native_arch(self):
        return "amd64"

    def deb_identity(self, deb):
        return f"{Path(deb).name.split('_')[0]}:amd64"

    def package_status(self, key):
        name, _, arch = key.partition(":")
        return "installed" if name in self.installed and arch == "amd64" else None

    def stop_processes(self, roots, **kwargs):
        self.commands.append(["stop", *map(str, roots)])
        return 0

    def checkout_head(self, checkout):
        try:
            return (checkout / ".git" / "HEAD").read_text().strip()
        except OSError:
            return None

    def dpkg_version(self, package):
        return self.installed.get(package)

    def installed_packages(self):
        """name:arch to version, as dpkg-query reports them."""
        names = {name: "1" for name in self.base} | self.installed
        return {f"{name}:amd64": version for name, version in names.items()}

    def apt(self, *args):
        self.commands.append(["apt-get", *args])
        return ""

    def simulate(self, *args):
        self.commands.append(["apt-get", "-s", *args])
        plan = self.plans.get(args[0], {})
        if args[0] == "install" and not plan:
            plan = {"install": ["viewer"]}
        return {
            key: {f"{name}:amd64" for name in plan.get(key, ())}
            for key in ("install", "upgrade", "remove")
        }

    def autoremovable(self):
        return {f"{name}:amd64" for name in self.removable}


@pytest.fixture
def host(tmp_path, monkeypatch):
    for name in ("APPS", "APPLICATIONS", "ICONS", "APPARMOR", "PROFILES"):
        monkeypatch.setattr(apps, name, tmp_path / name.lower())
    monkeypatch.setattr(apps, "BIN", tmp_path / "apps" / "bin")
    monkeypatch.setattr(apps, "HOME", tmp_path / "home")
    monkeypatch.setattr(apps, "loaded_profiles", lambda: set())
    (tmp_path / "home").mkdir()
    return tmp_path


def make_installer(tmp_path, recipes, files):
    system = FakeSystem(tmp_path / "owned", files)
    installer = apps.Installer(
        system=system,
        recipes=recipes,
        state_path=tmp_path / "apps.json",
        packages_path=tmp_path / "packages",
        log=lambda line: None,
    )
    return installer, system


def binary_recipe(data: bytes, **changes) -> catalog.Recipe:
    sha = hashlib.sha256(data).hexdigest()
    source = {
        "format": "binary",
        "x86_64": {"url": "https://example.com/tool-1.2.3", "sha256": sha},
    }
    return catalog.parse("tool", recipe_data(source=source, **changes))


def test_a_binary_lands_in_opt_behind_a_wrapper(host):
    recipe = binary_recipe(b"program", env={"TOOL_NO_UPDATE": "1"})
    installer, _ = make_installer(
        host, {"tool": recipe}, {"https://example.com/tool-1.2.3": b"program"}
    )
    assert installer.install(["tool"]) == ["tool"]
    program = host / "apps" / "tool" / "1.2.3" / "tool"
    assert program.read_bytes() == b"program"
    wrapper = (host / "apps" / "bin" / "tool").read_text()
    assert f"exec {program}" in wrapper and "TOOL_NO_UPDATE" in wrapper
    record = json.loads((host / "apps.json").read_text())["apps"]["tool"]
    assert record["version"] == "1.2.3"
    assert record["binary_sha256"] == hashlib.sha256(b"program").hexdigest()
    assert (host / "applications" / "romper-tool.desktop").is_file()
    # Installed already: nothing to do.
    assert installer.install(["tool"]) == []


def test_a_download_with_another_hash_installs_nothing(host):
    recipe = binary_recipe(b"program")
    installer, _ = make_installer(
        host, {"tool": recipe}, {"https://example.com/tool-1.2.3": b"tampered"}
    )
    with pytest.raises(apps.AppError):
        installer.install(["tool"])
    assert not (host / "apps" / "bin" / "tool").exists()
    # Refused before any change, so romper records nothing.
    assert not (host / "apps.json").exists()


def test_update_moves_to_the_new_pin_and_drops_the_old_version(host):
    old = binary_recipe(b"one")
    files = {"https://example.com/tool-1.2.3": b"one"}
    installer, _ = make_installer(host, {"tool": old}, files)
    installer.install(["tool"])
    new_data = recipe_data(
        version="1.2.4",
        source={
            "format": "binary",
            "x86_64": {
                "url": "https://example.com/tool-1.2.4",
                "sha256": hashlib.sha256(b"two").hexdigest(),
            },
        },
    )
    installer.recipes = {"tool": catalog.parse("tool", new_data)}
    installer.system.files["https://example.com/tool-1.2.4"] = b"two"
    assert installer.install(["tool"]) == []
    assert installer.install(["tool"], update=True) == ["tool"]
    assert not (host / "apps" / "tool" / "1.2.3").exists()
    assert (host / "apps" / "tool" / "1.2.4" / "tool").read_bytes() == b"two"


def test_a_recorded_app_that_went_missing_is_installed_again(host):
    recipe = binary_recipe(b"program")
    installer, _ = make_installer(
        host, {"tool": recipe}, {"https://example.com/tool-1.2.3": b"program"}
    )
    installer.install(["tool"])
    (host / "apps" / "bin" / "tool").unlink()
    assert installer.install(["tool"]) == ["tool"]


def tar_bytes(member: str, data: bytes) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        info = tarfile.TarInfo(member)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def test_a_tar_installs_only_its_named_member(host):
    archive = tar_bytes("tool-x86_64", b"program")
    source = {
        "format": "tar",
        "member": "tool-x86_64",
        "x86_64": {
            "url": "https://example.com/tool-1.2.3.tar.gz",
            "sha256": hashlib.sha256(archive).hexdigest(),
            "binary_sha256": hashlib.sha256(b"program").hexdigest(),
        },
    }
    recipe = catalog.parse("tool", recipe_data(source=source))
    installer, _ = make_installer(
        host, {"tool": recipe}, {"https://example.com/tool-1.2.3.tar.gz": archive}
    )
    installer.install(["tool"])
    assert (host / "apps" / "tool" / "1.2.3" / "tool").read_bytes() == b"program"


@pytest.mark.parametrize("unsafe", [False, True])
def test_a_bundle_keeps_companion_files_and_rejects_paths_outside_it(host, unsafe):
    buffer = io.BytesIO()
    launcher = b"program"
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        files = {"release/tool": launcher, "release/runtime": b"runtime"}
        if unsafe:
            files["../escape"] = b"unsafe"
        for name, contents in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            member.mode = 0o755
            tar.addfile(member, io.BytesIO(contents))
    archive = buffer.getvalue()
    url = "https://example.com/tool-1.2.3.tar.gz"
    digest = hashlib.sha256(launcher).hexdigest()
    source = {
        "format": "tar",
        "member": "release/tool",
        "bundle": True,
        "x86_64": {
            "url": url,
            "sha256": hashlib.sha256(archive).hexdigest(),
            "binary_sha256": digest,
        },
    }
    recipe = catalog.parse("tool", recipe_data(source=source))
    installer, system = make_installer(host, {"tool": recipe}, {url: archive})
    if unsafe:
        with pytest.raises(apps.AppError):
            installer.install(["tool"])
        assert installer.state() == {}
        return
    assert installer.install(["tool"]) == ["tool"]
    binary = apps.binary_path(recipe)
    assert binary.with_name("runtime").read_bytes() == b"runtime"
    row = apps.check(recipe, installer.state()["tool"], verify=True, system=system)
    assert (row["status"], row["binary_sha256"]) == ("ok", digest)
    assert str(binary) in (apps.BIN / "tool").read_text()


def test_a_broken_bundle_fails_the_check_and_is_reinstalled(host):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, contents in {
            "release/tool": b"program",
            "release/runtime": b"runtime",
        }.items():
            member = tarfile.TarInfo(name)
            member.size = len(contents)
            member.mode = 0o755
            tar.addfile(member, io.BytesIO(contents))
    archive = buffer.getvalue()
    url = "https://example.com/tool-1.2.3.tar.gz"
    source = {
        "format": "tar",
        "member": "release/tool",
        "bundle": True,
        "x86_64": {
            "url": url,
            "sha256": hashlib.sha256(archive).hexdigest(),
            "binary_sha256": hashlib.sha256(b"program").hexdigest(),
        },
    }
    recipe = catalog.parse("tool", recipe_data(source=source))
    installer, system = make_installer(host, {"tool": recipe}, {url: archive})
    assert installer.install(["tool"]) == ["tool"]
    companion = apps.binary_path(recipe).with_name("runtime")
    companion.unlink()

    record = installer.state()["tool"]
    assert installer.present(recipe, record) is False
    assert apps.check(recipe, record, verify=True, system=system)["status"] != "ok"
    assert installer.install(["tool"]) == ["tool"]
    assert companion.read_bytes() == b"runtime"


def deb_recipe(binary: Path, data: bytes, deb: bytes) -> catalog.Recipe:
    return catalog.parse(
        "viewer",
        {
            "name": "Viewer",
            "kind": "gui",
            "version": "2.0-1",
            "launch": ["viewer"],
            "window": "Viewer",
            "icon": "viewer",
            "source": {
                "format": "deb",
                "package": "viewer",
                "binary": str(binary),
                "defaults": {"file": "/etc/default/viewer", "text": "repo=false\n"},
                "x86_64": {
                    "url": "https://example.com/viewer_2.0-1.deb",
                    "sha256": hashlib.sha256(deb).hexdigest(),
                    "binary_sha256": hashlib.sha256(data).hexdigest(),
                },
            },
            "sandbox": {"apparmor": "viewer"},
        },
    )


def test_a_deb_records_its_package_and_what_apt_added(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    defaults = host / "default-viewer"
    source = dataclasses.replace(recipe.source, defaults_file=str(defaults))
    recipe = dataclasses.replace(recipe, source=source)
    installer, system = make_installer(
        host, {"viewer": recipe}, {"https://example.com/viewer_2.0-1.deb": b"deb"}
    )

    def apt(*args):
        system.commands.append(["apt-get", *args])
        if args[0] == "install":
            system.installed |= {"viewer": "2.0-1", "libviewer": "2.0"}
        if args[0] == "purge":
            for key in args[3:]:
                system.installed.pop(key.split(":")[0], None)
        return ""

    system.installed = {}
    system.apt = apt
    installer.install(["viewer"])
    doc = json.loads((host / "apps.json").read_text())
    assert doc["apps"]["viewer"]["package"] == "viewer"
    assert doc["packages"] == ["libviewer:amd64", "viewer:amd64"]
    assert (host / "packages").read_text() == "viewer\n"
    assert defaults.read_text() == "repo=false\n"
    assert str(defaults) in (host / "owned").read_text()
    install = next(c for c in system.commands if c[:2] == ["apt-get", "install"])
    assert "--no-install-recommends" in install and "--no-remove" in install
    assert ["apt-get", "-s", "install"] == next(
        c for c in system.commands if c[:2] == ["apt-get", "-s"]
    )[:3]

    system.removable = {"libviewer", "libunrelated"}
    installer.remove("viewer")
    purges = [c for c in system.commands if c[:2] == ["apt-get", "purge"]]
    assert purges[0][-1] == "viewer:amd64"
    assert purges[1][-1] == "libviewer:amd64"
    assert "libunrelated:amd64" not in purges[1]
    assert not defaults.exists()
    assert (host / "packages").read_text() == ""
    doc = json.loads((host / "apps.json").read_text())
    assert doc == {"apps": {}, "packages": []}


def test_an_install_that_would_upgrade_another_package_changes_nothing(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    installer, system = make_installer(
        host, {"viewer": recipe}, {"https://example.com/viewer_2.0-1.deb": b"deb"}
    )
    system.plans["install"] = {"install": ["viewer"], "upgrade": ["libnss3"]}
    with pytest.raises(apps.AppError, match="upgrade libnss3"):
        installer.install(["viewer"])
    assert not [c for c in system.commands if c[:2] == ["apt-get", "install"]]


def test_a_removal_that_would_take_another_package_changes_nothing(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    installer, system = make_installer(host, {"viewer": recipe}, {})
    apps.write_state(
        {"viewer": {"format": "deb", "package": "viewer", "version": "2.0-1"}},
        host / "apps.json",
    )
    system.installed = {"viewer": "2.0-1"}
    system.plans["purge"] = {"remove": ["viewer", "someone-elses-tool"]}
    with pytest.raises(apps.AppError, match="remove someone-elses-tool"):
        installer.remove("viewer")
    assert not [c for c in system.commands if c[:2] == ["apt-get", "purge"]]
    assert "viewer" in apps.read_state(host / "apps.json")


def test_a_package_romper_did_not_install_stops_everything(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    installer, system = make_installer(host, {"viewer": recipe}, {})
    system.installed = {"viewer": "1.0"}
    with pytest.raises(apps.AppError, match="the viewer package"):
        installer.install(["viewer"])
    assert system.commands == []


def test_a_script_install_is_checked_against_its_commit(host):
    commit = "c" * 40
    script = b"#!/bin/sh\n"
    source = {
        "format": "script",
        "commit": commit,
        "checkout": "~/.tool/src",
        "binary": "~/.tool/src/bin/tool",
        "args": ["--commit", commit],
        "x86_64": {
            "url": "https://example.com/install.sh",
            "sha256": hashlib.sha256(script).hexdigest(),
        },
    }
    recipe = catalog.parse("tool", recipe_data(source=source))
    installer, system = make_installer(
        host, {"tool": recipe}, {"https://example.com/install.sh": script}
    )

    def run_script(argv, head=commit):
        checkout = host / "home" / ".tool" / "src"
        (checkout / ".git").mkdir(parents=True, exist_ok=True)
        (checkout / ".git" / "HEAD").write_text(head + "\n")
        (checkout / "bin").mkdir(exist_ok=True)
        (checkout / "bin" / "tool").write_text("#!/bin/sh\n")

    system.on_user = run_script
    installer.install(["tool"])
    ran = next(c for c in system.commands if c[0] == "as-user")
    assert ran[1] == "bash" and ran[-2:] == ["--commit", commit]
    assert "/.tool/src/bin/tool" in (host / "apps" / "bin" / "tool").read_text()

    installer.remove("tool")
    system.on_user = lambda argv: run_script(argv, head="d" * 40)
    with pytest.raises(apps.AppError, match="not the pinned"):
        installer.install(["tool"])


def test_an_app_installs_after_the_app_it_requires():
    recipes = catalog.load(ROOT / "catalog")
    installer = apps.Installer(system=apps.System(), recipes=recipes)
    order = [recipe.id for recipe in installer.resolve(["hermes-desktop", "chrome"])]
    assert order == ["hermes", "hermes-desktop", "chrome"]


def test_an_app_another_needs_cannot_be_removed(host):
    recipes = catalog.load(ROOT / "catalog")
    installer, _ = make_installer(host, recipes, {})
    apps.write_state(
        {"hermes": {"format": "script"}, "hermes-desktop": {"format": "build"}},
        host / "apps.json",
    )
    with pytest.raises(apps.AppError, match="Hermes Desktop"):
        installer.remove("hermes")


def test_a_root_file_romper_did_not_create_is_not_replaced(host):
    installer, _ = make_installer(host, {}, {})
    target = host / "default-chrome"
    target.write_text("someone's\n")
    with pytest.raises(apps.AppError, match="did not create"):
        installer.put(target, "mine\n", 0o644)
    assert target.read_text() == "someone's\n"


def test_an_extra_file_gets_its_mode_group_link_and_profile(host):
    archive = tar_bytes("tool-x86_64", b"program")
    helper = tar_bytes("helper-x86_64", b"helper")
    data = recipe_data(
        source={
            "format": "tar",
            "member": "tool-x86_64",
            "x86_64": {
                "url": "https://example.com/tool-1.2.3.tar.gz",
                "sha256": hashlib.sha256(archive).hexdigest(),
                "binary_sha256": hashlib.sha256(b"program").hexdigest(),
            },
        },
        extra=[
            {
                "path": "resources/helper",
                "member": "helper-x86_64",
                "mode": "0750",
                "group": "romper",
                "link": "helper",
                "apparmor": "romper-tool-helper",
                "x86_64": {
                    "url": "https://example.com/helper-1.2.3.tar.gz",
                    "sha256": hashlib.sha256(helper).hexdigest(),
                    "binary_sha256": hashlib.sha256(b"helper").hexdigest(),
                },
            }
        ],
    )
    recipe = catalog.parse("tool", data)
    files = {
        "https://example.com/tool-1.2.3.tar.gz": archive,
        "https://example.com/helper-1.2.3.tar.gz": helper,
    }
    installer, system = make_installer(host, {"tool": recipe}, files)
    (host / "profiles").mkdir()
    (host / "profiles" / "romper-tool-helper").write_text(
        "profile romper-tool-helper {}\n"
    )
    installer.install(["tool"])
    placed = host / "apps" / "tool" / "1.2.3" / "resources" / "helper"
    assert placed.read_bytes() == b"helper"
    assert oct(placed.stat().st_mode & 0o777) == "0o750"
    assert ["chown", "root:romper", str(placed)] in system.commands
    assert (host / "apps" / "bin" / "helper").resolve() == placed.resolve()
    profile = host / "apparmor" / "romper-tool-helper"
    assert profile.is_file() and str(profile) in (host / "owned").read_text()
    assert ["apparmor_parser", "-r", "-W", str(profile)] in system.commands

    system.ok = lambda argv: system.commands.append(list(argv)) or True
    installer.remove("tool")
    assert not (host / "apps" / "bin" / "helper").exists()
    assert not profile.exists()
    assert ["apparmor_parser", "-R", str(profile)] in system.commands


# -- checks -------------------------------------------------------------------


def test_desktop_sign_in_state_from_json_and_sqlite(tmp_path):
    home = tmp_path
    recipes = catalog.load(ROOT / "catalog")
    assert apps.signin_state(recipes["chrome"], home) == "not needed"
    config_dir = home / ".config" / "Claude"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text('{"locale": "en"}')
    assert apps.signin_state(recipes["claude-desktop"], home) == "needs sign-in"
    (config_dir / "config.json").write_text('{"oauth:tokenCache": "abc"}')
    assert apps.signin_state(recipes["claude-desktop"], home) == "signed in"

    state = home / ".config" / "Cursor" / "User" / "globalStorage"
    state.mkdir(parents=True)
    with sqlite3.connect(state / "state.vscdb") as db:
        db.execute("CREATE TABLE ItemTable (key TEXT, value BLOB)")
    assert apps.signin_state(recipes["cursor"], home) == "needs sign-in"
    with sqlite3.connect(state / "state.vscdb") as db:
        db.execute("INSERT INTO ItemTable VALUES ('cursorAuth/accessToken', 'x')")
    assert apps.signin_state(recipes["cursor"], home) == "signed in"


def _signin_row(agent, home, monkeypatch, runner):
    monkeypatch.setattr(apps, "HOME", home)
    recipes = catalog.load(ROOT / "catalog")
    recipe = recipes.get(agent)
    if recipe is None:
        recipe = catalog.parse(agent, recipe_data(command=agent))
    system = apps.System(runner=runner)
    return apps.check(recipe, {"version": recipe.version}, verify=False, system=system)


def _write_credentials(home, filename, content):
    path = home / filename
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(content))


def _probe_reply(status, output, error):
    def runner(argv, *, stdout, stderr, **_):
        stdout.write(output.encode())
        stderr.write(error.encode())
        return subprocess.CompletedProcess(argv, status)

    return runner


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize(
    ("agent", "filename"),
    [
        ("claude-code", ".claude/.credentials.json"),
        ("codex", ".codex/auth.json"),
        ("grok", ".grok/auth.json"),
        ("hermes", ".hermes/auth.json"),
        ("opencode", ".local/share/opencode/auth.json"),
    ],
)
def test_signin_checks_saved_token_expiry(
    tmp_path, monkeypatch, agent, filename, expired
):
    seconds = 946684800 if expired else 4070908800
    timestamp = "2000-01-01T00:00:00Z" if expired else "2099-01-01T00:00:00Z"
    claims = base64.urlsafe_b64encode(json.dumps({"exp": seconds}).encode()).decode()
    credential = "synthetic-login-token"
    credentials = {
        "claude-code": {
            "claudeAiOauth": {"accessToken": credential, "expiresAt": seconds * 1000}
        },
        "codex": {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": f"e30.{claims}.signature"},
        },
        "grok": {"account": {"key": credential, "expires_at": timestamp}},
        "hermes": {
            "providers": {"nous": {"access_token": credential, "expires_at": timestamp}}
        },
        "opencode": {
            "provider": {
                "type": "oauth",
                "access": credential,
                "expires": seconds * 1000,
            }
        },
    }
    _write_credentials(tmp_path, filename, credentials[agent])

    reply = _probe_reply(0, '{"loggedIn":true}', "Logged in using ChatGPT")
    row = _signin_row(agent, tmp_path, monkeypatch, reply)
    assert row["signin"] == ("needs sign-in" if expired else "signed in")
    assert credential not in json.dumps(row)


@pytest.mark.parametrize(
    "filename", [".hermes/nous_auth.json", ".hermes/shared/nous_auth.json"]
)
def test_signin_checks_read_every_hermes_login_file(tmp_path, monkeypatch, filename):
    _write_credentials(
        tmp_path,
        filename,
        {
            "providers": {
                "nous": {
                    "access_token": "synthetic-login-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            }
        },
    )
    reply = _probe_reply(0, "", "")
    assert _signin_row("hermes", tmp_path, monkeypatch, reply)["signin"] == "signed in"


def test_signin_checks_report_an_unrecognized_hermes_login_as_unknown(
    tmp_path, monkeypatch
):
    _write_credentials(
        tmp_path, ".hermes/nous_auth.json", {"token": "synthetic-login-token"}
    )
    reply = _probe_reply(0, "", "")
    assert _signin_row("hermes", tmp_path, monkeypatch, reply)["signin"] == "unknown"


def test_signin_checks_keep_reading_hermes_files_after_a_refused_one(
    tmp_path, monkeypatch
):
    _write_credentials(
        tmp_path,
        ".hermes/shared/nous_auth.json",
        {
            "providers": {
                "nous": {
                    "access_token": "synthetic-login-token",
                    "expires_at": "2099-01-01T00:00:00Z",
                }
            }
        },
    )
    (tmp_path / ".hermes" / "auth.json").symlink_to(
        tmp_path / ".hermes" / "shared" / "nous_auth.json"
    )
    reply = _probe_reply(0, "", "")
    assert _signin_row("hermes", tmp_path, monkeypatch, reply)["signin"] == "signed in"


def test_signin_checks_report_a_hermes_skeleton_file_as_needs_sign_in(
    tmp_path, monkeypatch
):
    _write_credentials(tmp_path, ".hermes/auth.json", {"providers": {}})
    reply = _probe_reply(0, "", "")
    assert (
        _signin_row("hermes", tmp_path, monkeypatch, reply)["signin"] == "needs sign-in"
    )


@pytest.mark.parametrize(
    ("agent", "status", "stdout", "stderr"),
    [
        ("agy", 1, "", "authentication required"),
        (
            "agy",
            124,
            '{"status":"ERROR"}',
            "Authentication required. Run agy to sign in.",
        ),
        ("claude-code", 1, '{"loggedIn":false}', ""),
        ("codex", 1, "", "Not logged in"),
        ("cursor-agent", 0, '{"status":"unauthenticated"}', ""),
        ("grok", 0, "", ""),
        ("hermes", 0, "", ""),
        ("opencode", 0, "", ""),
    ],
)
def test_signin_checks_report_logged_out(
    tmp_path, monkeypatch, agent, status, stdout, stderr
):
    reply = _probe_reply(status, stdout, stderr)
    assert _signin_row(agent, tmp_path, monkeypatch, reply)["signin"] == "needs sign-in"


@pytest.mark.parametrize("agent", ["agy", "claude-code", "codex", "cursor-agent"])
def test_signin_checks_report_an_unavailable_probe(tmp_path, monkeypatch, agent):
    def runner(argv, **kwargs):
        raise subprocess.TimeoutExpired(
            argv, kwargs["timeout"], output="synthetic-login-token"
        )

    row = _signin_row(agent, tmp_path, monkeypatch, runner)
    assert row["signin"] == "unknown"
    assert "synthetic-login-token" not in json.dumps(row)


@pytest.mark.parametrize(
    ("agent", "response", "expected"),
    [
        (
            "agy",
            {
                "status": "SUCCESS",
                "command": {
                    "name": "usage",
                    "data": {"groups": [{"buckets": [{"remaining_fraction": 0.5}]}]},
                },
            },
            "signed in",
        ),
        (
            "cursor-agent",
            {"status": "authenticated", "userInfo": {"email": "you@example.com"}},
            "signed in",
        ),
        (
            "cursor-agent",
            {
                "status": "authenticated",
                "message": "Logged in (unable to fetch user details)",
            },
            "unknown",
        ),
    ],
)
def test_signin_checks_classify_status_without_exposing_account_info(
    tmp_path, monkeypatch, agent, response, expected
):
    reply = _probe_reply(0, json.dumps(response), "")
    row = _signin_row(agent, tmp_path, monkeypatch, reply)
    assert row["signin"] == expected
    assert "you@example.com" not in json.dumps(row)


def test_signin_checks_do_not_follow_credential_directory_symlinks(
    tmp_path, monkeypatch
):
    home = tmp_path / "desktop-home"
    home.mkdir()
    _write_credentials(
        tmp_path,
        "private-dir/auth.json",
        {"account": {"key": "synthetic-key", "expires_at": "2099-01-01T00:00:00Z"}},
    )
    (home / ".grok").symlink_to(tmp_path / "private-dir")
    assert _signin_row("grok", home, monkeypatch, None)["signin"] == "unknown"


def test_signin_checks_bound_the_probe_output(tmp_path, monkeypatch):
    reply = _probe_reply(0, " " * 65536 + '{"loggedIn":true}', "")
    assert (
        _signin_row("claude-code", tmp_path, monkeypatch, reply)["signin"] == "unknown"
    )


def test_a_checkout_head_is_shown_only_when_it_is_a_commit(monkeypatch):
    outputs = iter(["e" * 40 + "\n", "secret-token-from-a-planted-ref\n"])
    seen = []

    def runner(argv, **kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(apps.os, "geteuid", lambda: 0)
    system = apps.System(runner=runner)
    assert system.checkout_head(Path("/home/romper/src")) == "e" * 40
    assert system.checkout_head(Path("/home/romper/src")) is None
    # Root reads it as the romper user, never itself.
    assert seen[0][:3] == ["runuser", "-u", "romper"]


def test_expected_lines_cover_only_installed_apps():
    recipes = catalog.load(ROOT / "catalog")
    lines = apps.expected_lines(recipes, {"chatgpt": {}, "codex": {}})
    assert lines == [
        "apparmor-file /etc/apparmor.d/chatgpt",
        "apparmor-profile chatgpt",
        "keyring /usr/share/keyrings/chatgpt-archive-keyring.gpg",
    ]


def test_config_lists_the_apps_setup_installs():
    data = tomllib.loads((ROOT / "config" / "romper.example.toml").read_text())
    assert config.parse(data).env()["ROMPER_APPS"] == "all"
    data = copy.deepcopy(data) | {"apps": {"install": ["chrome", "codex"]}}
    assert config.parse(data).env()["ROMPER_APPS"] == "chrome codex"
    with pytest.raises(config.ConfigError, match="apps.install"):
        config.parse(data | {"apps": {"install": ["Chrome!"]}})


def build_recipes() -> dict:
    recipes = catalog.load(ROOT / "catalog")
    return {"hermes": recipes["hermes"], "hermes-desktop": recipes["hermes-desktop"]}


def build_tree(output: Path, program: bytes) -> None:
    output.mkdir(parents=True, exist_ok=True)
    (output / "Hermes").write_bytes(program)
    (output / "chrome-sandbox").write_bytes(b"helper")
    (output / "resources").mkdir(exist_ok=True)
    (output / "resources" / "app.asar").write_bytes(b"app")


def fake_build(system, output: Path, program: bytes, extra=None):
    """The build makes the tree; tar packs it, as the romper user would."""

    def as_user(argv, *, quiet=False, stdout=None):
        system.commands.append(["as-user", *argv])
        if argv[:3] == ["hermes", "desktop", "--build-only"]:
            build_tree(output, program)
            if extra:
                extra(output)
        elif argv[0] == "tar":
            with tarfile.open(fileobj=stdout, mode="w|") as tar:
                tar.add(output, arcname=".")
        return ""

    system.as_user = as_user


def test_a_build_is_copied_where_only_root_can_change_it(host):
    recipes = build_recipes()
    installer, system = make_installer(host, recipes, {})
    apps.write_state({"hermes": {"format": "script"}}, host / "apps.json")
    electron = b"electron"
    recipes["hermes-desktop"] = dataclasses.replace(
        recipes["hermes-desktop"],
        source=dataclasses.replace(
            recipes["hermes-desktop"].source,
            download=catalog.Download(None, None, hashlib.sha256(electron).hexdigest()),
        ),
    )
    output = host / "home" / ".hermes/hermes-agent/apps/desktop/release/linux-unpacked"
    fake_build(system, output, electron)
    (host / "profiles").mkdir()
    (host / "profiles" / "romper-hermes-desktop").write_text("profile x {}\n")
    record = installer._install_build(recipes["hermes-desktop"], host, None)
    folder = host / "apps" / "hermes-desktop" / "0.22.2"
    assert record["binary"] == str(folder / "Hermes")
    assert (folder / "resources" / "app.asar").read_bytes() == b"app"
    assert not (folder / "chrome-sandbox").exists()
    assert [
        "chown",
        "-R",
        "-h",
        "-P",
        "root:root",
        str(folder) + ".new",
    ] in system.commands
    assert (host / "apparmor" / "romper-hermes-desktop").is_file()


def test_a_build_that_links_outside_itself_is_refused(host):
    recipes = build_recipes()
    installer, system = make_installer(host, recipes, {})
    electron = b"electron"
    recipes["hermes-desktop"] = dataclasses.replace(
        recipes["hermes-desktop"],
        source=dataclasses.replace(
            recipes["hermes-desktop"].source,
            download=catalog.Download(None, None, hashlib.sha256(electron).hexdigest()),
        ),
    )
    output = host / "home" / ".hermes/hermes-agent/apps/desktop/release/linux-unpacked"
    fake_build(
        system,
        output,
        electron,
        extra=lambda out: (out / "secrets").symlink_to("/etc"),
    )
    with pytest.raises(apps.AppError, match="could not be copied"):
        installer._install_build(recipes["hermes-desktop"], host, None)
    assert not (host / "apps" / "hermes-desktop").exists() or not any(
        (host / "apps" / "hermes-desktop").iterdir()
    )


def test_an_interrupted_install_stays_romper_s_to_retry(host):
    commit = "c" * 40
    script = b"#!/bin/sh\n"
    source = {
        "format": "script",
        "commit": commit,
        "checkout": "~/.tool/src",
        "binary": "~/.tool/src/bin/tool",
        "x86_64": {
            "url": "https://example.com/install.sh",
            "sha256": hashlib.sha256(script).hexdigest(),
        },
    }
    recipe = catalog.parse("tool", recipe_data(source=source))
    installer, system = make_installer(
        host, {"tool": recipe}, {"https://example.com/install.sh": script}
    )
    checkout = host / "home" / ".tool" / "src"

    def half(argv):
        (checkout / ".git").mkdir(parents=True, exist_ok=True)
        (checkout / ".git" / "HEAD").write_text(commit + "\n")

    system.on_user = half
    with pytest.raises(apps.AppError, match="did not install"):
        installer.install(["tool"])
    record = json.loads((host / "apps.json").read_text())["apps"]["tool"]
    assert record["pending"] and record["checkout"] == str(checkout)
    row = apps.check(recipe, record, verify=False, system=system)
    assert row["status"].startswith("install did not finish")

    def whole(argv):
        half(argv)
        (checkout / "bin").mkdir(exist_ok=True)
        (checkout / "bin" / "tool").write_text("#!/bin/sh\n")

    system.on_user = whole
    assert installer.install(["tool"]) == ["tool"]
    record = json.loads((host / "apps.json").read_text())["apps"]["tool"]
    assert "pending" not in record and record["commit"] == commit


def test_a_keyring_the_vendor_package_would_add_must_not_exist_yet(host, monkeypatch):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    keyring = host / "viewer.gpg"
    keyring.write_bytes(b"someone else's key")
    recipe = dataclasses.replace(recipe, adds_keyrings=(str(keyring),))
    installer, system = make_installer(host, {"viewer": recipe}, {})
    with pytest.raises(apps.AppError, match="viewer.gpg"):
        installer.install(["viewer"])
    assert system.commands == []


def test_app_changes_wait_for_no_one_and_share_setup_s_lock(tmp_path, monkeypatch):
    lock = tmp_path / "romper.lock"
    monkeypatch.delenv(apps.LOCK_FD, raising=False)
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(apps.AppError, match="another romper"), apps.host_lock(lock):
            pass
        # setup's nested apps install inherits the descriptor it locked.
        monkeypatch.setenv(apps.LOCK_FD, str(held.fileno()))
        with apps.host_lock(lock):
            pass
    monkeypatch.delenv(apps.LOCK_FD)
    with apps.host_lock(lock):
        pass


def test_another_architecture_of_an_owned_package_is_not_romper_s(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    installer, _system = make_installer(host, {"viewer": recipe}, {})
    installer.set_owned_packages({"libshared:amd64"})
    plan = {"install": set(), "upgrade": {"libshared:i386"}, "remove": set()}
    with pytest.raises(apps.AppError, match="upgrade libshared:i386"):
        installer.check_apt_plan(plan, {"viewer:amd64"}, "installing Viewer")


def test_a_change_apt_did_not_plan_is_reported(host):
    installer, _ = make_installer(host, {}, {})
    before = {"viewer:amd64": "2.0", "libnss3:amd64": "3.98"}
    after = {"viewer:amd64": "2.1", "libnss3:amd64": "3.99"}
    with pytest.raises(apps.AppError, match="libnss3:amd64"):
        installer.check_changes(before, after, {"viewer:amd64"}, "updating Viewer")


def test_packages_apt_added_before_failing_stay_romper_s(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    source = dataclasses.replace(recipe.source, defaults_file=str(host / "dflt"))
    recipe = dataclasses.replace(recipe, source=source)
    installer, system = make_installer(
        host, {"viewer": recipe}, {"https://example.com/viewer_2.0-1.deb": b"deb"}
    )

    def apt(*args):
        system.installed |= {"libviewer": "2.0"}
        raise apps.AppError("dpkg failed configuring viewer")

    system.apt = apt
    with pytest.raises(apps.AppError, match="dpkg failed"):
        installer.install(["viewer"])
    assert installer.owned_packages() == {"libviewer:amd64"}
    assert apps.read_state(host / "apps.json")["viewer"]["pending"]


def test_an_unreadable_apparmor_inventory_stops_the_install(host, monkeypatch):
    recipes = catalog.load(ROOT / "catalog")
    installer, system = make_installer(host, {"chatgpt": recipes["chatgpt"]}, {})
    monkeypatch.setattr(apps, "loaded_profiles", lambda: None)
    with pytest.raises(apps.AppError, match="cannot read the loaded AppArmor"):
        installer.install(["chatgpt"])
    assert system.commands == []


def test_profiles_matter_only_to_apps_that_add_them(host, monkeypatch):
    recipes = catalog.load(ROOT / "catalog")
    monkeypatch.setattr(apps, "loaded_profiles", lambda: None)
    installer, _ = make_installer(host, {"codex": recipes["codex"]}, {})
    installer.preflight([recipes["codex"]])
    system = apps.System()
    assert apps.sandbox_state(recipes["chrome"], system) == (
        "apparmor chrome: unknown (run as root)"
    )


def test_removing_an_app_stops_only_its_own_running_programs(tmp_path, monkeypatch):
    proc = tmp_path / "proc"
    programs = {
        "101": "/usr/lib/chatgpt/ChatGPT (deleted)",
        "102": "/usr/lib/chatgpt/resources/codex",
        "103": "/usr/lib/chatgpt-other/tool",
        "104": "/usr/bin/bash",
    }
    for pid, exe in programs.items():
        (proc / pid).mkdir(parents=True)
        (proc / pid / "exe").symlink_to(exe)
    monkeypatch.setattr(apps.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(apps.os, "getuid", lambda: (proc / "101").stat().st_uid)
    opened, closed, sent = [], [], []
    monkeypatch.setattr(apps.os, "close", closed.append)

    def pidfd_open(pid):
        opened.append(pid)
        return 1000 + pid

    stopped = apps.System().stop_processes(
        [Path("/usr/lib/chatgpt")],
        proc=proc,
        pidfd_open=pidfd_open,
        send=lambda handle, number: sent.append((handle, number)),
        exited=lambda handles, seconds: set(handles),
    )
    assert stopped == 2
    # Every process is pinned before it is checked, and signalled by pidfd.
    assert sorted(opened) == [101, 102, 103, 104]
    assert sorted(sent) == [(1101, apps.signal.SIGTERM), (1102, apps.signal.SIGTERM)]
    assert sorted(closed) == [1101, 1102, 1103, 1104]


def test_a_purge_that_leaves_the_package_keeps_the_record(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    installer, system = make_installer(host, {"viewer": recipe}, {})
    apps.write_state(
        {
            "viewer": {
                "format": "deb",
                "package": "viewer",
                "package_key": "viewer:amd64",
                "version": "2.0-1",
                "pending": True,
            }
        },
        host / "apps.json",
    )
    system.installed = {"viewer": "2.0-1"}
    with pytest.raises(apps.AppError, match="still installed"):
        installer.remove("viewer")
    assert "viewer" in apps.read_state(host / "apps.json")
    assert ["lock"] in system.commands and ["unlock"] in system.commands


def test_apt_runs_only_while_romper_holds_dpkg_s_frontend_lock(tmp_path):
    lock = tmp_path / "lock-frontend"
    ran = []

    def runner(argv, **kwargs):
        ran.append((argv, kwargs.get("env", {}).get("DPKG_FRONTEND_LOCKED")))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    system = apps.System(runner=runner)
    system.apt_updated = True
    with pytest.raises(apps.AppError, match="inside package_lock"):
        system.apt("install", "x")
    with system.package_lock(paths=(lock, tmp_path / "lists-lock")):
        system.apt("install", "x")
    assert ran == [(["apt-get", "-o", "Debug::NoLocking=true", "install", "x"], "1")]
    # Record locks belong to a process: another one must hold it.
    hold = (
        "import fcntl, sys, time\n"
        "f = open(sys.argv[1], 'w')\n"
        "fcntl.lockf(f, fcntl.LOCK_EX)\n"
        "print('held', flush=True)\n"
        "time.sleep(30)\n"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", hold, str(lock)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with (
            pytest.raises(apps.AppError, match="another package manager"),
            system.package_lock(paths=(tmp_path / "frontend", lock), wait=0),
        ):
            pass
    finally:
        holder.kill()
        holder.wait()


def test_a_retry_after_the_package_got_installed_finishes_the_install(host):
    binary = host / "viewer-bin"
    binary.write_bytes(b"viewer")
    recipe = deb_recipe(binary, b"viewer", b"deb")
    source = dataclasses.replace(recipe.source, defaults_file=str(host / "dflt"))
    recipe = dataclasses.replace(recipe, source=source)
    installer, system = make_installer(
        host, {"viewer": recipe}, {"https://example.com/viewer_2.0-1.deb": b"deb"}
    )
    apps.write_state(
        {
            "viewer": {
                "format": "deb",
                "package": "viewer",
                "package_key": "viewer:amd64",
                "version": "2.0-1",
                "pending": True,
            }
        },
        host / "apps.json",
    )
    # Interrupted after dpkg installed it: apt now plans nothing.
    system.installed = {"viewer": "2.0-1"}
    system.plans["install"] = {"install": []}
    assert installer.install(["viewer"]) == ["viewer"]
    record = apps.read_state(host / "apps.json")["viewer"]
    assert "pending" not in record and record["package_key"] == "viewer:amd64"

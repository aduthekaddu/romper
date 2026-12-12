import hashlib
import io
import json
import shlex
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from romper import config
from romper.cli import main
from romper.provision import cloudflare, host, services, ssh, tailscale

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE = ROOT / "config" / "romper.example.toml"


def settings(**desktop) -> dict:
    data = {
        "access": {
            "hostname": "romper.example.com",
            "zone": "example.com",
            "email": "You@Example.com",
        },
        "desktop": desktop,
    }
    return data


def done(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# Settings


def test_example_config_loads_with_defaults():
    loaded = config.load(EXAMPLE)
    assert loaded.agent_root is False
    assert (loaded.max_width, loaded.max_height) == (3840, 2160)
    assert (loaded.stream_port, loaded.tunnel_metrics_port) == (8780, 8781)


def test_email_is_lowercased_and_agent_root_read():
    loaded = config.parse(settings(agent_root=True))
    assert loaded.email == "you@example.com"
    assert loaded.env()["ROMPER_AGENT_ROOT"] == "true"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"access": {"hostname": "romper.other.org"}}, "inside access.zone"),
        ({"access": {"email": "not-an-email"}}, "access.email"),
        ({"desktop": {"agent_root": "yes"}}, "true or false"),
        ({"desktop": {"max_width": 3841}}, "even"),
        ({"desktop": {"max_height": 9000}}, "768 to 4320"),
        ({"ports": {"stream": 8781}}, "must differ"),
    ],
)
def test_bad_settings_are_rejected(change, message):
    data = settings()
    for section, values in change.items():
        data.setdefault(section, {}).update(values)
    with pytest.raises(config.ConfigError, match=message):
        config.parse(data)


def test_missing_settings_file_says_what_to_copy(tmp_path):
    with pytest.raises(config.ConfigError, match="romper.example.toml"):
        config.load(tmp_path / "romper.toml")


def test_node_env_prints_shell_safe_values(capsys):
    assert main(["node", "env", "--config", str(EXAMPLE)]) == 0
    lines = capsys.readouterr().out.splitlines()
    values = dict(line.split("=", 1) for line in lines)
    assert values["ROMPER_MAX_WIDTH"] == "3840"
    assert values["ROMPER_HOSTNAME"] == "romper.example.com"
    assert all(shlex.split(v) for v in values.values())


# SSH from the Mac


@pytest.mark.parametrize("bad", ["-oProxyCommand=x", "user@host;rm", "a b", ""])
def test_ssh_destinations_cannot_smuggle_options(bad):
    with pytest.raises(ssh.RemoteError):
        ssh.Remote(bad)


def test_remote_commands_are_quoted_for_the_remote_shell():
    argv = ssh.Remote("ubuntu@host").argv(["echo", "a b;c"], tty=True)
    assert argv[:2] == ["ssh", "-t"]
    assert "ServerAliveInterval=30" in argv and "BatchMode=yes" in argv
    assert argv[-2:] == ["ubuntu@host", "echo 'a b;c'"]


def test_bundle_holds_wheel_remote_folder_and_settings(tmp_path):
    wheel = tmp_path / "romper-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    remote = tmp_path / "remote"
    shutil.copytree(ROOT / "remote", remote)
    (remote / "stream" / "__pycache__").mkdir(exist_ok=True)
    (remote / "stream" / "__pycache__" / "web.pyc").write_bytes(b"")
    data = ssh.bundle(remote, {wheel.name: wheel, "romper.toml": EXAMPLE})
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        names = tar.getnames()
        owners = {(m.uid, m.gid) for m in tar.getmembers()}
    assert wheel.name in names
    assert "romper.toml" in names
    assert "remote/install.sh" in names
    assert "remote/install.d/40-firewall.sh" in names
    assert not [n for n in names if "__pycache__" in n]
    assert owners == {(0, 0)}


class FakeSsh:
    def __init__(self, install_exit=0):
        self.commands = []
        self.install_exit = install_exit

    def __call__(self, argv, **kwargs):
        command = argv[-1]
        self.commands.append(command)
        if command.startswith("mktemp"):
            return done(stdout=b"/tmp/romper-setup.AbCd1234\n")
        if "install.sh" in command:
            return done(self.install_exit)
        return done()


def test_install_stages_runs_the_installer_with_sudo_and_cleans_up(monkeypatch):
    fake = FakeSsh(install_exit=5)
    remote = ssh.Remote("ubuntu@host", runner=fake)

    def build(repo, out, runner=None):
        wheel = out / "romper-0.1.0-py3-none-any.whl"
        wheel.write_bytes(b"wheel")
        return wheel

    monkeypatch.setattr(ssh, "build_wheel", build)
    assert ssh.install(remote, ROOT, EXAMPLE, tty=False) == 5
    stage = "/tmp/romper-setup.AbCd1234"
    assert fake.commands[0] == "true"
    assert f"tar -x --no-same-owner -C {stage}" in fake.commands
    assert f"sudo bash {stage}/remote/install.sh {stage}" in fake.commands
    assert fake.commands[-1] == f"rm -rf -- {stage}"


def fake_wheel(repo, out, runner=None):
    wheel = out / "romper-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"wheel")
    return wheel


def bundled_names(monkeypatch, cloudflare: bool) -> tuple[list, list]:
    sent = []
    original = ssh.bundle

    def bundle(remote_dir, files=None):
        sent.append(sorted(files or {}))
        return original(remote_dir, files)

    monkeypatch.setattr(ssh, "build_wheel", fake_wheel)
    monkeypatch.setattr(ssh, "bundle", bundle)
    fake = FakeSsh()
    remote = ssh.Remote("ubuntu@host", runner=fake)
    assert ssh.uninstall(remote, ROOT, cloudflare=cloudflare, tty=False) == 0
    return sent[0], fake.commands


def test_uninstall_sends_the_remote_folder_only(monkeypatch):
    sent, commands = bundled_names(monkeypatch, cloudflare=False)
    stage = "/tmp/romper-setup.AbCd1234"
    assert sent == []
    assert f"sudo bash {stage}/remote/uninstall.sh {stage}" in commands


def test_uninstall_cloudflare_also_sends_the_wheel_that_deletes(monkeypatch):
    sent, commands = bundled_names(monkeypatch, cloudflare=True)
    stage = "/tmp/romper-setup.AbCd1234"
    assert sent == ["romper-0.1.0-py3-none-any.whl"]
    assert f"sudo bash {stage}/remote/uninstall.sh {stage} --cloudflare" in commands


def test_cloudflare_delete_needs_no_settings_file(monkeypatch, tmp_path, capsys):
    deleted = []
    monkeypatch.setattr(host, "secret", lambda name, label: "token")
    monkeypatch.setattr(host, "read_json", lambda path: {"created": {}})
    monkeypatch.setattr(
        cloudflare, "delete_created", lambda api, state: deleted.append(state) or []
    )
    missing = tmp_path / "romper.toml"
    assert main(["node", "cloudflare", "--delete", "--config", str(missing)]) == 0
    assert deleted == [{"created": {}}]
    assert "Deleted from Cloudflare: nothing" in capsys.readouterr().out


def test_an_unexpected_staging_path_is_refused():
    def runner(argv, **kwargs):
        return done(stdout=b"/home/ubuntu\n")

    with pytest.raises(ssh.RemoteError, match="staging folder"):
        ssh.stage(ssh.Remote("ubuntu@host", runner=runner), b"", "setup")


# Secrets on the host


def test_a_secret_is_asked_once_and_stored_owner_only(tmp_path):
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return " token-value \n"

    first = host.secret(
        "name", "Label", directory=tmp_path, ask=ask, interactive=lambda: True
    )
    second = host.secret("name", "Label", directory=tmp_path, ask=ask)
    assert first == second == "token-value"
    assert len(asked) == 1
    assert oct((tmp_path / "name").stat().st_mode & 0o777) == "0o600"


def test_a_missing_secret_without_a_terminal_fails_with_the_fix(tmp_path):
    with pytest.raises(host.HostError, match="from a terminal"):
        host.secret("name", "Label", directory=tmp_path, interactive=lambda: False)


def test_ownership_records_use_exact_lines_and_preserve_other_entries(tmp_path):
    ledger = tmp_path / "state" / "owned"
    path = tmp_path / "keyring"
    assert not host.owned(path, ledger=ledger)
    host.own(Path(f"{path}.other"), ledger=ledger)
    assert not host.owned(path, ledger=ledger)
    with ledger.open("a") as handle:
        handle.write("nft inet romper\n")
    host.own(path, ledger=ledger)
    host.own(path, ledger=ledger)
    assert host.owned(path, ledger=ledger)
    assert ledger.read_text().splitlines() == [
        f"{path}.other",
        "nft inet romper",
        str(path),
    ]


# Tailscale


PINS = tailscale.Pins("1.0.0", "0" * 64)


def tailscale_runner(status: dict, calls: list):
    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == "curl":
            Path(argv[2]).write_bytes(b"apt key")
        if argv[:2] == ["tailscale", "status"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(status), "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    return run


def test_a_running_tailscale_is_reused_without_tailscale_up(tmp_path):
    calls = []
    status = {"BackendState": "Running", "Self": {"DNSName": "node.tail.ts.net."}}
    state = tailscale.ensure(
        PINS,
        ask_key=lambda: pytest.fail("no auth key needed"),
        runner=tailscale_runner(status, calls),
        which=lambda name: "/usr/bin/tailscale",
        state_path=tmp_path / "tailscale.json",
    )
    assert state == {"installed_by_romper": False, "tailnet_host": "node.tail.ts.net"}
    assert calls == [["tailscale", "status", "--json"]]


def test_a_logged_out_tailscale_is_left_for_the_owner(tmp_path):
    calls = []
    with pytest.raises(tailscale.TailscaleError, match="log in yourself"):
        tailscale.ensure(
            PINS,
            ask_key=lambda: "",
            runner=tailscale_runner({"BackendState": "NeedsLogin"}, calls),
            which=lambda name: "/usr/bin/tailscale",
            state_path=tmp_path / "tailscale.json",
        )
    assert all("up" not in argv for argv in calls)


@pytest.fixture
def tailscale_files(tmp_path, monkeypatch):
    keyring = tmp_path / "keyrings" / "tailscale.gpg"
    source = tmp_path / "sources" / "tailscale.list"
    keyring.parent.mkdir()
    source.parent.mkdir()
    monkeypatch.setattr(tailscale, "KEYRING", keyring)
    monkeypatch.setattr(tailscale, "SOURCE", source)
    monkeypatch.setattr(host, "OWNED", tmp_path / "state" / "owned")
    monkeypatch.setattr(host, "SECRETS", tmp_path / "secrets")
    return keyring, source


@pytest.mark.parametrize("existing", ["keyring", "source"])
def test_tailscale_refuses_unrecorded_apt_files_before_download(
    tailscale_files, existing
):
    keyring, source = tailscale_files
    path = keyring if existing == "keyring" else source
    path.write_bytes(b"keep")
    calls = []
    with pytest.raises(tailscale.TailscaleError, match="did not create"):
        tailscale.install(
            tailscale_runner({}, calls),
            PINS,
            lambda: pytest.fail("no auth key needed"),
        )
    assert calls == []
    assert path.read_bytes() == b"keep"
    assert list(keyring.parent.iterdir()) == ([keyring] if path == keyring else [])
    assert list(source.parent.iterdir()) == ([source] if path == source else [])
    assert not host.OWNED.exists()


@pytest.mark.parametrize("existing", [False, True])
def test_tailscale_hash_mismatch_removes_only_the_temporary_key(
    tailscale_files, existing
):
    keyring, source = tailscale_files
    if existing:
        keyring.write_bytes(b"keep")
        host.own(keyring)
    calls = []
    with pytest.raises(tailscale.TailscaleError, match="pinned sha256"):
        tailscale.install(
            tailscale_runner({}, calls),
            PINS,
            lambda: pytest.fail("no auth key needed"),
        )
    download = next(argv for argv in calls if argv[0] == "curl")
    assert Path(download[2]) != keyring
    assert not Path(download[2]).exists()
    assert list(keyring.parent.iterdir()) == ([keyring] if existing else [])
    if existing:
        assert keyring.read_bytes() == b"keep"
        assert host.OWNED.read_text() == f"{keyring}\n"
    else:
        assert not host.OWNED.exists()
    assert not source.exists()
    assert list(source.parent.iterdir()) == []
    assert all(argv[0] == "curl" for argv in calls)


@pytest.mark.parametrize("existing", [False, True])
def test_tailscale_install_writes_and_records_apt_files(tailscale_files, existing):
    keyring, source = tailscale_files
    if existing:
        for path in tailscale_files:
            path.write_bytes(b"old")
            path.with_suffix(".old").hardlink_to(path)
            host.own(path)
    pins = tailscale.Pins(PINS.version, hashlib.sha256(b"apt key").hexdigest())
    calls = []
    asked = []
    status = {"BackendState": "Running", "Self": {"DNSName": "node.tail.ts.net."}}
    state = tailscale.ensure(
        pins,
        ask_key=lambda: asked.append(True) or "key",
        runner=tailscale_runner(status, calls),
        which=lambda name: None,
        state_path=keyring.parent.parent / "tailscale.json",
    )
    assert state == {"installed_by_romper": True, "tailnet_host": "node.tail.ts.net"}
    assert keyring.read_bytes() == b"apt key"
    assert source.read_text() == (
        f"deb [signed-by={keyring}] {tailscale.REPO} noble main\n"
    )
    assert host.OWNED.read_text().splitlines() == [str(keyring), str(source)]
    for path in tailscale_files:
        assert path.stat().st_mode & 0o777 == 0o644
        expected = {path}
        if existing:
            old = path.with_suffix(".old")
            assert old.read_bytes() == b"old"
            expected.add(old)
        assert set(path.parent.iterdir()) == expected
    assert asked == [True]
    assert ["apt-get", "update", "-qq"] in calls
    assert [
        "apt-get",
        "install",
        "-y",
        "-qq",
        "--no-install-recommends",
        f"tailscale={pins.version}",
    ] in calls
    assert ["systemctl", "enable", "--now", "tailscaled.service"] in calls
    assert [
        "tailscale",
        "up",
        f"--auth-key=file:{host.SECRETS / 'tailscale-auth-key'}",
    ] in calls


# Starting the services


class FakeSystem:
    """systemctl, runuser checks that pass after ready_after tries, and one
    xfce4-panel, pid 600, whose environment in proc names panel_display, or
    cannot be read when panel_display is None."""

    def __init__(self, tmp, ready_after=0, panel_display=":77"):
        self.calls = []
        self.ready_after = ready_after
        self.checks = 0
        self.proc = tmp / "proc"
        (self.proc / "600").mkdir(parents=True)
        stat = "600 (xfce4-panel) S 1 600 600 0 -1 0 0 0\n"
        (self.proc / "600" / "stat").write_text(stat)
        if panel_display is None:
            (self.proc / "600" / "environ").mkdir()
        else:
            environ = f"DISPLAY={panel_display}\0DBUS_SESSION_BUS_ADDRESS=bus\0"
            (self.proc / "600" / "environ").write_text(environ)

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        if argv[0] == "runuser":
            self.checks += 1
            return done(0 if self.checks > self.ready_after else 1)
        if argv[0] == "pgrep":
            return done(0, "600\n", "")
        return done()

    def services(self, **kwargs):
        return services.Services(
            ENV, runner=self, sleep=lambda s: None, proc=self.proc, **kwargs
        )


ENV = {"ROMPER_STREAM_PORT": "8780", "ROMPER_TUNNEL_METRICS_PORT": "8781"}


def systemctl_calls(fake):
    return [
        argv[1:]
        for argv in fake.calls
        if argv[0] == "systemctl" and argv[1] != "is-active"
    ]


def test_start_brings_up_the_firewall_before_the_stream_and_tunnel(tmp_path):
    token = tmp_path / "tunnel-token"
    token.write_text("t")
    fake = FakeSystem(tmp_path)
    started = fake.services().start(token)
    assert started[-1] == services.TUNNEL
    assert systemctl_calls(fake) == [
        ["enable", "--now", services.FIREWALL, services.DESKTOP],
        ["enable", "--now", services.STREAM],
        ["enable", "--now", services.TUNNEL],
    ]
    checks = [argv for argv in fake.calls if argv[0] == "runuser"]
    assert all(argv[:4] == ["runuser", "-u", "romper", "--"] for argv in checks)


def test_start_without_a_tunnel_token_leaves_the_tunnel_off(tmp_path):
    fake = FakeSystem(tmp_path)
    fake.services().start(tmp_path / "none")
    assert ["enable", "--now", services.TUNNEL] not in systemctl_calls(fake)


def test_start_times_out_with_the_journal_to_read(tmp_path):
    clock = iter(range(0, 1000, 10))
    fake = FakeSystem(tmp_path, ready_after=10_000)
    group = fake.services(clock=lambda: next(clock))
    with pytest.raises(services.ServiceError, match="journalctl -u romper-desktop"):
        group.start(tmp_path / "none")


def test_a_panel_on_another_display_does_not_make_the_desktop_ready(tmp_path):
    clock = iter(range(0, 1000, 10))
    group = FakeSystem(tmp_path, panel_display=":78").services(
        clock=lambda: next(clock)
    )
    with pytest.raises(services.ServiceError, match="waiting for the Xfce desktop"):
        group.start(tmp_path / "none")


def test_a_panel_whose_display_cannot_be_read_is_a_setup_error(tmp_path):
    clock = iter(range(0, 1000, 10))
    group = FakeSystem(tmp_path, panel_display=None).services(clock=lambda: next(clock))
    with pytest.raises(services.ServiceError, match="whether :77 has a panel"):
        group.start(tmp_path / "none")


def test_env_file_values_are_unquoted(tmp_path):
    env = tmp_path / "romper.env"
    env.write_text("ROMPER_HOSTNAME=romper.example.com\nROMPER_DISPLAY=':77'\n")
    assert services.read_env(env) == {
        "ROMPER_HOSTNAME": "romper.example.com",
        "ROMPER_DISPLAY": ":77",
    }


@pytest.mark.parametrize("command", ["start", "stop"])
def test_start_and_stop_explain_when_sudo_cannot_run(monkeypatch, capsys, command):
    def no_sudo(file, argv):
        raise FileNotFoundError(2, "No such file or directory", file)

    monkeypatch.setattr(services.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(services.os, "execvp", no_sudo)
    assert main([command]) == 1
    assert "needs root, and sudo did not run" in capsys.readouterr().err


def test_mcp_defaults_are_exported_for_host_units():
    loaded = config.parse(settings())
    assert loaded.mcp_port == 8782
    assert loaded.mcp_https_port == 8443
    assert loaded.env()["ROMPER_MCP_PORT"] == "8782"
    assert loaded.env()["ROMPER_MCP_HTTPS_PORT"] == "8443"
    assert loaded.web_port == 8783
    assert loaded.env()["ROMPER_WEB_PORT"] == "8783"


@pytest.mark.parametrize(
    "ports",
    [
        {"mcp": 8780},
        {"mcp": 8781},
        {"mcp_https": 8782},
        {"mcp": True},
        {"mcp_https": 443},
        {"web": 8780},
        {"web": 8781},
        {"web": 8782},
        {"web": 8443},
        {"web": True},
        {"web": 443},
    ],
)
def test_mcp_ports_reject_collisions_and_invalid_ports(ports):
    data = settings()
    data["ports"] = ports
    with pytest.raises(config.ConfigError):
        config.parse(data)


def test_custom_web_port_is_exported_for_host_units():
    data = settings()
    data["ports"] = {"web": 9000}
    loaded = config.parse(data)
    assert loaded.web_port == 9000
    assert loaded.env()["ROMPER_WEB_PORT"] == "9000"

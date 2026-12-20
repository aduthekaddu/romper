import shutil
import socket
import subprocess
from pathlib import Path

import pytest

LIB = Path(__file__).resolve().parent.parent / "remote" / "lib.sh"

# Stand-ins for id, getent, useradd and stat: an account exists when its marker
# file does. useradd acts as on Ubuntu: uid 999 with --system and 1500 without,
# its own group unless -N or usergroups-enab-no (login.defs USERGROUPS_ENAB no),
# shell /bin/sh unless --shell, and a home folder, under $T/root, only with
# --create-home.
STUBS = """
id() {
  if [[ $1 == -u ]]; then
    if [[ -e $T/passwd-$2 ]]; then cut -d: -f3 "$T/passwd-$2"; else echo 1500; fi
  elif [[ $1 == -nG ]]; then
    [[ -e $T/exists-$2 ]] || return 1
    cat "$T/groups-$2" 2>/dev/null || echo "$2"
  else [[ -e $T/exists-$1 ]]; fi
}
getent() { [[ $1 == passwd && -e $T/passwd-$2 ]] && cat "$T/passwd-$2" || return 2; }
useradd() {
  local name=${*: -1} uid=1500 user_group=yes shell=/bin/sh comment=
  local home=/home/$name create= primary= gid= others=
  [[ ! -e $T/usergroups-enab-no ]] || user_group=
  while (($# > 1)); do
    case $1 in
      -r | --system) uid=999 ;;
      -U | --user-group) user_group=yes ;;
      -N | --no-user-group) user_group= ;;
      -d | --home-dir) home=$2; shift ;;
      -m | --create-home) create=yes ;;
      -M | --no-create-home) create= ;;
      -s | --shell) shell=$2; shift ;;
      -c | --comment) comment=$2; shift ;;
      -g | --gid) primary=$2; shift ;;
      --gid=*) primary=${1#*=} ;;
      -G | --groups) others=,$2; shift ;;
      --groups=*) others=,${1#*=} ;;
    esac
    shift
  done
  if [[ -n $primary ]]; then gid=$primary
  elif [[ -n $user_group ]]; then primary=$name gid=$uid
  else primary=users gid=100; fi
  touch "$T/exists-$name"
  echo "$name:x:$uid:$gid:$comment:$home:$shell" >"$T/passwd-$name"
  printf '%s\\n' "$primary${others//,/ }" >"$T/groups-$name"
  [[ -z $create ]] || mkdir -p "$T/root$home"
}
table_exists() { [[ -e $T/table ]]; }
systemctl() {
  [[ ! -e $T/systemd-down ]] || return 1
  if [[ $1 == daemon-reload ]]; then touch "$T/reloaded"; return; fi
  local key=$3 name=${4:-}
  if [[ $key == UnitPath ]]; then
    [[ ! -e $T/manager-paths-fail ]] || return 1
    if [[ -e $T/manager-paths ]]; then cat "$T/manager-paths"
    else printf '%s\\n' "$T/admin $T/runtime"; fi
  elif [[ $key == LoadState ]]; then cat "$T/load-$name" 2>/dev/null || echo not-found
  else cat "$T/fragment-$name" 2>/dev/null || true; fi
}
systemd-analyze() {
  [[ $* == '--system unit-paths' ]] || return 1
  [[ ! -e $T/compiled-paths-fail ]] || return 1
  if [[ -e $T/compiled-paths ]]; then cat "$T/compiled-paths"
  else printf '%s\\n' "$T/vendor"; fi
}
"""

# Treat the directories above the fixture as trusted system directories.
STAT = """
stat() {
  local path=${@: -1}
  if [[ $2 == '%u %a' && $path != "$T" && $T/ == "${path%/}/"* ]]; then
    echo "$EUID 755"
    return
  fi
  if [[ $2 == '%h' ]]; then
    command stat "$@"
    return
  fi
  python3 -c 'import os, pwd, sys
s = os.stat(sys.argv[2])
mode = format(s.st_mode & 0o777, "o")
if sys.argv[1] == "%u":
    print(s.st_uid)
elif sys.argv[1] == "%u %a":
    print(s.st_uid, mode)
else:
    print(pwd.getpwuid(s.st_uid).pw_name, mode)' "$2" "${@: -1}"
}
"""


def run(
    tmp_path: Path, script: str, *, deadline: float | None = None
) -> subprocess.CompletedProcess:
    """Run SCRIPT against the real lib.sh. `deadline` bounds the run itself,
    for a test whose subject is a helper's own bound: without one a helper
    that lost its bound would hang this test instead of failing it."""
    program = (
        f"set -euo pipefail\nsource {LIB}\nT={tmp_path}\n"
        f"ACCOUNTS={tmp_path}/accounts\nOPT={tmp_path}/opt\nLINK={tmp_path}/link\n"
        f"HOMES={tmp_path}/homes\nOPT_MARKER={tmp_path}/opt/marker\n"
        f"ETC={tmp_path}/etc\n"
        f"UNIT_DIR={tmp_path}/units\nSUDOERS={tmp_path}/sudoers\n"
        f"POLKIT={tmp_path}/polkit\nOWNED={tmp_path}/owned\nLOCK={tmp_path}/lock\n"
        f"PROFILE_D={tmp_path}/profile.d/romper-apps.sh\nAPPARMOR_DIR={tmp_path}/apparmor.d\n"
        f"{STUBS}\n{STAT}\n{script}"
    )
    return subprocess.run(
        ["bash", "-c", program],
        capture_output=True,
        text=True,
        check=False,
        timeout=deadline,
    )


def test_a_new_account_is_created_and_recorded(tmp_path):
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "exists-romper").exists()
    assert (tmp_path / "accounts").read_text() == "romper 1500\n"


def test_an_account_romper_did_not_create_stops_setup(tmp_path):
    (tmp_path / "exists-romper").touch()
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1
    assert "romper did not create it" in result.stderr
    assert not (tmp_path / "accounts").exists()


def test_romper_reuses_an_account_it_recorded(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1500\n")
    result = run(tmp_path, 'account romper "$T/home" --create-home && echo reused')
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "reused"


def test_a_recorded_name_with_another_uid_is_not_trusted(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1499\n")
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1


def test_a_home_folder_that_already_exists_is_never_adopted(tmp_path):
    (tmp_path / "home").mkdir()
    result = run(tmp_path, 'account romper "$T/home" --create-home')
    assert result.returncode == 1
    assert "will not reuse a home folder" in result.stderr
    assert not (tmp_path / "exists-romper").exists()


def test_a_home_others_can_write_to_stops_setup(tmp_path):
    home = tmp_path / "home"
    home.mkdir(mode=0o750)
    owner = home.owner()
    assert run(tmp_path, f'private_home {owner} "$T/home"').returncode == 0
    home.chmod(0o770)
    result = run(tmp_path, f'private_home {owner} "$T/home"')
    assert result.returncode == 1
    assert "only" in result.stderr


def test_preflight_passes_on_a_host_without_romper(tmp_path):
    result = run(tmp_path, "preflight && echo clear")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "clear"


@pytest.mark.parametrize("state", ["absent", "owned", "foreign"])
def test_template_ownership_queries_a_valid_instance(tmp_path, state):
    result = run(
        tmp_path,
        f"""
systemctl() {{
  local key=$3 name=${{4:-}}
  if [[ $key == UnitPath ]]; then echo "$T/admin $T/runtime"; return; fi
  [[ $name != *@.service ]] || return 1
  if [[ {state} == absent ]]; then
    echo not-found
  elif [[ $key == LoadState ]]; then
    echo loaded
  elif [[ {state} == owned ]]; then
    echo "$UNIT_DIR/romper-display@.service"
  else
    echo /usr/lib/systemd/system/romper-display@.service
  fi
}}
if [[ {state} == owned ]]; then
  mkdir -p "$UNIT_DIR"
  touch "$UNIT_DIR/romper-display@.service"
  own "$UNIT_DIR/romper-display@.service"
fi
if foreign_unit romper-display@.service; then echo foreign; else echo clear; fi
""",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == ("foreign" if state == "foreign" else "clear")


@pytest.mark.parametrize(
    "name,root,dropin,kind,owned_base,owned_directory",
    [
        (
            "romper-display@.service",
            "admin",
            "romper-display@.service.d",
            "empty",
            False,
            False,
        ),
        (
            "romper-display@.service",
            "runtime",
            f"romper-display@{78}.service.d",
            "snippet",
            False,
            False,
        ),
        (
            "romper-display-stream@.service",
            "vendor",
            f"romper-display-stream@{199}.service.d",
            "snippet",
            False,
            False,
        ),
        (
            "romper-display-stream@.service",
            "units",
            "romper-display-stream@.service.d",
            "snippet",
            False,
            False,
        ),
        (
            "romper-display@.service",
            "runtime",
            f"romper-display@{199}.service.d",
            "snippet",
            True,
            False,
        ),
        (
            "romper-display@.service",
            "admin",
            f"romper-display@{78}.service.d",
            "snippet",
            False,
            True,
        ),
        (
            "romper-display-stream@.service",
            "admin",
            f"romper-display-stream@{78}.service.d",
            "directory-link",
            False,
            True,
        ),
        (
            "romper-display@.service",
            "vendor",
            f"romper-display@{199}.service.d",
            "dangling-directory-link",
            False,
            False,
        ),
        (
            "romper-display@.service",
            "admin",
            f"romper-display@{78}.service.d",
            "snippet-link",
            False,
            True,
        ),
        (
            "romper-display-stream@.service",
            "runtime",
            "romper-display-.service.d",
            "snippet",
            False,
            False,
        ),
        (
            "romper-display@.service",
            "vendor",
            "romper-.service.d",
            "snippet",
            False,
            False,
        ),
    ],
)
def test_template_dropins_stop_setup_before_any_write(
    tmp_path, name, root, dropin, kind, owned_base, owned_directory
):
    directory = tmp_path / root / dropin
    directory.parent.mkdir(parents=True)
    ledger = ["unrelated-owned-path"]
    if kind.endswith("directory-link"):
        target = tmp_path / "foreign-target"
        if kind == "directory-link":
            target.mkdir()
            (target / "override.conf").write_text("[Service]\nUser=root\n")
        directory.symlink_to(target, target_is_directory=True)
    else:
        directory.mkdir()
        if kind == "snippet-link":
            snippet = directory / "override.conf"
            snippet.symlink_to(tmp_path / "absent.conf")
            ledger.append(str(snippet))
        elif kind == "snippet":
            (directory / "override.conf").write_text("[Service]\nUser=root\n")
    if owned_directory:
        ledger.append(str(directory))
    destination = tmp_path / "units" / name
    if owned_base:
        destination.parent.mkdir(exist_ok=True)
        destination.write_text("[Unit]\nDescription=existing owned template\n")
        ledger.append(str(destination))
        query = name.replace("@.", "@romper-ownership-check.")
        (tmp_path / f"load-{query}").write_text("loaded\n")
        (tmp_path / f"fragment-{query}").write_text(f"{destination}\n")
    source = tmp_path / "remote" / "units" / name
    source.parent.mkdir(parents=True)
    source.write_text("[Unit]\nDescription=replacement\n")
    owned = tmp_path / "owned"
    owned.write_text("\n".join(ledger) + "\n")
    before = {
        path: (path.readlink() if path.is_symlink() else path.read_bytes())
        for path in tmp_path.rglob("*")
        if path.is_symlink() or path.is_file()
    }
    results = [
        run(
            tmp_path,
            f"""
ROMPER_REMOTE="$T/remote"
put() {{ touch "$T/put-called"; mkdir -p "${{2%/*}}"; cp "$1" "$2"; }}
{action}
""",
        )
        for action in ("preflight", f"unit {name}")
    ]
    for result in results:
        assert result.returncode == 1, result.stdout + result.stderr
        assert name in result.stderr
        assert not (tmp_path / "put-called").exists()
        assert not (tmp_path / "reloaded").exists()
        assert {
            path: (path.readlink() if path.is_symlink() else path.read_bytes())
            for path in tmp_path.rglob("*")
            if path.is_symlink() or path.is_file()
        } == before


@pytest.mark.parametrize("owned_dropins", [False, True])
def test_template_install_accepts_clean_and_fully_owned_dropins(
    tmp_path, owned_dropins
):
    name = "romper-display-stream@.service"
    source = tmp_path / "remote" / "units" / name
    source.parent.mkdir(parents=True)
    source.write_text("[Unit]\nDescription=installed template\n")
    if owned_dropins:
        directory = tmp_path / "vendor" / f"romper-display-stream@{199}.service.d"
        directory.mkdir(parents=True)
        snippet = directory / "override.conf"
        snippet.write_text("[Service]\nEnvironment=OWNED=yes\n")
        (tmp_path / "owned").write_text(f"{directory}\n{snippet}\n")
    result = run(
        tmp_path,
        f"""
ROMPER_REMOTE="$T/remote"
put() {{ touch "$T/put-called"; mkdir -p "${{2%/*}}"; cp "$1" "$2"; }}
preflight
unit {name}
""",
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "units" / name).read_bytes() == source.read_bytes()
    assert (tmp_path / "put-called").exists()
    assert (tmp_path / "reloaded").exists()
    assert (
        str(tmp_path / "units" / name) in (tmp_path / "owned").read_text().splitlines()
    )


def test_unrelated_and_global_dropins_do_not_block_setup(tmp_path):
    for name in (
        "service.d",
        f"other-display@{78}.service.d",
        f"romper-display-other@{78}.service.d",
    ):
        directory = tmp_path / "admin" / name
        directory.mkdir(parents=True)
        (directory / "override.conf").write_text("[Service]\nEnvironment=POLICY=yes\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "discovery",
    ["manager-paths-fail", "compiled-paths-fail", "manager-paths", "compiled-paths"],
)
def test_template_path_discovery_failure_stops_setup(tmp_path, discovery):
    (tmp_path / discovery).touch()
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "romper-display@.service" in result.stderr


@pytest.mark.parametrize("listing", ["root", "snippets"])
def test_template_path_listing_failure_stops_setup(tmp_path, listing):
    directory = tmp_path / "admin" / f"romper-display@{78}.service.d"
    directory.mkdir(parents=True)
    (tmp_path / "owned").write_text(f"{directory}\n")
    find = (
        "find() { return 1; }"
        if listing == "root"
        else 'find() { [[ $1 == -H ]] || return 1; command find "$@"; }'
    )
    result = run(tmp_path, f"{find}; preflight")
    assert result.returncode == 1
    assert "romper-display@.service" in result.stderr


def test_preflight_refuses_a_home_folder_without_its_account(tmp_path):
    (tmp_path / "homes" / "romper").mkdir(parents=True)
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "will not reuse it" in result.stderr


def run_opt_step(tmp_path, name):
    source = (LIB.parent / name).read_text().split("\nlock_host\n", 1)[1]
    end = 'rm -f "$OPT_MARKER"' if name == "install.sh" else "found=$(unowned)"
    step = source[: source.index(end)].replace("/opt/romper", "$OPT")
    return run(tmp_path, 'install() { touch "$T/install-called"; }\n' + step)


@pytest.mark.parametrize("name", ["install.sh", "uninstall.sh"])
@pytest.mark.parametrize("mode", [0o775, 0o757])
def test_setup_refuses_a_writable_parent_even_with_a_marker(tmp_path, name, mode):
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "marker").write_text("romper\n")
    tmp_path.chmod(mode)

    result = run_opt_step(tmp_path, name)

    assert result.returncode == 1, result.stderr
    assert f"{tmp_path} is " in result.stderr
    assert not (tmp_path / "install-called").exists()


@pytest.mark.parametrize("child", ["bin", "share", "libexec", "tools"])
def test_install_refuses_a_link_before_creating_directories(tmp_path, child):
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "marker").write_text("romper\n")
    (opt / child).symlink_to(tmp_path / "elsewhere")

    result = run_opt_step(tmp_path, "install.sh")

    assert result.returncode == 1, result.stderr
    assert str(opt / child) in result.stderr
    assert not (tmp_path / "install-called").exists()


def test_preflight_rejects_a_foreign_root(tmp_path):
    result = run(
        tmp_path,
        """
stat() {
  if [[ $3 == / ]]; then echo "$((EUID + 1)) 755"
  else echo "$EUID 755"; fi
}
preflight
""",
    )
    assert result.returncode == 1
    assert "/ is " in result.stderr


def test_install_refuses_a_file_in_place_of_a_directory(tmp_path):
    opt = tmp_path / "opt"
    opt.mkdir()
    (opt / "marker").write_text("romper\n")
    (opt / "bin").touch()

    result = run_opt_step(tmp_path, "install.sh")

    assert result.returncode == 1, result.stderr
    assert str(opt / "bin") in result.stderr
    assert not (tmp_path / "install-called").exists()


def test_install_creates_directories_when_opt_is_absent(tmp_path):
    result = run_opt_step(tmp_path, "install.sh")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "install-called").exists()


def test_preflight_refuses_an_opt_folder_romper_did_not_install(tmp_path):
    (tmp_path / "opt").mkdir()
    assert run(tmp_path, "preflight").returncode == 1
    (tmp_path / "opt" / "marker").write_text("romper\n")
    assert run(tmp_path, "preflight").returncode == 0


def test_preflight_refuses_a_marker_that_is_a_link(tmp_path):
    (tmp_path / "opt").mkdir()
    (tmp_path / "elsewhere").write_text("romper\n")
    (tmp_path / "opt" / "marker").symlink_to(tmp_path / "elsewhere")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1


def test_preflight_refuses_a_command_that_is_not_romper_s_link(tmp_path):
    (tmp_path / "link").write_text("#!/bin/sh\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "not romper's link" in result.stderr


def test_preflight_checks_the_home_of_romper_s_own_account(tmp_path):
    (tmp_path / "exists-romper").touch()
    (tmp_path / "accounts").write_text("romper 1500\n")
    (tmp_path / "homes" / "romper").mkdir(parents=True, mode=0o770)
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "only romper may write" in result.stderr


def test_preflight_refuses_a_unit_romper_did_not_create(tmp_path):
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / "romper-stream.service").write_text("[Unit]\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "did not create them" in result.stderr
    assert "unit romper-stream.service" in result.stderr
    result = run(tmp_path, 'own "$UNIT_DIR/romper-stream.service" && preflight')
    assert result.returncode == 0, result.stderr


def test_preflight_refuses_a_firewall_table_romper_did_not_create(tmp_path):
    (tmp_path / "table").touch()
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "nftables table inet romper" in result.stderr
    assert run(tmp_path, 'own "$TABLE" && preflight').returncode == 0


def test_preflight_refuses_root_files_romper_did_not_create(tmp_path):
    (tmp_path / "sudoers").write_text("someone ALL=(ALL) ALL\n")
    assert run(tmp_path, "preflight").returncode == 1


@pytest.mark.parametrize(
    "name", ["profile.d/romper-apps.sh", "apparmor.d/romper-hermes-desktop"]
)
def test_preflight_refuses_app_files_romper_did_not_create(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir()
    path.write_text("someone else's\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert str(path) in result.stderr
    result = run(tmp_path, f'own "{path}" && preflight')
    assert result.returncode == 0, result.stderr


def test_preflight_ignores_other_apparmor_profiles(tmp_path):
    (tmp_path / "apparmor.d").mkdir()
    (tmp_path / "apparmor.d" / "chrome").write_text("profile chrome {}\n")
    assert run(tmp_path, "preflight").returncode == 0


@pytest.mark.parametrize(
    "name",
    [
        "romper-backup.service",
        "romper-backup.timer",
        "romper-restore-check.service",
        "romper-restore-check.timer",
    ],
)
def test_preflight_refuses_foreign_backup_units(tmp_path, name):
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / name).write_text("[Unit]\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert f"unit {name}" in result.stderr
    assert run(tmp_path, f'own "$UNIT_DIR/{name}" && preflight').returncode == 0


@pytest.mark.parametrize(
    "name",
    [
        "romper-web.service",
        "romper-usage.service",
        "romper-usage.timer",
        "romper-notify.service",
    ],
)
def test_preflight_refuses_foreign_usage_units(tmp_path, name):
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / name).write_text("[Unit]\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert f"unit {name}" in result.stderr
    assert run(tmp_path, f'own "$UNIT_DIR/{name}" && preflight').returncode == 0


def test_backup_dropin_directory_is_not_adopted_through_a_link(tmp_path):
    (tmp_path / "units").mkdir()
    (tmp_path / "foreign").mkdir()
    (tmp_path / "units" / "romper-backup.timer.d").symlink_to(tmp_path / "foreign")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "romper-backup.timer.d" in result.stderr
    assert (tmp_path / "foreign").is_dir()


def test_preflight_refuses_an_etc_folder_romper_did_not_create(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    unknown = etc / "other.conf"
    unknown.write_text("keep\n")
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert str(etc) in result.stderr
    assert "did not create" in result.stderr
    assert unknown.read_text() == "keep\n"
    assert not (tmp_path / "owned").exists()
    result = run(tmp_path, 'own "$ETC" && preflight')
    assert result.returncode == 0, result.stderr


def test_unowned_lists_an_unrecorded_etc_folder(tmp_path):
    (tmp_path / "etc").mkdir()
    result = run(tmp_path, "unowned")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{tmp_path}/etc\n"


@pytest.mark.parametrize("unknown", [None, "other.conf", "secrets/other-token"])
def test_etc_cleanup_removes_only_known_files(tmp_path, unknown):
    etc = tmp_path / "etc"
    (etc / "secrets").mkdir(parents=True)
    known = [
        "romper.toml",
        "romper.env",
        "nftables.nft",
        "cloudflare.json",
        "tailscale.json",
        "runs-serve.json",
        "runs-serve.lock",
        "secrets/cloudflare-api-token",
        "secrets/tunnel-token",
        "secrets/tailscale-auth-key",
        "secrets/runs-webhook.key",
    ]
    for name in known:
        (etc / name).write_text("romper\n")
    if unknown:
        (etc / unknown).write_text("keep\n")
    result = run(tmp_path, 'own other && own "$ETC" && cleanup_etc')
    assert result.returncode == 0, result.stderr
    assert all(not (etc / name).exists() for name in known)
    if unknown:
        assert (etc / unknown).read_text() == "keep\n"
        assert str(etc / unknown) in result.stdout
        assert (tmp_path / "owned").read_text() == f"other\n{etc}\n"
    else:
        assert not etc.exists()
        assert (tmp_path / "owned").read_text() == "other\n"


def test_own_and_forget_keep_one_line_per_thing(tmp_path):
    result = run(
        tmp_path,
        'own a && own b && own a && forget a && owned b && ! owned a && cat "$OWNED"',
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "b\n"


def test_preflight_refuses_a_unit_of_romper_s_name_loaded_from_elsewhere(tmp_path):
    (tmp_path / "load-romper-desktop.service").write_text("loaded\n")
    (tmp_path / "fragment-romper-desktop.service").write_text(
        "/run/systemd/system/romper-desktop.service\n"
    )
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "unit romper-desktop.service" in result.stderr


def test_romper_s_own_recorded_unit_is_not_foreign(tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    (units / "romper-desktop.service").write_text("[Unit]\n")
    (tmp_path / "load-romper-desktop.service").write_text("loaded\n")
    (tmp_path / "fragment-romper-desktop.service").write_text(
        f"{units}/romper-desktop.service\n"
    )
    result = run(tmp_path, 'own "$UNIT_DIR/romper-desktop.service" && preflight')
    assert result.returncode == 0, result.stderr


def test_unowned_lists_everything_romper_did_not_record(tmp_path):
    (tmp_path / "sudoers").write_text("romper ALL=(ALL) NOPASSWD: ALL\n")
    (tmp_path / "table").touch()
    (tmp_path / "load-romper-tunnel.service").write_text("masked\n")
    result = run(tmp_path, "unowned")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "unit romper-tunnel.service",
        f"{tmp_path}/sudoers",
        "nftables table inet romper",
    ]


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock is part of Linux")
def test_a_second_setup_or_uninstall_waits_for_none(tmp_path):
    script = 'lock_host && { ( lock_host ) 2>&1 || true; }; echo "first still holds it"'
    result = run(tmp_path, script)
    assert "another romper setup, uninstall or apps change is running" in result.stdout
    assert "first still holds it" in result.stdout


def test_a_systemd_that_does_not_answer_stops_setup(tmp_path):
    (tmp_path / "systemd-down").touch()
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "unit romper-firewall.service" in result.stderr


def test_a_loaded_unit_at_romper_s_path_without_a_record_is_foreign(tmp_path):
    (tmp_path / "load-romper-stream.service").write_text("loaded\n")
    (tmp_path / "fragment-romper-stream.service").write_text(
        f"{tmp_path}/units/romper-stream.service\n"
    )
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "unit romper-stream.service" in result.stderr


def test_a_unit_identical_to_romper_s_own_is_still_not_romper_s(tmp_path):
    shipped = tmp_path / "remote" / "units"
    shipped.mkdir(parents=True)
    (shipped / "romper-stream.service").write_text("[Unit]\nDescription=romper\n")
    (tmp_path / "units").mkdir()
    (tmp_path / "units" / "romper-stream.service").write_text(
        "[Unit]\nDescription=romper\n"
    )
    result = run(tmp_path, 'ROMPER_REMOTE="$T/remote"; preflight')
    assert result.returncode == 1
    assert "unit romper-stream.service" in result.stderr


def test_preflight_refuses_unowned_mcp_unit(tmp_path):
    (tmp_path / "load-romper-mcp.service").write_text("loaded\n")
    (tmp_path / "fragment-romper-mcp.service").write_text(
        "/etc/systemd/system/romper-mcp.service\n"
    )
    result = run(tmp_path, "preflight")
    assert result.returncode == 1
    assert "romper-mcp.service" in result.stderr


def test_a_download_that_answers_nothing_ends_with_a_deadline(tmp_path):
    """A download that connects and then answers nothing must end by itself.

    Setup is one program, run over ssh, with nothing above it to end a curl
    that waits: a fetch with no deadline leaves the whole run of setup stopped
    at this line, with no log line and no failure. A listener that accepts the
    connection and writes nothing is what that looks like with no network.
    """
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        result = run(
            tmp_path,
            f"FETCH_DEADLINE=2\nfetch http://127.0.0.1:{port}/script {'0' * 64} "
            '"$T/script"',
            deadline=30,
        )
    finally:
        listener.close()

    assert result.returncode == 1
    assert "longer than 2s" in result.stderr
    # Nothing was left at the destination, as with any download that failed.
    assert not (tmp_path / "script").exists()
    assert not list(tmp_path.glob("script.*"))

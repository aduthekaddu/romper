from pathlib import Path

import pytest

from romper import catalog
from romper.runs.launcher import CODEX_CODE_MODE_HOST

ROOT = Path(__file__).resolve().parent.parent
SHA = "a" * 64


def recipe_data(**changes) -> dict:
    data = {
        "name": "Tool",
        "kind": "cli",
        "version": "1.2.3",
        "command": "tool",
        "window": "Tool",
        "icon": "romper-tool",
        "source": {
            "format": "binary",
            "x86_64": {"url": "https://example.com/tool-1.2.3", "sha256": SHA},
        },
    }
    for key, value in changes.items():
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
    return data


# -- the real catalog ---------------------------------------------------------


def test_the_catalog_has_five_desktop_apps_and_seven_coding_clis():
    recipes = catalog.load(ROOT / "catalog")
    assert set(recipes) == {
        "chrome",
        "claude-desktop",
        "chatgpt",
        "cursor",
        "hermes-desktop",
        "claude-code",
        "codex",
        "opencode",
        "grok",
        "hermes",
        "agy",
        "cursor-agent",
    }
    assert [r.kind for r in recipes.values()].count("gui") == 5


@pytest.mark.parametrize("path", sorted((ROOT / "catalog").glob("*.toml")), ids=str)
def test_each_download_is_pinned_to_its_version(path):
    recipe = catalog.load_file(path)
    download = recipe.source.download
    if recipe.source.format == "build":
        assert download.url is None and download.binary_sha256
        return
    assert download.url.startswith("https://")
    assert "latest" not in download.url
    pin = recipe.source.commit or recipe.version.split("-")[0]
    assert pin in download.url


def test_every_deb_turns_its_vendor_apt_source_off():
    for recipe in catalog.load(ROOT / "catalog").values():
        if recipe.source.format == "deb":
            assert recipe.source.defaults_file or recipe.source.debconf, recipe.id


def test_every_desktop_app_names_what_keeps_its_sandbox_on():
    for recipe in catalog.load(ROOT / "catalog").values():
        if recipe.gui:
            assert recipe.apparmor or recipe.setuid_helper, recipe.id


def test_romper_ships_each_apparmor_profile_a_build_uses():
    for recipe in catalog.load(ROOT / "catalog").values():
        if recipe.source.format == "build":
            profile = ROOT / "remote" / "apparmor" / recipe.apparmor
            assert profile.is_file()
            assert f"profile {recipe.apparmor} /opt/romper/apps/{recipe.id}/" in (
                profile.read_text()
            )


def test_codex_pins_the_code_mode_host_beside_its_binary():
    """The Codex an agent runs commands through needs a second executable,
    which it looks for next to its own binary, so the catalog installs it from
    the same pinned release under the name the binary looks for.

    It is run by the run account, which holds no supplementary group at all,
    so everyone may run it; nothing on romper's PATH has to reach it and it
    creates no user namespace, so it needs neither a link nor a profile.
    """
    recipe = catalog.load(ROOT / "catalog")["codex"]
    extras = {extra.path: extra for extra in recipe.extras}
    assert CODEX_CODE_MODE_HOST in extras, sorted(extras)
    host = extras[CODEX_CODE_MODE_HOST]
    assert host.member == f"{CODEX_CODE_MODE_HOST}-x86_64-unknown-linux-musl"
    release = recipe.source.download.url.rsplit("/", 1)[0]
    assert host.download.url == f"{release}/{host.member}.tar.gz"
    assert host.mode == 0o755 and host.group == "root"
    assert host.link is None and host.apparmor is None


def test_every_romper_icon_exists():
    for recipe in catalog.load(ROOT / "catalog").values():
        if recipe.icon.startswith("romper-"):
            assert (ROOT / "remote/desktop/dock/icons" / f"{recipe.icon}.svg").is_file()


# -- validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"kind": "daemon"}, "kind"),
        ({"version": "1 2"}, "version"),
        ({"command": None}, "command is required"),
        ({"window": "(unclosed"}, "window"),
        ({"source": {"format": "binary"}}, "x86_64 is missing"),
        (
            {
                "source": {
                    "format": "binary",
                    "x86_64": {"url": "http://x/y", "sha256": SHA},
                }
            },
            "https",
        ),
        (
            {
                "source": {
                    "format": "binary",
                    "x86_64": {"url": "https://x/y", "sha256": "abc"},
                }
            },
            "sha256",
        ),
        (
            {
                "source": {
                    "format": "tar",
                    "member": "../evil",
                    "x86_64": {
                        "url": "https://x/y",
                        "sha256": SHA,
                        "binary_sha256": SHA,
                    },
                }
            },
            "member",
        ),
        ({"source": {"format": "rpm"}}, "format"),
        ({"env": {"lower": "1"}}, "env"),
        ({"requires": "missing"}, None),
    ],
)
def test_invalid_recipes_are_refused(changes, message):
    if message is None:
        recipe = catalog.parse("tool", recipe_data(**changes))
        assert recipe.requires == "missing"
        return
    with pytest.raises(catalog.CatalogError, match=message):
        catalog.parse("tool", recipe_data(**changes))


def test_a_deb_needs_the_hash_of_its_binary():
    data = recipe_data(
        kind="gui",
        command=None,
        launch=["tool"],
        source={
            "format": "deb",
            "package": "tool",
            "binary": "/usr/bin/tool",
            "x86_64": {"url": "https://x/tool_1.2.3.deb", "sha256": SHA},
        },
    )
    with pytest.raises(catalog.CatalogError, match="binary_sha256"):
        catalog.parse("tool", data)


def test_a_defaults_file_must_live_in_etc_default():
    data = recipe_data(
        kind="gui",
        command=None,
        launch=["tool"],
        source={
            "format": "deb",
            "package": "tool",
            "binary": "/usr/bin/tool",
            "defaults": {"file": "/etc/sudoers.d/tool", "text": "x"},
            "x86_64": {"url": "https://x/t.deb", "sha256": SHA, "binary_sha256": SHA},
        },
    )
    with pytest.raises(catalog.CatalogError, match="/etc/default/"):
        catalog.parse("tool", data)


def test_a_build_needs_romper_s_apparmor_profile():
    data = recipe_data(
        kind="gui",
        command=None,
        requires="tool",
        source={
            "format": "build",
            "build": ["tool", "build"],
            "output": "~/out",
            "binary": "app",
            "x86_64": {"binary_sha256": SHA},
        },
    )
    with pytest.raises(catalog.CatalogError, match="apparmor"):
        catalog.parse("app", data)


def test_two_recipes_may_not_share_a_command(tmp_path):
    for name in ("one", "two"):
        (tmp_path / f"{name}.toml").write_text(
            Path(ROOT / "catalog" / "grok.toml").read_text()
        )
    with pytest.raises(catalog.CatalogError, match="same command"):
        catalog.load(tmp_path)


def test_an_extra_may_name_only_romper_s_own_profiles():
    data = recipe_data(
        extra=[
            {
                "path": "helper",
                "mode": "0755",
                "group": "root",
                "apparmor": "unconfined-anything",
                "x86_64": {"url": "https://example.com/h", "sha256": SHA},
            }
        ]
    )
    with pytest.raises(catalog.CatalogError, match="romper's profiles"):
        catalog.parse("tool", data)


def test_a_desktop_app_must_be_a_deb_or_a_build():
    data = recipe_data(kind="gui", command=None, launch=["tool"])
    with pytest.raises(catalog.CatalogError, match="deb or a build"):
        catalog.parse("tool", data)

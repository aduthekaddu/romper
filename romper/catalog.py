"""The app catalog: one pinned recipe per app, read from catalog/*.toml.

A recipe names where the app comes from, the version and SHA256 romper
expects, how to launch it and find its window, its dock icon, what keeps its
sandbox on, and how romper tells whether the owner has signed in to it.
"""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

HOST_CATALOG = Path("/opt/romper/share/catalog")
REPO_CATALOG = Path(__file__).resolve().parents[1] / "catalog"
ARCH = "x86_64"

ID = re.compile(r"[a-z][a-z0-9-]{0,30}")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+~:-]{0,63}")
COMMAND = re.compile(r"[a-z][a-z0-9-]{0,30}")
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
PACKAGE = re.compile(r"[a-z0-9][a-z0-9.+-]+")
PROFILE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
ICON = re.compile(r"[A-Za-z0-9_.-]{1,64}")
DEBCONF = re.compile(r"[a-z0-9.+-]+ [a-z0-9.+-]+/[a-z0-9.+/-]+ [a-z]+ \S.*")
FORMATS = ("deb", "binary", "tar", "script", "build")
KINDS = ("gui", "cli")


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Download:
    # A build downloads nothing of its own, so it has neither url nor sha256.
    url: str | None
    sha256: str | None
    # SHA256 of the installed program; for a deb, of source.binary inside it.
    binary_sha256: str | None


@dataclass(frozen=True)
class Source:
    format: str
    download: Download | None
    package: str | None = None
    binary: str | None = None
    defaults_file: str | None = None
    defaults_text: str | None = None
    debconf: tuple[str, ...] = ()
    member: str | None = None
    bundle: bool = False
    output: str | None = None
    commit: str | None = None
    checkout: str | None = None
    args: tuple[str, ...] = ()
    build: tuple[str, ...] = ()


@dataclass(frozen=True)
class Extra:
    """A second file an app needs, placed next to its program."""

    path: str
    member: str | None
    mode: int
    group: str
    link: str | None
    apparmor: str | None
    download: Download


@dataclass(frozen=True)
class SignIn:
    """How romper tells that the owner signed in. None of them: none needed."""

    files: tuple[str, ...] = ()
    json_file: str | None = None
    json_key: str | None = None
    sqlite_file: str | None = None
    sqlite_query: str | None = None

    @property
    def needed(self) -> bool:
        return bool(self.files or self.json_file or self.sqlite_file)


@dataclass(frozen=True)
class Recipe:
    id: str
    name: str
    kind: str
    version: str
    window: str
    icon: str
    source: Source
    launch: tuple[str, ...] = ()
    command: str | None = None
    args: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()
    requires: str | None = None
    apparmor: str | None = None
    setuid_helper: str | None = None
    adds_apparmor: tuple[str, ...] = ()
    adds_keyrings: tuple[str, ...] = ()
    adds_apparmor_files: tuple[str, ...] = ()
    signin: SignIn = SignIn()
    extras: tuple[Extra, ...] = ()

    @property
    def gui(self) -> bool:
        return self.kind == "gui"


def _table(data: dict, key: str, where: str) -> dict:
    value = data.get(key, {})
    if not isinstance(value, dict):
        raise CatalogError(f"{where}.{key} must be a table")
    return value


def _text(data: dict, key: str, where: str, pattern=None, *, required=True):
    value = data.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value or "\0" in value:
        raise CatalogError(f"{where}.{key} must be a non-empty string")
    if pattern is not None and not pattern.fullmatch(value):
        raise CatalogError(f"{where}.{key} is not valid: {value!r}")
    return value


def _strings(data: dict, key: str, where: str, pattern=None) -> tuple[str, ...]:
    value = data.get(key, [])
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item and "\0" not in item for item in value
    ):
        raise CatalogError(f"{where}.{key} must be a list of strings")
    if pattern is not None:
        for item in value:
            if not pattern.fullmatch(item):
                raise CatalogError(f"{where}.{key} holds an invalid entry: {item!r}")
    return tuple(value)


def _path(data: dict, key: str, where: str, *, required=True) -> str | None:
    """An absolute path, or one under the romper user's home (~/...)."""
    value = _text(data, key, where, required=required)
    if value is None:
        return None
    if not value.startswith(("/", "~/")) or ".." in value.split("/"):
        raise CatalogError(f"{where}.{key} must be an absolute path or start with ~/")
    return value


def _https(data: dict, key: str, where: str) -> str:
    value = _text(data, key, where)
    if not value.startswith("https://") or any(c.isspace() for c in value):
        raise CatalogError(f"{where}.{key} must be an https:// URL")
    return value


def _download(source: dict, fmt: str, where: str) -> Download:
    arch = _table(source, ARCH, where)
    if not arch:
        raise CatalogError(f"{where}.{ARCH} is missing: romper needs its SHA256")
    here = f"{where}.{ARCH}"
    binary_sha = _text(arch, "binary_sha256", here, SHA256, required=False)
    if fmt == "build":
        if binary_sha is None or set(arch) != {"binary_sha256"}:
            raise CatalogError(f"{here} of a build holds only binary_sha256")
        return Download(url=None, sha256=None, binary_sha256=binary_sha)
    if fmt in ("deb", "tar") and binary_sha is None:
        raise CatalogError(f"{here}.binary_sha256 is required for a {fmt}")
    if fmt == "script" and binary_sha is not None:
        raise CatalogError(f"{here}: a script is pinned by its commit, not a binary")
    return Download(
        url=_https(arch, "url", here),
        sha256=_text(arch, "sha256", here, SHA256),
        binary_sha256=binary_sha,
    )


def _source(data: dict, where: str) -> Source:
    source = _table(data, "source", where)
    where = f"{where}.source"
    fmt = _text(source, "format", where)
    if fmt not in FORMATS:
        raise CatalogError(f"{where}.format must be one of {', '.join(FORMATS)}")
    download = _download(source, fmt, where)
    if fmt == "deb":
        defaults = _table(source, "defaults", where)
        if defaults:
            file = _path(defaults, "file", f"{where}.defaults")
            if not file.startswith("/etc/default/"):
                raise CatalogError(f"{where}.defaults.file must be in /etc/default/")
            text = _text(defaults, "text", f"{where}.defaults")
        else:
            file = text = None
        return Source(
            format=fmt,
            download=download,
            package=_text(source, "package", where, PACKAGE),
            binary=_path(source, "binary", where),
            defaults_file=file,
            defaults_text=text,
            debconf=_strings(source, "debconf", where, DEBCONF),
        )
    if fmt == "binary":
        return Source(format=fmt, download=download)
    if fmt == "tar":
        member = _text(source, "member", where)
        if member.startswith("/") or ".." in member.split("/"):
            raise CatalogError(f"{where}.member must be a relative path in the archive")
        bundle = source.get("bundle", False)
        if not isinstance(bundle, bool):
            raise CatalogError(f"{where}.bundle must be true or false")
        return Source(format=fmt, download=download, member=member, bundle=bundle)
    if fmt == "script":
        return Source(
            format=fmt,
            download=download,
            commit=_text(source, "commit", where, COMMIT),
            checkout=_path(source, "checkout", where),
            binary=_path(source, "binary", where),
            args=_strings(source, "args", where),
        )
    build = _strings(source, "build", where)
    if not build:
        raise CatalogError(f"{where}.build must name the command that builds the app")
    binary = _text(source, "binary", where, FILE_NAME)
    return Source(
        format=fmt,
        download=download,
        build=build,
        output=_path(source, "output", where),
        binary=binary,
    )


def _relative(value: str, where: str) -> str:
    if value.startswith("/") or ".." in value.split("/"):
        raise CatalogError(f"{where} must be a relative path without ..")
    return value


def _extras(data: dict, fmt: str, where: str) -> tuple[Extra, ...]:
    items = data.get("extra", [])
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise CatalogError(f"{where}.extra must be a list of tables")
    if items and fmt not in ("binary", "tar"):
        raise CatalogError(f"{where}.extra needs a binary or tar app")
    extras = []
    for index, item in enumerate(items):
        here = f"{where}.extra[{index}]"
        member = _text(item, "member", here, required=False)
        download = _download(item, "tar" if member else "binary", here)
        mode = _text(item, "mode", here, re.compile(r"0[0-7]{3}"))
        group = _text(item, "group", here)
        if group not in ("root", "romper"):
            raise CatalogError(f"{here}.group must be root or romper")
        apparmor = _text(item, "apparmor", here, PROFILE, required=False)
        if apparmor is not None and not apparmor.startswith("romper-"):
            raise CatalogError(f"{here}.apparmor must name one of romper's profiles")
        extras.append(
            Extra(
                path=_relative(_text(item, "path", here), f"{here}.path"),
                member=None if member is None else _relative(member, f"{here}.member"),
                mode=int(mode, 8),
                group=group,
                link=_text(item, "link", here, COMMAND, required=False),
                apparmor=apparmor,
                download=download,
            )
        )
    return tuple(extras)


def _signin(data: dict, where: str) -> SignIn:
    table = _table(data, "signin", where)
    where = f"{where}.signin"
    json_check = _table(table, "json", where)
    sqlite = _table(table, "sqlite", where)
    signin = SignIn(
        files=tuple(
            _path({"file": item}, "file", f"{where}.files")
            for item in _strings(table, "files", where)
        ),
        json_file=_path(json_check, "file", f"{where}.json", required=bool(json_check)),
        json_key=_text(json_check, "key", f"{where}.json", required=bool(json_check)),
        sqlite_file=_path(sqlite, "file", f"{where}.sqlite", required=bool(sqlite)),
        sqlite_query=_text(sqlite, "query", f"{where}.sqlite", required=bool(sqlite)),
    )
    if sum(map(bool, (signin.files, signin.json_file, signin.sqlite_file))) > 1:
        raise CatalogError(f"{where} must use one of files, json and sqlite")
    return signin


def parse(app_id: str, data: dict) -> Recipe:
    if not ID.fullmatch(app_id):
        raise CatalogError(f"{app_id!r} is not a valid app id")
    where = app_id
    kind = _text(data, "kind", where)
    if kind not in KINDS:
        raise CatalogError(f"{where}.kind must be gui or cli")
    source = _source(data, where)
    env = _table(data, "env", where)
    for key, value in env.items():
        if not ENV_NAME.fullmatch(key) or not isinstance(value, str):
            raise CatalogError(f"{where}.env must map NAMES to strings")
    sandbox = _table(data, "sandbox", where)
    adds = _table(data, "adds", where)
    recipe = Recipe(
        id=app_id,
        name=_text(data, "name", where),
        kind=kind,
        version=_text(data, "version", where, VERSION),
        window=_text(data, "window", where),
        icon=_text(data, "icon", where, ICON),
        source=source,
        launch=_strings(data, "launch", where),
        command=_text(data, "command", where, COMMAND, required=False),
        args=_strings(data, "args", where),
        env=tuple(sorted(env.items())),
        requires=_text(data, "requires", where, ID, required=False),
        apparmor=_text(
            sandbox, "apparmor", f"{where}.sandbox", PROFILE, required=False
        ),
        setuid_helper=_path(
            sandbox, "setuid_helper", f"{where}.sandbox", required=False
        ),
        adds_apparmor=_strings(adds, "apparmor", f"{where}.adds", PROFILE),
        adds_keyrings=_strings(adds, "keyrings", f"{where}.adds"),
        adds_apparmor_files=_strings(adds, "apparmor_files", f"{where}.adds"),
        signin=_signin(data, where),
        extras=_extras(data, source.format, where),
    )
    try:
        re.compile(recipe.window)
    except re.error as error:
        raise CatalogError(f"{where}.window is not a valid pattern: {error}") from None
    for keyring in recipe.adds_keyrings:
        if not keyring.startswith(("/usr/share/keyrings/", "/etc/apt/")):
            raise CatalogError(f"{where}.adds.keyrings must be apt keyring paths")
    for path in recipe.adds_apparmor_files:
        if (
            not path.startswith("/etc/apparmor.d/")
            or "/" in path[len("/etc/apparmor.d/") :]
        ):
            raise CatalogError(
                f"{where}.adds.apparmor_files must be files in /etc/apparmor.d"
            )
    if kind == "cli":
        if recipe.command is None:
            raise CatalogError(f"{where}.command is required for a CLI")
        if source.format in ("deb", "build"):
            raise CatalogError(f"{where}: a CLI comes as a binary, tar or script")
    else:
        if source.format not in ("deb", "build"):
            raise CatalogError(f"{where}: a desktop app comes as a deb or a build")
        if source.format == "build":
            if recipe.launch:
                raise CatalogError(
                    f"{where}: a build launches the binary romper installed"
                )
        elif not recipe.launch:
            raise CatalogError(f"{where}.launch is required for a desktop app")
        if recipe.command or recipe.args:
            raise CatalogError(f"{where}: command and args are for CLIs")
    if recipe.setuid_helper is not None and not recipe.setuid_helper.startswith("/"):
        raise CatalogError(f"{where}.sandbox.setuid_helper must be an absolute path")
    if source.bundle and recipe.extras:
        raise CatalogError(f"{where}: a tar bundle cannot add extra files")
    if source.format == "build" and recipe.requires is None:
        raise CatalogError(f"{where}.requires must name the app a build comes from")
    if source.format == "build" and recipe.apparmor is None:
        raise CatalogError(
            f"{where}.sandbox.apparmor must name romper's profile for it"
        )
    return recipe


def load_file(path: Path) -> Recipe:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as error:
        raise CatalogError(f"cannot read {path}: {error}") from None
    return parse(path.stem, data)


def load(directory: Path | None = None) -> dict[str, Recipe]:
    """Every recipe in directory, keyed by id, GUI apps first, each by name."""
    if directory is None:
        directory = HOST_CATALOG if HOST_CATALOG.is_dir() else REPO_CATALOG
    recipes = [load_file(path) for path in sorted(directory.glob("*.toml"))]
    if not recipes:
        raise CatalogError(f"no recipes in {directory}")
    by_id = {recipe.id: recipe for recipe in recipes}
    commands = [recipe.command for recipe in recipes if recipe.command]
    if len(commands) != len(set(commands)):
        raise CatalogError("two recipes use the same command name")
    for recipe in recipes:
        if recipe.requires is not None and recipe.requires not in by_id:
            raise CatalogError(
                f"{recipe.id} requires {recipe.requires}, which is not in the catalog"
            )
    ordered = sorted(recipes, key=lambda recipe: (not recipe.gui, recipe.name.lower()))
    return {recipe.id: recipe for recipe in ordered}

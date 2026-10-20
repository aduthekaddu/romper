"""Open the romper session's keyring, which has an empty password.

The desktop session runs this with the system Python once gnome-keyring is
up. Apps keep their sign-ins in the Secret Service's default keyring. The
romper account has no password to unlock one with at login, so:

- with no default keyring yet, it creates one named Login with an empty
  password and makes it the default, so no app asks for a new password;
- when the default keyring is locked, it unlocks it with the empty password.
  A keyring the owner gave a real password stays locked; the app that needs
  it asks for that password, as it would on any desktop.

An empty password stores the keyring unencrypted in the romper home, like
the CLIs' own token files.
"""

import sys
from collections.abc import Callable

SERVICE = "/org/freedesktop/secrets"
SECRET = "org.freedesktop.Secret.Service"
GNOME = "org.gnome.keyring.InternalUnsupportedGuiltRiddenInterface"
PROPERTIES = "org.freedesktop.DBus.Properties"
COLLECTION = "org.freedesktop.Secret.Collection"

# call(path, interface, method, signature, args, reply) -> tuple
Call = Callable[..., tuple]


def open_keyring(call: Call, log: Callable[[str], None] = print) -> str:
    """Make sure the default keyring exists and, when its password is empty,
    is unlocked. Returns what it did."""
    (default,) = call(SERVICE, SECRET, "ReadAlias", "(s)", ("default",), "(o)")
    if default == "/":
        session = _plain_session(call)
        label = {"org.freedesktop.Secret.Collection.Label": ("s", "Login")}
        (default,) = call(
            SERVICE,
            GNOME,
            "CreateWithMasterPassword",
            "(a{sv}(oayays))",
            (label, (session, b"", b"", "text/plain")),
            "(o)",
        )
        call(SERVICE, SECRET, "SetAlias", "(so)", ("default", default), "()")
        log(f"created the default keyring {default} with an empty password")
        return "created"
    (locked,) = call(default, PROPERTIES, "Get", "(ss)", (COLLECTION, "Locked"), "(v)")
    if not locked:
        return "open"
    session = _plain_session(call)
    try:
        call(
            SERVICE,
            GNOME,
            "UnlockWithMasterPassword",
            "(o(oayays))",
            (default, (session, b"", b"", "text/plain")),
            "()",
        )
    except Exception as error:  # noqa: BLE001 - a keyring with a real password
        log(f"left {default} locked: {error}")
        return "locked"
    return "unlocked"


def _plain_session(call: Call) -> str:
    _, session = call(
        SERVICE, SECRET, "OpenSession", "(sv)", ("plain", ("s", "")), "(vo)"
    )
    return session


def gio_call() -> Call:
    """One session-bus connection for every call: a Secret Service session
    lives only as long as the connection that opened it."""
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION)

    def variant(signature: str, value):
        if signature == "v":
            inner, data = value
            return GLib.Variant(inner, data)
        return value

    def call(path, interface, method, signature, args, reply):
        if signature == "(a{sv}(oayays))":
            props = {key: variant("v", value) for key, value in args[0].items()}
            args = (props, args[1])
        elif signature == "(sv)":
            args = (args[0], variant("v", args[1]))
        result = bus.call_sync(
            "org.freedesktop.secrets",
            path,
            interface,
            method,
            GLib.Variant(signature, args),
            GLib.VariantType(reply),
            Gio.DBusCallFlags.NONE,
            10000,
            None,
        )
        return result.unpack()

    return call


if __name__ == "__main__":
    try:
        open_keyring(gio_call())
    except Exception as error:  # noqa: BLE001 - the session starts regardless
        print(f"romper keyring: {error}", file=sys.stderr)

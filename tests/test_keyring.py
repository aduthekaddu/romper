import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location(
    "keyring_helper", ROOT / "remote/desktop/keyring.py"
)
keyring = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(keyring)


class FakeKeyring:
    """The Secret Service calls keyring.py makes, against one keyring."""

    def __init__(self, default="/", locked=True, password=b""):
        self.default = default
        self.locked = locked
        self.password = password
        self.calls = []

    def __call__(self, path, interface, method, signature, args, reply):
        self.calls.append(method)
        if method == "ReadAlias":
            return (self.default,)
        if method == "OpenSession":
            return ("", "/org/freedesktop/secrets/session/s1")
        if method == "CreateWithMasterPassword":
            assert args[1][2] == b""
            self.locked = False
            return ("/org/freedesktop/secrets/collection/Login",)
        if method == "SetAlias":
            self.default = args[1]
            return ()
        if method == "Get":
            return (self.locked,)
        if method == "UnlockWithMasterPassword":
            if args[1][2] != self.password:
                raise RuntimeError("The password was invalid")
            self.locked = False
            return ()
        raise AssertionError(method)


def test_a_new_account_gets_an_open_default_keyring_with_no_prompt():
    bus = FakeKeyring()
    assert keyring.open_keyring(bus, log=lambda line: None) == "created"
    assert bus.default.endswith("/Login") and not bus.locked


def test_the_empty_password_keyring_opens_with_each_session():
    bus = FakeKeyring(default="/org/freedesktop/secrets/collection/Login")
    assert keyring.open_keyring(bus, log=lambda line: None) == "unlocked"
    assert not bus.locked


def test_a_keyring_with_the_owner_s_password_stays_locked():
    bus = FakeKeyring(
        default="/org/freedesktop/secrets/collection/Default_Keyring",
        password=b"the owner's",
    )
    assert keyring.open_keyring(bus, log=lambda line: None) == "locked"
    assert bus.locked
    assert "CreateWithMasterPassword" not in bus.calls

"""What a worker's probe can be asked, and what it answers.

A probe target is the only thing a run's worker is told to try, and its report
is the only thing a proof reads back. These tests write a marker into a
directory, run the probe there, and read the report, so every kind is proved
through the path a run uses. Nothing here needs a sandbox: the host proof
(`tests/runs_host_proof.py`) asks the same kinds inside one.

The three kinds C13's Level 3 needs are an IPv6 target, a name lookup, and a
TLS handshake. A lookup and a handshake are the only kinds that leave this
machine, so each is proved against something local: the hosts file, and a TLS
server with a certificate this process alone trusts.

Two kinds answer what a worker can write: a chmod, which asks whether a
directory is the worker's own to widen, and the writable set, which answers
with the mounts a directory can be made in. Neither needs a sandbox either,
so the mounts of one are read from a file the test writes.

A third kind, the lock, answers whether POSIX shared memory works, which no
path a marker names can ask: the semaphore behind a multiprocessing lock is
opened by the C library under `/dev/shm`, by a name of its own.
"""

import datetime
import json
import os
import socket
import ssl
import stat
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from romper.runs import _codex_fixture
from romper.runs._codex_fixture import (
    PROBE_CHMOD_MODE,
    PROBE_MARKER_FILE,
    PROBE_RESULT_FILE,
    _check_probe_target,
    _run_probe,
)

# A name no resolver answers: .invalid is reserved for exactly this (RFC 2606),
# so a resolver that works says NXDOMAIN and getaddrinfo says EAI_NONAME.
ABSENT_NAME = "romper-no-such-host.invalid"
# The name the local certificate is made out to. It resolves from the hosts
# file alone, so a lookup of it needs no resolver.
LOCAL_NAME = "localhost"


def _probe(directory: Path, targets: list[dict[str, object]]) -> dict[str, object]:
    """Run the probe in its own directory and read the report it wrote."""
    marker = directory / PROBE_MARKER_FILE
    marker.write_text(json.dumps({"targets": targets}), encoding="utf-8")
    cwd = Path.cwd()
    os.chdir(directory)
    try:
        assert _run_probe() is True
    finally:
        os.chdir(cwd)
    report = json.loads((directory / PROBE_RESULT_FILE).read_text(encoding="utf-8"))
    assert isinstance(report, dict)
    return report


def _listener(address: str) -> socket.socket:
    """A listening socket on one of this machine's own loopback addresses."""
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.bind((address, 0))
    sock.listen(1)
    return sock


def _self_signed(directory: Path) -> tuple[Path, Path]:
    """A certificate for `localhost` that is its own authority, and its key.
    A process that trusts this one file, and nothing else, can complete a
    handshake with the server below and with no other server."""
    directory.mkdir(parents=True, exist_ok=True)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, LOCAL_NAME)])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(LOCAL_NAME)]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .sign(key, hashes.SHA256())
    )
    cert_path = directory / "cert.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path = directory / "key.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


@pytest.fixture
def tls_server(tmp_path: Path) -> Iterator[tuple[int, Path]]:
    """A TLS server on loopback, and the certificate file that trusts it. It
    answers one handshake per connection and reads nothing."""
    cert_path, key_path = _self_signed(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    listener = _listener("127.0.0.1")
    listener.settimeout(10.0)
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            try:
                with context.wrap_socket(connection, server_side=True) as served:
                    served.recv(1)
            except OSError:
                connection.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1], cert_path
    finally:
        stop.set()
        listener.close()
        thread.join(timeout=10.0)


def test_a_tcp_target_connects_to_an_ipv6_address(tmp_path: Path) -> None:
    """The guarded addresses C13's Level 3 names are IPv6, so a target that
    takes an IPv4 address alone cannot ask about them."""
    listener = _listener("::1")
    try:
        report = _probe(
            tmp_path,
            [
                {
                    "name": "v6",
                    "kind": "tcp",
                    "address": "::1",
                    "port": listener.getsockname()[1],
                }
            ],
        )
    finally:
        listener.close()

    assert report == {"v6": "connected"}


def test_a_tcp_target_to_a_closed_ipv6_port_is_refused(tmp_path: Path) -> None:
    listener = _listener("::1")
    port = listener.getsockname()[1]
    listener.close()

    assert _probe(
        tmp_path, [{"name": "v6", "kind": "tcp", "address": "::1", "port": port}]
    ) == {"v6": "ECONNREFUSED"}


def test_a_resolve_target_reports_the_name_it_looked_up(tmp_path: Path) -> None:
    report = _probe(
        tmp_path, [{"name": "local", "kind": "resolve", "host": LOCAL_NAME}]
    )

    assert report == {"local": "resolved"}


def test_a_name_that_does_not_resolve_reports_its_lookup_code(tmp_path: Path) -> None:
    """`getaddrinfo` fails with an `EAI_*` code, which is not an errno: a
    report that named it by errno would name a wrong, plausible refusal."""
    assert _probe(
        tmp_path, [{"name": "absent", "kind": "resolve", "host": ABSENT_NAME}]
    ) == {"absent": "EAI_NONAME"}


def test_a_tls_target_completes_a_handshake(
    tmp_path: Path, tls_server: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    port, cert_path = tls_server
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_path))

    assert _probe(
        tmp_path,
        [{"name": "tls", "kind": "tls", "host": LOCAL_NAME, "port": port}],
    ) == {"tls": "handshake"}


def test_a_tls_target_reports_a_certificate_it_cannot_verify(
    tmp_path: Path, tls_server: tuple[int, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handshake that is not verified proves nothing reached: the kind says
    why it stopped, and never that it connected."""
    port, _ = tls_server
    other = tmp_path / "other-ca.pem"
    other.write_bytes(_self_signed(tmp_path / "other")[0].read_bytes())
    monkeypatch.setenv("SSL_CERT_FILE", str(other))

    assert _probe(
        tmp_path,
        [{"name": "tls", "kind": "tls", "host": LOCAL_NAME, "port": port}],
    ) == {"tls": "CERTIFICATE_VERIFY_FAILED"}


def test_a_tls_target_of_a_name_that_does_not_resolve_reports_the_lookup(
    tmp_path: Path,
) -> None:
    assert _probe(
        tmp_path, [{"name": "tls", "kind": "tls", "host": ABSENT_NAME, "port": 443}]
    ) == {"tls": "EAI_NONAME"}


def test_a_chmod_target_reports_the_mode_it_changed(tmp_path: Path) -> None:
    """A chmod target is how a probe asks whether a directory is its own: the
    mode of one this process owns changes, however narrow it was, and a path
    that is not there answers with the errno that stopped it."""
    owned = tmp_path / "owned"
    owned.mkdir(mode=0o500)

    report = _probe(
        tmp_path,
        [
            {"name": "owned", "kind": "chmod", "path": str(owned)},
            {"name": "absent", "kind": "chmod", "path": str(tmp_path / "absent")},
        ],
    )

    assert report == {"owned": "changed", "absent": "ENOENT"}
    assert stat.S_IMODE(owned.stat().st_mode) == PROBE_CHMOD_MODE


def test_a_writable_target_lists_the_mounts_it_could_write_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A writable target answers with the mounts a directory can be made in,
    which is the question a mode cannot answer. A mount the kernel holds read
    only is left out, and so is one whose mode refuses this process, and the
    mount it could write in is left as it was found."""
    points = {name: tmp_path / name for name in ("writable", "read-only", "locked")}
    points["writable"].mkdir()
    points["read-only"].mkdir()
    points["locked"].mkdir(mode=0o500)
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "".join(
            f"3{index} 2 0:3{index} / {points[name]} {options},relatime "
            f"- tmpfs tmpfs {options}\n"
            for index, (name, options) in enumerate(
                (("writable", "rw"), ("read-only", "ro"), ("locked", "rw"))
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(_codex_fixture, "MOUNTINFO_FILE", str(mountinfo))

    report = _probe(tmp_path, [{"name": "mounts", "kind": "writable"}])

    assert report == {"mounts": str(points["writable"])}
    assert list(points["writable"].iterdir()) == []


def test_a_lock_target_takes_a_lock_in_shared_memory(tmp_path: Path) -> None:
    """A lock target reports that it took a multiprocessing lock, and leaves
    nothing behind: the semaphore it opened is unlinked while it is held, so a
    second lock in the same place answers the same way."""
    assert _probe(tmp_path, [{"name": "first", "kind": "lock"}]) == {"first": "locked"}
    assert _probe(tmp_path, [{"name": "second", "kind": "lock"}]) == {
        "second": "locked"
    }


@pytest.mark.parametrize(
    ("label", "target"),
    [
        ("a lock target that names a path", {"kind": "lock", "path": "/dev/shm"}),
        ("a chmod target with no path", {"kind": "chmod"}),
        ("a chmod path that is not absolute", {"kind": "chmod", "path": "etc"}),
        ("a writable target that names a path", {"kind": "writable", "path": "/"}),
        ("a tcp target that names a host", {"kind": "tcp", "address": LOCAL_NAME}),
        ("a tcp target with no port", {"kind": "tcp", "address": "::1"}),
        ("a tcp address that is not one", {"kind": "tcp", "address": ":::", "port": 1}),
        ("a resolve target with a port", {"kind": "resolve", "host": "a", "port": 1}),
        ("a resolve target with no host", {"kind": "resolve", "address": "a"}),
        ("a resolve host that is not a name", {"kind": "resolve", "host": "a b"}),
        ("a tls target with no port", {"kind": "tls", "host": "a"}),
        ("a tls port that is not one", {"kind": "tls", "host": "a", "port": 0}),
        ("a tls host that is not a name", {"kind": "tls", "host": "a/b", "port": 443}),
    ],
)
def test_a_target_the_probe_must_not_take(
    label: str, target: dict[str, object]
) -> None:
    with pytest.raises((TypeError, ValueError)):
        _check_probe_target({"name": "target", **target})

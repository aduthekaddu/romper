import pytest

TAILNET_IPS = ["100.64.0.10", "fd7a:115c:a1e0::10"]


def test_serve_socket_filter_removes_only_owned_https_listeners():
    from mcp_smoke import without_serve_sockets

    before = (
        "unit-file romper-mcp.service enabled\n"
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled\n"
        "socket tcp [fd7a:115c:a1e0::10]%tailscale0:8443 tailscaled.service tailscaled\n"
        "tailscale-serve {}\n"
    )

    assert without_serve_sockets(before, TAILNET_IPS, 8443) == (
        "unit-file romper-mcp.service enabled\ntailscale-serve {}\n"
    )


@pytest.mark.parametrize(
    "line",
    [
        "socket tcp 100.64.0.10%tailscale0:443 tailscaled.service tailscaled\n",
        "socket tcp [fd7a:115c:a1e0::10]%tailscale0:443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.11%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp [fd7a:115c:a1e0::11]%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp 127.0.0.1:8443 tailscaled.service tailscaled\n",
        "socket tcp *:8443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 foreign.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service foreign\n",
        "socket udp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service tailscaled extra\n",
        "socket tcp 100.64.0.10%tailscale0:8443 tailscaled.service\n",
        " socket tcp 100.64.0.11:8443  tailscaled.service tailscaled\r\n",
        "\n",
        "unrecognized line without a final newline",
    ],
)
def test_serve_socket_filter_preserves_unrelated_lines_byte_for_byte(line):
    from mcp_smoke import without_serve_sockets

    assert without_serve_sockets(line, TAILNET_IPS, 8443) == line


@pytest.mark.parametrize(
    "address",
    [
        "100.64.0.10",
        "100.64.0.10%tailscale0",
        "[fd7a:115c:a1e0::10]",
        "[fd7a:115c:a1e0::10]%tailscale0",
        "[fd7a:115c:a1e0::10%tailscale0]",
    ],
)
def test_serve_socket_filter_accepts_snapshot_address_spellings(address):
    from mcp_smoke import without_serve_sockets

    assert (
        without_serve_sockets(
            f"socket tcp {address}:8443 tailscaled.service tailscaled",
            TAILNET_IPS,
            8443,
        )
        == ""
    )


def test_serve_socket_filter_uses_the_configured_port_and_preserves_newlines():
    from mcp_smoke import without_serve_sockets

    snapshot = (
        "unchanged first line\r\n"
        "socket tcp 100.64.0.10:9443 tailscaled.service tailscaled\r\n"
        "\r\n"
        "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled"
    )
    assert without_serve_sockets(snapshot, TAILNET_IPS, 9443) == (
        "unchanged first line\r\n"
        "\r\n"
        "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled"
    )


def test_serve_socket_filter_with_no_authoritative_ips_preserves_snapshot():
    from mcp_smoke import without_serve_sockets

    snapshot = "socket tcp 100.64.0.10:8443 tailscaled.service tailscaled\n"
    assert without_serve_sockets(snapshot, [], 8443) == snapshot

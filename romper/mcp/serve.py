import copy
import fcntl
import http.client
import json
import os
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path

from romper.config import DNS_NAME
from romper.provision import host, tailscale

TARGET = "unix:/run/romper-mcp/http.sock"
STATE = host.ETC / "mcp-serve.json"
SOCKET = Path("/var/run/tailscale/tailscaled.sock")


class _Conflict(ValueError):
    pass


def without_entry(config: dict, name: str, port: int) -> dict:
    result = copy.deepcopy(config)
    for key, item in (("TCP", str(port)), ("Web", name)):
        result.get(key, {}).pop(item, None)
        if result.get(key) == {}:
            result.pop(key, None)
    return result


def occupied(config: dict, name: str, port: int) -> bool:
    return (
        str(port) in config.get("TCP", {})
        or name in config.get("Web", {})
        or name in config.get("AllowFunnel", {})
        or any(
            occupied(value, name, port)
            for value in config.get("Foreground", {}).values()
        )
    )


def matches(config: dict, name: str, port: int, *, target: str = TARGET) -> bool:
    return (
        config.get("TCP", {}).get(str(port)) == {"HTTPS": True}
        and config.get("Web", {}).get(name) == {"Handlers": {"/": {"Proxy": target}}}
        and name not in config.get("AllowFunnel", {})
        and not any(
            occupied(value, name, port)
            for value in config.get("Foreground", {}).values()
        )
    )


class TailscaleServe:
    def __init__(
        self,
        *,
        state_path: Path,
        target: str,
        path: str,
        label: str,
        runner=subprocess.run,
    ):
        self.state_path = state_path
        self.target = target
        self.path = path
        self.label = label
        self.runner = runner

    @contextmanager
    def _lock(self):
        self.state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(
            self.state_path.with_suffix(".lock"),
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _run(self, *args: str) -> str:
        result = self.runner(
            ["tailscale", *args], capture_output=True, text=True, timeout=30
        )
        if result.returncode:
            raise ValueError(
                "Tailscale serve command failed; inspect it in a private terminal"
            )
        return result.stdout

    def _record(self) -> dict:
        data = host.read_json(self.state_path)
        if data and (
            set(data) != {"hostname", "port", "target"}
            or not isinstance(data.get("hostname"), str)
            or not DNS_NAME.fullmatch(data["hostname"])
            or type(data.get("port")) is not int
            or not 1024 <= data["port"] <= 65535
            or data.get("target") != self.target
        ):
            raise ValueError(f"{self.label} serve ownership record is invalid")
        return data

    def _request(
        self, method: str, data: dict | None = None, etag: str | None = None
    ) -> tuple[int, str | None, bytes]:
        connection = http.client.HTTPConnection("local-tailscaled.sock", timeout=30)
        try:
            connection.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            connection.sock.settimeout(30)
            connection.sock.connect(str(SOCKET))
            headers = {"Content-Type": "application/json"}
            if etag is not None:
                headers["If-Match"] = etag
            connection.request(
                method,
                "/localapi/v0/serve-config",
                body=json.dumps(data).encode() if data is not None else None,
                headers=headers,
            )
            response = connection.getresponse()
            return response.status, response.getheader("Etag"), response.read()
        except http.client.HTTPException:
            raise host.HostError(
                "Tailscale returned an invalid HTTP response"
            ) from None
        finally:
            connection.close()

    def _snapshot(self) -> tuple[dict, str]:
        status, etag, raw = self._request("GET")
        if status != 200 or not etag:
            raise host.HostError("Tailscale serve returned no versioned configuration")
        data = json.loads(raw)
        if data is None:
            data = {}
        if not isinstance(data, dict):
            raise host.HostError("Tailscale serve returned invalid configuration")
        return data, etag

    def _replace(self, config: dict, etag: str) -> None:
        status, _, _ = self._request("POST", config, etag)
        if status == 412:
            raise _Conflict(f"Tailscale serve changed before the {self.label} update")
        if status != 200:
            raise host.HostError("Tailscale serve update failed")

    def config(self) -> dict:
        return self._snapshot()[0]

    def hostname(self) -> str:
        data = json.loads(self._run("status", "--json"))
        name = tailscale.tailnet_name(data)
        if data.get("BackendState") != "Running" or not DNS_NAME.fullmatch(name):
            raise ValueError("Tailscale must be running with a DNS name")
        return name

    def ensure(self, https_port: int) -> str:
        if type(https_port) is not int or not 1024 <= https_port <= 65535:
            raise ValueError(
                f"{self.label} HTTPS port must be an unprivileged TCP port"
            )
        with self._lock():
            hostname = self.hostname()
            name = f"{hostname}:{https_port}"
            before, etag = self._snapshot()
            saved = self._record()
            wanted = {"hostname": hostname, "port": https_port, "target": self.target}
            if saved and saved != wanted:
                raise ValueError(
                    f"{self.label} serve settings changed; unpublish the recorded entry first"
                )
            if occupied(before, name, https_port):
                if not saved or not matches(
                    before, name, https_port, target=self.target
                ):
                    raise ValueError(
                        f"{self.label} HTTPS port is occupied by an unowned or changed entry"
                    )
            else:
                host.write_json(self.state_path, wanted)
                desired = copy.deepcopy(before)
                desired.setdefault("TCP", {})[str(https_port)] = {"HTTPS": True}
                desired.setdefault("Web", {})[name] = {
                    "Handlers": {"/": {"Proxy": self.target}}
                }
                try:
                    self._replace(desired, etag)
                except _Conflict:
                    if not saved:
                        self.state_path.unlink()
                    raise
                after = self.config()
                if not matches(
                    after, name, https_port, target=self.target
                ) or without_entry(after, name, https_port) != without_entry(
                    before, name, https_port
                ):
                    raise ValueError(
                        f"Tailscale serve readback changed more than the owned {self.label} entry"
                    )
            return f"https://{name}{self.path}"

    def remove(self) -> None:
        with self._lock():
            saved = self._record()
            if not saved:
                return
            hostname, port = saved["hostname"], saved["port"]
            name = f"{hostname}:{port}"
            before, etag = self._snapshot()
            if occupied(before, name, port):
                if not matches(before, name, port, target=self.target):
                    raise ValueError(
                        f"recorded {self.label} serve entry was changed; left it in place"
                    )
                self._replace(without_entry(before, name, port), etag)
                after = self.config()
                if occupied(after, name, port) or without_entry(
                    before, name, port
                ) != without_entry(after, name, port):
                    raise ValueError(
                        f"Tailscale serve removal changed more than the owned {self.label} entry"
                    )
            self.state_path.unlink(missing_ok=True)

    def status(self) -> dict:
        saved = self._record()
        if not saved:
            return {"published": False}
        name = f"{saved['hostname']}:{saved['port']}"
        return {
            "published": matches(
                self.config(), name, saved["port"], target=self.target
            ),
            "endpoint": f"https://{name}{self.path}",
        }


class McpServe(TailscaleServe):
    def __init__(self, *, state_path: Path = STATE, runner=subprocess.run):
        super().__init__(
            state_path=state_path,
            target=TARGET,
            path="/mcp",
            label="MCP",
            runner=runner,
        )

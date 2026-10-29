import copy
import fcntl
import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path

from romper.config import DNS_NAME
from romper.provision import host, tailscale

TARGET = "unix:/run/romper-mcp/http.sock"
STATE = host.ETC / "mcp-serve.json"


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


def matches(config: dict, name: str, port: int) -> bool:
    return (
        config.get("TCP", {}).get(str(port)) == {"HTTPS": True}
        and config.get("Web", {}).get(name) == {"Handlers": {"/": {"Proxy": TARGET}}}
        and name not in config.get("AllowFunnel", {})
        and not any(
            occupied(value, name, port)
            for value in config.get("Foreground", {}).values()
        )
    )


class McpServe:
    def __init__(self, *, state_path: Path = STATE, runner=subprocess.run):
        self.state_path = state_path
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
            or data.get("target") != TARGET
        ):
            raise ValueError("MCP serve ownership record is invalid")
        return data

    def config(self) -> dict:
        data = json.loads(self._run("serve", "status", "--json"))
        if not isinstance(data, dict):
            raise host.HostError("Tailscale serve returned invalid configuration")
        return data

    def hostname(self) -> str:
        data = json.loads(self._run("status", "--json"))
        name = tailscale.tailnet_name(data)
        if data.get("BackendState") != "Running" or not DNS_NAME.fullmatch(name):
            raise ValueError("Tailscale must be running with a DNS name")
        return name

    def ensure(self, https_port: int) -> str:
        if type(https_port) is not int or not 1024 <= https_port <= 65535:
            raise ValueError("MCP HTTPS port must be an unprivileged TCP port")
        with self._lock():
            hostname = self.hostname()
            name = f"{hostname}:{https_port}"
            before = self.config()
            saved = self._record()
            wanted = {"hostname": hostname, "port": https_port, "target": TARGET}
            if saved and saved != wanted:
                raise ValueError(
                    "MCP serve settings changed; unpublish the recorded entry first"
                )
            if occupied(before, name, https_port):
                if not saved or not matches(before, name, https_port):
                    raise ValueError(
                        "MCP HTTPS port is occupied by an unowned or changed entry"
                    )
            else:
                host.write_json(self.state_path, wanted)
                self._run("serve", "--bg", f"--https={https_port}", TARGET)
                after = self.config()
                if not matches(after, name, https_port) or without_entry(
                    after, name, https_port
                ) != without_entry(before, name, https_port):
                    raise ValueError(
                        "Tailscale serve readback changed more than the owned MCP entry"
                    )
            return f"https://{name}/mcp"

    def remove(self) -> None:
        with self._lock():
            saved = self._record()
            if not saved:
                return
            hostname, port = saved["hostname"], saved["port"]
            name = f"{hostname}:{port}"
            before = self.config()
            if occupied(before, name, port):
                if saved.get("target") != TARGET or not matches(before, name, port):
                    raise ValueError(
                        "recorded MCP serve entry was changed; left it in place"
                    )
                self._run("serve", f"--https={port}", "off")
                after = self.config()
                if occupied(after, name, port) or without_entry(
                    before, name, port
                ) != without_entry(after, name, port):
                    raise ValueError(
                        "Tailscale serve removal changed more than the owned MCP entry"
                    )
            self.state_path.unlink(missing_ok=True)

    def status(self) -> dict:
        saved = self._record()
        if not saved:
            return {"published": False}
        name = f"{saved['hostname']}:{saved['port']}"
        return {
            "published": matches(self.config(), name, saved["port"]),
            "endpoint": f"https://{name}/mcp",
        }

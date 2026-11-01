"""Put the desktop behind Cloudflare Access and a Cloudflare Tunnel.

Runs on the host as root. The API token is typed at a prompt once and kept in
/etc/romper/secrets/. Every resource romper creates is recorded in
/etc/romper/cloudflare.json, so uninstall deletes those and never one it reused.
"""

import json
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path

from romper.config import Config
from romper.provision import host

API_ROOT = "https://api.cloudflare.com/client/v4"
STATE = host.ETC / "cloudflare.json"
TUNNEL_TOKEN = host.SECRETS / "tunnel-token"
API_TOKEN = "cloudflare-api-token"
TOKEN_PERMISSIONS = (
    "Zone Read, DNS Edit, Cloudflare Tunnel Edit, Access Apps and Policies Edit, "
    "and Access Organizations, Identity Providers and Groups Edit"
)
# Deleted by `romper uninstall --cloudflare` when romper created them, in this order.
# The Zero Trust organization and the one-time PIN login are never deleted:
# they belong to the whole account, and other Access apps may use them.
DELETABLE = ("dns_record", "tunnel", "access_app")


class CloudflareError(RuntimeError):
    pass


def require(condition: object, message: str) -> None:
    if not condition:
        raise CloudflareError(message)


class Api:
    """A small client for the Cloudflare v4 API. It never prints the token."""

    def __init__(self, token: str, opener: Callable = urllib.request.urlopen):
        self._token = token
        self._open = opener

    def request(self, method: str, path: str, body=None, query=None, missing_ok=False):
        url = API_ROOT + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self._token}")
        request.add_header("Content-Type", "application/json")
        try:
            with self._open(request, timeout=30) as response:
                payload = json.load(response)
        except urllib.error.HTTPError as error:
            if missing_ok and error.code == 404:
                return None
            raise CloudflareError(
                f"Cloudflare refused {method} {path}: HTTP {error.code} {_errors(error)}"
            ) from None
        except (urllib.error.URLError, TimeoutError) as error:
            raise CloudflareError(
                f"Cloudflare request {method} {path} failed: {error}"
            ) from None
        if not payload.get("success"):
            raise CloudflareError(
                f"Cloudflare refused {method} {path}: {_messages(payload)}"
            )
        return payload

    def get(self, path, query=None, missing_ok=False):
        payload = self.request("GET", path, query=query, missing_ok=missing_ok)
        return None if payload is None else payload.get("result")

    def list(self, path, query=None) -> list:
        results, page = [], 1
        while True:
            params = {**(query or {}), "page": page, "per_page": 50}
            payload = self.request("GET", path, query=params)
            results += payload.get("result") or []
            pages = (payload.get("result_info") or {}).get("total_pages") or 1
            if page >= pages:
                return results
            page += 1

    def send(self, method, path, body=None, missing_ok=False):
        payload = self.request(method, path, body, missing_ok=missing_ok)
        return None if payload is None else payload.get("result")


def _messages(payload: dict) -> str:
    errors = payload.get("errors") or []
    return (
        "; ".join(f"{e.get('code')}: {e.get('message')}" for e in errors) or "no reason"
    )


def _errors(error: urllib.error.HTTPError) -> str:
    try:
        return _messages(json.load(error))
    except (json.JSONDecodeError, ValueError, AttributeError):
        return ""


def app_name(config: Config) -> str:
    return f"romper {config.hostname}"


def tunnel_name(config: Config) -> str:
    return "romper-" + config.hostname.replace(".", "-")


def desired_policy(config: Config, otp_id: str) -> dict:
    return {
        "name": "romper owner",
        "decision": "allow",
        "include": [{"email": {"email": config.email}}],
        "exclude": [],
        "require": [{"login_method": {"id": otp_id}}],
        "precedence": 1,
    }


def desired_app(config: Config, otp_id: str) -> dict:
    return {
        "name": app_name(config),
        "type": "self_hosted",
        "domain": config.hostname,
        "destinations": [{"type": "public", "uri": config.hostname}],
        "session_duration": "24h",
        "allowed_idps": [otp_id],
        "auto_redirect_to_identity": True,
        "app_launcher_visible": False,
        "policies": [desired_policy(config, otp_id)],
    }


def desired_ingress(config: Config, team: str, aud: str) -> list[dict]:
    return [
        {
            "hostname": config.hostname,
            "path": r"^/romper(?:/.*)?$",
            "service": f"http://127.0.0.1:{config.web_port}",
            "originRequest": {
                "access": {"required": True, "teamName": team, "audTag": [aud]}
            },
        },
        {
            "hostname": config.hostname,
            "service": f"http://127.0.0.1:{config.stream_port}",
            "originRequest": {
                "access": {"required": True, "teamName": team, "audTag": [aud]}
            },
        },
        {"service": "http_status:404"},
    ]


def _ingress(response) -> list:
    config = (response or {}).get("config") or {}
    require(isinstance(config, dict), "the tunnel configuration is not an object")
    rules = config.get("ingress") or []
    require(
        isinstance(rules, list) and all(isinstance(rule, dict) for rule in rules),
        "the tunnel ingress is not a list of rules",
    )
    return rules


def _same_rules(current: list, wanted: list) -> bool:
    def strip(rules):
        return [{k: v for k, v in r.items() if v not in ({}, None)} for r in rules]

    return strip(current) == strip(wanted)


def _covers(app: dict, hostname: str) -> bool:
    uris = [d.get("uri", "") for d in app.get("destinations") or []]
    return app.get("domain") == hostname or any(
        u == hostname or u.startswith(hostname + "/") for u in uris
    )


class Provisioner:
    def __init__(
        self,
        api: Api,
        config: Config,
        *,
        state_path: Path = STATE,
        token_path: Path = TUNNEL_TOKEN,
    ):
        self.api = api
        self.config = config
        self.state_path = state_path
        self.token_path = token_path
        self.state = host.read_json(state_path)
        recorded = self.state.get("hostname")
        require(
            recorded in (None, config.hostname),
            f"this host is set up for {recorded}, not {config.hostname}. "
            "Run romper uninstall --cloudflare first.",
        )
        self.state.setdefault("created", {})

    def save(self, **changes) -> None:
        self.state.update(changes)
        host.write_json(self.state_path, self.state)

    def mark(self, kind: str, resource_id: str, created: bool) -> None:
        if self.state.get(f"{kind}_id") != resource_id:
            self.state["created"][kind] = created
        elif created:
            self.state["created"][kind] = True
        self.save(**{f"{kind}_id": resource_id})

    def owned(self, kind: str, resource_id: str) -> bool:
        return self.state.get(f"{kind}_id") == resource_id and bool(
            self.state["created"].get(kind)
        )

    def zone(self) -> tuple[str, str]:
        zones = self.api.list("/zones", {"name": self.config.zone})
        zones = [z for z in zones if z.get("name") == self.config.zone]
        require(
            len(zones) == 1, f"the API token cannot see the zone {self.config.zone}"
        )
        zone_id = zones[0]["id"]
        account = (zones[0].get("account") or {}).get("id")
        require(account, "Cloudflare did not say which account owns the zone")
        for key, value in (("zone_id", zone_id), ("account_id", account)):
            require(
                self.state.get(key) in (None, value),
                f"this host's records name another {key.split('_')[0]}",
            )
        self.save(hostname=self.config.hostname, zone_id=zone_id, account_id=account)
        return account, zone_id

    def organization(self, account: str) -> str:
        path = f"/accounts/{account}/access/organizations"
        org = self.api.get(path, missing_ok=True)
        if not (org and org.get("auth_domain")):
            label = self.config.zone.split(".")[0]
            org = self.api.send(
                "POST",
                path,
                {"name": label, "auth_domain": f"{label}.cloudflareaccess.com"},
            )
            self.state["created"]["organization"] = True
        domain = (org or {}).get("auth_domain", "")
        require(domain.endswith(".cloudflareaccess.com"), "no Zero Trust team domain")
        self.save(team_domain=domain)
        return domain.split(".")[0]

    def otp(self, account: str) -> str:
        path = f"/accounts/{account}/access/identity_providers"
        found = [p for p in self.api.list(path) if p.get("type") == "onetimepin"]
        require(len(found) <= 1, "the account has more than one one-time PIN login")
        if found:
            provider, created = found[0], False
        else:
            body = {"name": "One-time PIN", "type": "onetimepin", "config": {}}
            provider, created = self.api.send("POST", path, body), True
        require(provider and provider.get("id"), "Cloudflare gave no one-time PIN ID")
        self.mark("otp_idp", provider["id"], created)
        return provider["id"]

    def access_app(self, account: str, otp_id: str) -> str:
        """Create or reuse the Access app, check it, and return its AUD tag."""
        path = f"/accounts/{account}/access/apps"
        apps = [a for a in self.api.list(path) if _covers(a, self.config.hostname)]
        require(len(apps) <= 1, f"several Access apps cover {self.config.hostname}")
        wanted = desired_app(self.config, otp_id)
        if apps:
            app = apps[0]
            mine = app.get("id") == self.state.get("access_app_id")
            require(
                mine or app.get("name") == app_name(self.config),
                f"an Access app that romper did not create covers {self.config.hostname}",
            )
            self.mark("access_app", app["id"], False)
            if self.owned("access_app", app["id"]) and not self.access_ok(
                account, app["id"], otp_id
            ):
                self.api.send("PUT", f"{path}/{app['id']}", wanted)
        else:
            app = self.api.send("POST", path, wanted)
            require(app and app.get("id"), "Cloudflare gave no Access app ID")
            self.mark("access_app", app["id"], True)
        return self.verify_access(account, app["id"], otp_id)

    def app_policies(self, account: str, app: dict) -> list:
        if isinstance(app.get("policies"), list):
            return app["policies"]
        path = f"/accounts/{account}/access/apps/{app['id']}/policies"
        return self.api.list(path)

    def access_ok(self, account: str, app_id: str, otp_id: str) -> bool:
        try:
            self.verify_access(account, app_id, otp_id)
        except CloudflareError:
            return False
        return True

    def verify_access(self, account: str, app_id: str, otp_id: str) -> str:
        """Read the Access app back and check it admits only the owner's email."""
        app = self.api.get(f"/accounts/{account}/access/apps/{app_id}")
        hostname = self.config.hostname
        require(
            app and app.get("type") == "self_hosted" and app.get("domain") == hostname,
            f"the Access app does not protect {hostname}",
        )
        require(
            app.get("destinations") == [{"type": "public", "uri": hostname}],
            f"the Access app must cover all of {hostname} with no other destinations",
        )
        require(
            app.get("allowed_idps") == [otp_id],
            "the Access app must allow only the one-time PIN login",
        )
        policies = self.app_policies(account, app)
        wanted = desired_policy(self.config, otp_id)
        require(
            len(policies) == 1
            and policies[0].get("decision") == "allow"
            and policies[0].get("include") == wanted["include"]
            and not policies[0].get("exclude")
            and policies[0].get("require") == wanted["require"],
            f"the Access policy must admit only {self.config.email} by one-time PIN",
        )
        aud = app.get("aud")
        require(isinstance(aud, str) and aud, "the Access app has no AUD tag")
        self.save(aud=aud)
        return aud

    def tunnel(self, account: str, team: str, aud: str) -> str:
        base = f"/accounts/{account}/cfd_tunnel"
        name = tunnel_name(self.config)
        query = {"name": name, "is_deleted": "false"}
        tunnels = [t for t in self.api.list(base, query) if t.get("name") == name]
        require(len(tunnels) <= 1, f"several tunnels are named {name}")
        if tunnels:
            tunnel = tunnels[0]
            require(
                tunnel.get("config_src") == "cloudflare",
                f"the tunnel {name} is not managed from the Cloudflare dashboard",
            )
            self.mark("tunnel", tunnel["id"], False)
        else:
            body = {"name": name, "config_src": "cloudflare"}
            tunnel = self.api.send("POST", base, body)
            require(tunnel and tunnel.get("id"), "Cloudflare gave no tunnel ID")
            self.mark("tunnel", tunnel["id"], True)
        tunnel_id = tunnel["id"]
        self.save(tunnel_name=name)
        config_path = f"{base}/{tunnel_id}/configurations"
        wanted = desired_ingress(self.config, team, aud)
        current = _ingress(self.api.get(config_path, missing_ok=True))
        if not _same_rules(current, wanted):
            require(
                self.owned("tunnel", tunnel_id)
                or _same_rules(current, [])
                or _same_rules(current, wanted[-1:]),
                f"the tunnel {name} already routes traffic elsewhere; romper will not change it",
            )
            self.api.send("PUT", config_path, {"config": {"ingress": wanted}})
        self.verify_ingress(account, tunnel_id, team, aud)
        token = self.api.get(f"{base}/{tunnel_id}/token")
        require(isinstance(token, str) and token, "Cloudflare gave no tunnel token")
        host.write_private(self.token_path, token.encode() + b"\n")
        return tunnel_id

    def verify_ingress(self, account: str, tunnel_id: str, team: str, aud: str) -> None:
        """Read the tunnel's ingress back: Access is required with this app's AUD."""
        path = f"/accounts/{account}/cfd_tunnel/{tunnel_id}/configurations"
        rules = _ingress(self.api.get(path))
        wanted = desired_ingress(self.config, team, aud)
        require(_same_rules(rules, wanted), "the tunnel ingress read back differs")

    def dns(self, zone: str, tunnel_id: str) -> str:
        path = f"/zones/{zone}/dns_records"
        target = f"{tunnel_id}.cfargotunnel.com"
        records = self.api.list(path, {"name": self.config.hostname})
        require(
            len(records) <= 1, f"several DNS records exist for {self.config.hostname}"
        )
        if records:
            record = records[0]
            require(
                record.get("type") == "CNAME"
                and record.get("content") == target
                and record.get("proxied") is True,
                f"a DNS record that romper did not create uses {self.config.hostname}",
            )
            self.mark("dns_record", record["id"], False)
        else:
            body = {
                "type": "CNAME",
                "name": self.config.hostname,
                "content": target,
                "proxied": True,
                "comment": "romper desktop",
            }
            record = self.api.send("POST", path, body)
            require(record and record.get("id"), "Cloudflare gave no DNS record ID")
            self.mark("dns_record", record["id"], True)
        back = self.api.get(f"{path}/{record['id']}")
        require(
            back
            and back.get("type") == "CNAME"
            and back.get("content") == target
            and back.get("proxied") is True,
            "the DNS record read back differs",
        )
        return record["id"]

    def check(self) -> dict:
        """Read the Access app and the tunnel ingress back; change nothing."""
        for key in ("account_id", "access_app_id", "tunnel_id", "otp_idp_id"):
            require(self.state.get(key), f"this host has no recorded {key}; run setup")
        account = self.state["account_id"]
        organization = self.api.get(f"/accounts/{account}/access/organizations") or {}
        team_domain = organization.get("auth_domain", "")
        require(
            team_domain.endswith(".cloudflareaccess.com"),
            "no Zero Trust team domain",
        )
        app = self.api.get(
            f"/accounts/{account}/access/apps/{self.state['access_app_id']}"
        )
        path = (
            f"/accounts/{account}/cfd_tunnel/{self.state['tunnel_id']}/configurations"
        )
        rules = _ingress(self.api.get(path))
        desktop = [
            rule
            for rule in rules
            if rule.get("hostname") == self.config.hostname and not rule.get("path")
        ]
        usage = [
            rule
            for rule in rules
            if rule.get("hostname") == self.config.hostname
            and rule.get("path") == r"^/romper(?:/.*)?$"
        ]
        require(
            len(desktop) == len(usage) == 1,
            "the tunnel must route both the desktop and /romper/ pages",
        )
        require(
            _same_rules(
                rules,
                desired_ingress(
                    self.config,
                    team_domain.removesuffix(".cloudflareaccess.com"),
                    (app or {}).get("aud"),
                ),
            ),
            "the tunnel ingress read back differs",
        )
        access = (desktop[0].get("originRequest") or {}).get("access") or {}
        usage_access = (usage[0].get("originRequest") or {}).get("access") or {}
        policies = self.app_policies(
            account, app or {"id": self.state["access_app_id"]}
        )
        require(
            len(policies) == 1 and policies[0].get("decision") == "allow",
            "the Access policy must be a single allow policy",
        )
        emails = [
            rule.get("email", {}).get("email")
            for policy in policies
            for rule in policy.get("include") or []
        ]
        return {
            "hostname": self.config.hostname,
            "team_domain": team_domain,
            "access_app_domain": (app or {}).get("domain"),
            "access_app_aud": (app or {}).get("aud"),
            "tunnel_access_aud": access.get("audTag"),
            "tunnel_access_required": access.get("required"),
            "tunnel_service": desktop[0].get("service"),
            "usage_service": usage[0].get("service"),
            "usage_path": usage[0].get("path"),
            "usage_access_aud": usage_access.get("audTag"),
            "usage_access_required": usage_access.get("required"),
            "policy_emails": emails,
            "allowed_idps_only_otp": (app or {}).get("allowed_idps")
            == [self.state["otp_idp_id"]],
        }

    def run(self) -> dict:
        account, zone = self.zone()
        team = self.organization(account)
        otp_id = self.otp(account)
        aud = self.access_app(account, otp_id)
        tunnel_id = self.tunnel(account, team, aud)
        self.dns(zone, tunnel_id)
        return self.state


def delete_created(api: Api, state: dict) -> list[str]:
    """Delete what romper created, newest first, and return what was deleted."""
    account, zone = state.get("account_id"), state.get("zone_id")
    created = state.get("created") or {}
    paths = {
        "dns_record": f"/zones/{zone}/dns_records/{state.get('dns_record_id')}",
        "tunnel": f"/accounts/{account}/cfd_tunnel/{state.get('tunnel_id')}",
        "access_app": f"/accounts/{account}/access/apps/{state.get('access_app_id')}",
    }
    deleted = []
    for kind in DELETABLE:
        if not (created.get(kind) and state.get(f"{kind}_id")):
            continue
        if kind == "tunnel":
            api.send("DELETE", paths[kind] + "/connections", missing_ok=True)
        api.send("DELETE", paths[kind], missing_ok=True)
        deleted.append(kind)
    return deleted

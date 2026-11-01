import copy
import json

import pytest

from romper.config import Config
from romper.provision import cloudflare
from romper.provision.cloudflare import CloudflareError, Provisioner

ACCOUNT = "/accounts/acct"
CONFIG = Config(
    hostname="romper.example.com",
    zone="example.com",
    email="you@example.com",
    agent_root=False,
    max_width=3840,
    max_height=2160,
    stream_port=8780,
    tunnel_metrics_port=8781,
)


class FakeApi:
    """An in-memory Cloudflare that answers the calls the provisioner makes."""

    def __init__(self):
        self.calls = []
        self.org = {"auth_domain": "team.cloudflareaccess.com"}
        self.idps = [{"id": "otp", "type": "onetimepin"}]
        self.apps = {}
        self.tunnels = {}
        self.ingress = {}
        self.records = {}
        self.ids = 0

    def new_id(self, kind):
        self.ids += 1
        return f"{kind}-{self.ids}"

    def get(self, path, query=None, missing_ok=False):
        self.calls.append(("GET", path))
        if path == f"{ACCOUNT}/access/organizations":
            return copy.deepcopy(self.org)
        if path.startswith(f"{ACCOUNT}/access/apps/"):
            return copy.deepcopy(self.apps[path.rsplit("/", 1)[1]])
        if path.endswith("/configurations"):
            tunnel = path.split("/")[-2]
            rules = self.ingress.get(tunnel)
            return {"config": None if rules is None else {"ingress": rules}}
        if path.endswith("/token"):
            return "tunnel-token-value"
        if "/dns_records/" in path:
            return copy.deepcopy(self.records[path.rsplit("/", 1)[1]])
        raise AssertionError(path)

    def list(self, path, query=None):
        self.calls.append(("LIST", path))
        if path == "/zones":
            return [{"id": "zone", "name": "example.com", "account": {"id": "acct"}}]
        if path.endswith("/identity_providers"):
            return copy.deepcopy(self.idps)
        if path.endswith("/access/apps"):
            return copy.deepcopy(list(self.apps.values()))
        if path.endswith("/cfd_tunnel"):
            return [t for t in self.tunnels.values() if t["name"] == query["name"]]
        if path.endswith("/dns_records"):
            return [r for r in self.records.values() if r["name"] == query["name"]]
        raise AssertionError(path)

    def send(self, method, path, body=None, missing_ok=False):
        self.calls.append((method, path))
        if method == "POST" and path.endswith("/access/apps"):
            app = {**copy.deepcopy(body), "id": self.new_id("app"), "aud": "aud-tag"}
            app["policies"] = [{**p, "id": "policy"} for p in app["policies"]]
            self.apps[app["id"]] = app
            return app
        if method == "PUT" and "/access/apps/" in path:
            app_id = path.rsplit("/", 1)[1]
            self.apps[app_id] = {**copy.deepcopy(body), "id": app_id, "aud": "aud-tag"}
            return self.apps[app_id]
        if method == "POST" and path.endswith("/cfd_tunnel"):
            tunnel = {**body, "id": self.new_id("tunnel")}
            self.tunnels[tunnel["id"]] = tunnel
            return tunnel
        if method == "PUT" and path.endswith("/configurations"):
            self.ingress[path.split("/")[-2]] = copy.deepcopy(body["config"]["ingress"])
            return {}
        if method == "POST" and path.endswith("/dns_records"):
            record = {**body, "id": self.new_id("record")}
            self.records[record["id"]] = record
            return record
        if method == "DELETE":
            return {}
        raise AssertionError((method, path))


@pytest.fixture
def api():
    return FakeApi()


@pytest.fixture
def paths(tmp_path):
    return {
        "state_path": tmp_path / "cloudflare.json",
        "token_path": tmp_path / "token",
    }


def provision(api, paths, config=CONFIG):
    return Provisioner(api, config, **paths).run()


def writes(api):
    return [call for call in api.calls if call[0] in ("POST", "PUT", "DELETE")]


def test_first_run_creates_and_records_every_resource(api, paths):
    state = provision(api, paths)
    assert state["created"] == {
        "otp_idp": False,
        "access_app": True,
        "tunnel": True,
        "dns_record": True,
    }
    assert json.loads(paths["state_path"].read_text()) == state
    assert paths["token_path"].read_text() == "tunnel-token-value\n"
    assert oct(paths["token_path"].stat().st_mode & 0o777) == "0o600"


def test_access_is_verified_before_any_dns_record_exists(api, paths):
    provision(api, paths)
    app_read = api.calls.index(("GET", f"{ACCOUNT}/access/apps/app-1"))
    dns_create = api.calls.index(("POST", "/zones/zone/dns_records"))
    assert app_read < dns_create


def test_tunnel_requires_the_access_token_of_this_app(api, paths):
    state = provision(api, paths)
    [usage, desktop, fallback] = api.ingress[state["tunnel_id"]]
    assert usage["path"] == r"^/romper(?:/.*)?$"
    assert usage["service"] == "http://127.0.0.1:8783"
    assert desktop["service"] == "http://127.0.0.1:8780"
    assert "path" not in desktop
    access = {
        "required": True,
        "teamName": "team",
        "audTag": ["aud-tag"],
    }
    assert usage["originRequest"]["access"] == access
    assert desktop["originRequest"]["access"] == access
    assert fallback == {"service": "http_status:404"}


def test_second_run_reuses_everything_and_writes_nothing(api, paths):
    first = provision(api, paths)
    before = len(writes(api))
    second = provision(api, paths)
    assert writes(api)[before:] == []
    assert second == first


def reused_app(api, **changes):
    """An app with romper's name that this host has no record of creating."""
    app = cloudflare.desired_app(CONFIG, "otp")
    app["policies"] = [{**p, "id": "policy"} for p in app["policies"]]
    api.apps["reused"] = {**app, "id": "reused", "aud": "aud-tag", **changes}


def test_a_reused_app_that_matches_is_kept_and_not_marked_created(api, paths):
    reused_app(api)
    state = provision(api, paths)
    assert state["access_app_id"] == "reused"
    assert state["created"]["access_app"] is False
    assert not [c for c in writes(api) if "/access/apps" in c[1]]


def test_a_loosened_policy_on_a_reused_app_stops_before_dns(api, paths):
    reused_app(api, policies=[{"decision": "allow", "include": [{"everyone": {}}]}])
    with pytest.raises(CloudflareError, match="Access policy"):
        provision(api, paths)
    assert api.records == {}
    assert not [c for c in writes(api) if "/access/apps" in c[1]]


def test_a_public_path_on_a_reused_app_stops_before_dns(api, paths):
    destinations = [
        {"type": "public", "uri": CONFIG.hostname},
        {"type": "public", "uri": CONFIG.hostname + "/open"},
    ]
    reused_app(api, destinations=destinations)
    with pytest.raises(CloudflareError, match="no other destinations"):
        provision(api, paths)
    assert api.records == {}


def test_romper_repairs_its_own_app_when_the_policy_drifts(api, paths):
    state = provision(api, paths)
    api.apps[state["access_app_id"]]["policies"][0]["include"] = [{"everyone": {}}]
    provision(api, paths)
    policy = api.apps[state["access_app_id"]]["policies"][0]
    assert policy["include"] == [{"email": {"email": "you@example.com"}}]


def test_an_unrelated_access_app_on_the_hostname_is_left_alone(api, paths):
    api.apps["theirs"] = {
        "id": "theirs",
        "name": "someone else's app",
        "domain": CONFIG.hostname,
    }
    with pytest.raises(CloudflareError, match="did not create"):
        provision(api, paths)
    assert writes(api) == []


def test_an_unrelated_dns_record_is_never_replaced(api, paths):
    api.records["theirs"] = {
        "id": "theirs",
        "name": CONFIG.hostname,
        "type": "A",
        "content": "192.0.2.1",
        "proxied": False,
    }
    with pytest.raises(CloudflareError, match="DNS record that romper did not create"):
        provision(api, paths)
    assert list(api.records) == ["theirs"]


def test_a_tunnel_routing_elsewhere_is_not_rewritten(api, paths):
    api.tunnels["theirs"] = {
        "id": "theirs",
        "name": cloudflare.tunnel_name(CONFIG),
        "config_src": "cloudflare",
    }
    api.ingress["theirs"] = [{"hostname": "x.example.com", "service": "http://x"}]
    with pytest.raises(CloudflareError, match="routes traffic elsewhere"):
        provision(api, paths)
    assert api.records == {}


def test_a_host_set_up_for_another_hostname_refuses(api, paths):
    provision(api, paths)
    other = Config(**{**CONFIG.__dict__, "hostname": "other.example.com"})
    with pytest.raises(CloudflareError, match="set up for romper.example.com"):
        Provisioner(api, other, **paths)


def test_delete_removes_only_what_romper_created(api, paths):
    state = provision(api, paths)
    state["created"]["tunnel"] = False
    deleted = cloudflare.delete_created(api, state)
    assert deleted == ["dns_record", "access_app"]
    deletes = [path for method, path in api.calls if method == "DELETE"]
    assert deletes == [
        f"/zones/zone/dns_records/{state['dns_record_id']}",
        f"{ACCOUNT}/access/apps/{state['access_app_id']}",
    ]


def test_api_errors_name_the_call_but_never_the_token():
    def opener(request, timeout):
        raise cloudflare.urllib.error.URLError("unreachable")

    api = cloudflare.Api("secret-token-value", opener=opener)
    with pytest.raises(CloudflareError) as error:
        api.get("/zones")
    assert "GET /zones" in str(error.value)
    assert "secret-token-value" not in str(error.value)


def test_check_reads_access_and_ingress_back_without_writing(api, paths):
    provision(api, paths)
    before = len(writes(api))
    facts = Provisioner(api, CONFIG, **paths).check()
    assert writes(api)[before:] == []
    assert facts["access_app_aud"] == "aud-tag"
    assert facts["tunnel_access_aud"] == ["aud-tag"]
    assert facts["tunnel_access_required"] is True
    assert facts["tunnel_service"] == "http://127.0.0.1:8780"
    assert facts["usage_service"] == "http://127.0.0.1:8783"
    assert facts["usage_access_required"] is True
    assert facts["usage_access_aud"] == ["aud-tag"]
    assert facts["policy_emails"] == ["you@example.com"]
    assert facts["allowed_idps_only_otp"] is True
    assert facts["team_domain"] == "team.cloudflareaccess.com"
    assert facts["access_app_domain"] == CONFIG.hostname


def test_check_rejects_bypass_even_when_the_owner_policy_allows_otp(api, paths):
    state = provision(api, paths)
    policies = api.apps[state["access_app_id"]]["policies"]
    api.apps[state["access_app_id"]]["policies"] = [
        {"decision": "bypass", "include": [{"everyone": {}}]},
        *policies,
    ]

    with pytest.raises(CloudflareError, match="Access policy"):
        Provisioner(api, CONFIG, **paths).check()


@pytest.mark.parametrize("index", [0, 1])
def test_ingress_readback_rejects_access_drift_on_either_origin(api, paths, index):
    state = provision(api, paths)
    api.ingress[state["tunnel_id"]][index]["originRequest"]["access"]["required"] = (
        False
    )
    with pytest.raises(CloudflareError, match="ingress read back differs"):
        Provisioner(api, CONFIG, **paths).verify_ingress(
            "acct", state["tunnel_id"], "team", "aud-tag"
        )


def test_check_rejects_a_missing_usage_route(api, paths):
    state = provision(api, paths)
    api.ingress[state["tunnel_id"]].pop(0)
    with pytest.raises(CloudflareError, match="both the desktop"):
        Provisioner(api, CONFIG, **paths).check()


def test_check_rejects_a_shadow_route_before_usage(api, paths):
    state = provision(api, paths)
    api.ingress[state["tunnel_id"]].insert(
        0,
        {
            "hostname": CONFIG.hostname,
            "path": "/romper/usage",
            "service": "http://127.0.0.1:9999",
        },
    )
    with pytest.raises(CloudflareError, match="ingress read back differs"):
        Provisioner(api, CONFIG, **paths).check()


def test_romper_adds_usage_to_its_existing_desktop_tunnel(api, paths):
    state = provision(api, paths)
    api.ingress[state["tunnel_id"]].pop(0)
    provision(api, paths)
    assert api.ingress[state["tunnel_id"]] == cloudflare.desired_ingress(
        CONFIG, "team", "aud-tag"
    )


def test_unrecorded_desktop_tunnel_cannot_be_extended(api, paths):
    api.tunnels["theirs"] = {
        "id": "theirs",
        "name": cloudflare.tunnel_name(CONFIG),
        "config_src": "cloudflare",
    }
    api.ingress["theirs"] = cloudflare.desired_ingress(CONFIG, "team", "aud-tag")[1:]
    with pytest.raises(CloudflareError, match="routes traffic elsewhere"):
        provision(api, paths)
    assert not any(
        method == "PUT" and path.endswith("/configurations")
        for method, path in api.calls
    )

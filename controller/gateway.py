"""Single-host Compose routing and exact Cloudflare DNS reconciliation."""
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import time
import uuid
from collections import defaultdict
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PATH = re.compile(r"/(?:[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*)?")
DOCKER = "http://docker-reader:2375/containers/json?all=1"
TOKEN_FILE = Path("/run/secrets/cloudflare_dns")
STATE = Path("/state/claims.json")
ROUTES = Path("/routes/gateway.yml")  # JSON is also valid YAML.
POLL = 3
DNS_RETRY = 15
DNS_REFRESH = 60
GRACE = 60


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


HTTP = build_opener(ProxyHandler({}), NoRedirect())


def request(url, method="GET", token=None, body=None):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    try:
        req = Request(url, None if body is None else json.dumps(body).encode(), headers, method=method)
        with HTTP.open(req, timeout=8) as response:
            return json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}") from None
    except (OSError, ValueError):
        raise RuntimeError("request failed or returned invalid JSON") from None


def write_atomic(path, data, mode):
    draft = path.with_name("." + path.name + ".tmp")
    with draft.open("w") as handle:
        os.fchmod(handle.fileno(), mode)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    draft.replace(path)


class DNS:
    def __init__(self, zone_id, tunnel):
        if not re.fullmatch(r"[a-f0-9]{32}", zone_id):
            raise ValueError("GATEWAY_CF_ZONE_ID must be a Cloudflare Zone ID")
        self.target = str(uuid.UUID(tunnel)) + ".cfargotunnel.com"
        self.url = "https://api.cloudflare.com/client/v4/zones/" + zone_id + "/dns_records"

    def api(self, method, suffix="", body=None):
        token = TOKEN_FILE.read_text().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", token):
            raise RuntimeError("invalid DNS token file")
        response = request(self.url + suffix, method, token, body)
        if not isinstance(response, dict) or response.get("success") is not True:
            raise RuntimeError("Cloudflare rejected the DNS request")
        return response["result"], response.get("result_info", {})

    def matches(self, record):
        return (record["type"] == "CNAME" and record.get("proxied") is True
                and record["content"].lower().rstrip(".") == self.target)

    def reconcile(self, host, claim, active, adopt=False):
        rows, info = self.api("GET", "?" + urlencode({"name.exact": host, "per_page": 100}))
        if not isinstance(rows, list) or info.get("total_pages", 1) not in (0, 1):
            raise RuntimeError("unexpected DNS listing")
        rows = [row for row in rows if row["name"].lower().rstrip(".") == host]
        marker = "compose-gateway:" + claim["id"]
        own = [row for row in rows if row.get("comment") == marker]
        if len(own) > 1 or any(not self.matches(row) for row in own):
            raise RuntimeError("managed record no longer matches the tunnel; refusing to change it")
        if own:
            ref = own[0]["id"]
            if not re.fullmatch(r"[a-f0-9]{32}", ref):
                raise RuntimeError("invalid DNS record ID")
            if not active:
                self.api("DELETE", "/" + ref)
                print(f"DNS removed {host}")
            return
        if not active:
            return  # Manual records are never deleted, including on teardown.
        if rows:
            # One-off migration, only for a matching tunnel CNAME with no existing owner.
            if (adopt and len(rows) == 1 and self.matches(rows[0]) and not rows[0].get("comment")
                    and re.fullmatch(r"[a-f0-9]{32}", rows[0]["id"])):
                self.api("PATCH", "/" + rows[0]["id"], {"comment": marker})
                print(f"DNS adopted {host}")
                return
            raise RuntimeError("exact DNS name already exists and is not owned by this claim")
        self.api("POST", body={"name": host, "type": "CNAME", "content": self.target,
                               "proxied": True, "ttl": 1, "comment": marker})
        print(f"DNS created {host}")


class Gateway:
    def __init__(self):
        self.domain = os.environ["GATEWAY_DOMAIN"].strip().lower()
        if "." not in self.domain or not all(LABEL.fullmatch(x) for x in self.domain.split(".")):
            raise ValueError("invalid GATEWAY_DOMAIN")
        self.static = {self.domain} | {x.strip().lower() for x in os.getenv("GATEWAY_STATIC_HOSTS", "").split(",") if x.strip()}
        if not all(self.valid_host(h) for h in self.static):
            raise ValueError("invalid static hostname")
        self.network = os.getenv("GATEWAY_NETWORK", "gateway_net")
        self.zone_id = os.getenv("GATEWAY_CF_ZONE_ID", "").strip()
        self.dns = DNS(self.zone_id, os.environ["TUNNEL_ID"]) if self.zone_id else None
        self.adopt = dict(item.split("=", 1) for item in os.getenv("GATEWAY_ADOPT", "").split(",") if item)
        state = json.loads(STATE.read_text()) if STATE.exists() else {"domain": self.domain, "zone": self.zone_id, "claims": {}}
        if state.get("domain") != self.domain or state.get("zone") != self.zone_id:
            raise ValueError("state belongs to another domain or DNS mode")
        self.claims = state["claims"]
        self.dns_checks = {}
        self.reported = set()
        self.rendered = None

    def valid_host(self, candidate):
        return candidate == self.domain or (candidate.endswith("." + self.domain)
                and LABEL.fullmatch(candidate[:-(len(self.domain) + 1)]) is not None)

    def discover(self, containers):
        if not isinstance(containers, list):
            raise RuntimeError("invalid Docker snapshot")
        present = set()
        offers = defaultdict(lambda: defaultdict(set))
        for container in containers:
            labels = container.get("Labels") or {}
            project = labels.get("com.docker.compose.project")
            service = labels.get("com.docker.compose.service")
            if not project or labels.get("com.docker.compose.oneoff", "").lower() == "true":
                continue
            present.add(project)
            if not service or not labels.get("gateway.host"):
                continue
            nb = (container.get("NetworkSettings") or {}).get("Networks") or {}
            if self.network not in nb:
                continue
            path = labels.get("gateway.path", "/")
            raw_port = labels.get("gateway.port", "")
            if not PATH.fullmatch(path) or not re.fullmatch(r"[0-9]{1,5}", raw_port) or not 1 <= int(raw_port) <= 65535:
                continue
            port = int(raw_port)
            backend = None
            if container.get("State") == "running":
                endpoint = nb[self.network]
                ip = endpoint.get("IPAddress") or endpoint.get("GlobalIPv6Address")
                if ip:
                    ip = ipaddress.ip_address(ip)
                    backend = f"http://{'[' + str(ip) + ']' if ip.version == 6 else str(ip)}:{port}"
            for host in {h.strip().lower() for h in labels["gateway.host"].split(",")}:
                if self.valid_host(host) and (host in self.static or (self.dns and path == "/")):
                    backends = offers[host + path][(project, service)]
                    if backend:
                        backends.add(backend)
        return present, offers

    def save(self):
        write_atomic(STATE, json.dumps({"domain": self.domain, "zone": self.zone_id, "claims": self.claims}, sort_keys=True) + "\n", 0o600)

    def publish(self, active):
        routers, services = {}, {}
        for key, backends in sorted(active.items()):
            host, rest = key.split("/", 1)
            path = "/" + rest
            name = "app-" + hashlib.sha256(key.encode()).hexdigest()[:20]
            rule = f"Host(`{host}`)"
            if path != "/":
                rule += f" && (Path(`{path}`) || PathPrefix(`{path}/`))"
            routers[name] = {"entryPoints": ["web"], "rule": rule, "priority": len(path), "service": name}
            services[name] = {"loadBalancer": {"servers": [{"url": url} for url in sorted(backends)]}}
        config = {"http": {"routers": routers, "services": services}} if routers else {}
        rendered = json.dumps(config, sort_keys=True) + "\n"
        if self.rendered != rendered:
            write_atomic(ROUTES, rendered, 0o644)
            self.rendered = rendered

    def reconcile(self, containers, now):
        present, offers = self.discover(containers)
        notices = set()
        changed = False
        active = {}
        for key, groups in offers.items():
            if key not in self.claims and len(groups) == 1:
                (project, service), = groups
                self.claims[key] = {"project": project, "service": service, "id": uuid.uuid4().hex, "down_since": None}
                changed = True
            if len(groups) > 1 or (key in self.claims and any(list(owner) != [self.claims[key]["project"], self.claims[key]["service"]] for owner in groups)):
                notices.add(f"Duplicate claim for {key}; refusing the competing routes")
        for key, claim in self.claims.items():
            owner = (claim["project"], claim["service"])
            backends = offers.get(key, {}).get(owner, set())
            before = claim["down_since"]
            if backends:
                active[key] = backends
                claim["down_since"] = None
            elif before is None or before > now:
                claim["down_since"] = now
            if before != claim["down_since"]:
                changed = True
        if changed:
            self.save()  # Persist ownership before touching external DNS.
        self.publish(active)
        for key, claim in list(self.claims.items()):
            host = key.split("/", 1)[0]
            down = key not in active
            expired = down and now - claim["down_since"] >= GRACE
            releasing = expired and claim["project"] not in present
            if self.dns and host not in self.static and (not down or expired):
                due_state = not down
                previous, due_at, ok = self.dns_checks.get(key, (None, 0, False))
                if previous != due_state or now >= due_at:
                    try:
                        self.dns.reconcile(host, claim, due_state, self.adopt.get(host) == claim["project"])
                        ok = True
                    except (RuntimeError, OSError, ValueError, KeyError) as exc:
                        print(f"DNS for {host}: {exc}")
                        ok = False
                    self.dns_checks[key] = (due_state, now + (DNS_REFRESH if ok else DNS_RETRY), ok)
                if not ok:
                    continue
            if releasing:
                self.claims.pop(key)
                self.dns_checks.pop(key, None)
                self.save()
                print(f"Released {key}")
        for message in sorted(notices - self.reported):
            print(message)
        self.reported = notices


def main():
    with Path("/state/controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        gateway = Gateway()
        err = None
        while True:
            try:
                gateway.reconcile(request(DOCKER), time.time())
                err = None
            except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
                # Never interpret a failed Docker read as an empty host.
                if str(exc) != err:
                    print(f"Reconciliation deferred: {exc}")
                    err = str(exc)
            time.sleep(POLL)


if __name__ == "__main__":
    main()

# compose-edge

**Label-driven Docker Compose gateway on Cloudflare Tunnel + Traefik — no published ports, DNS managed automatically.**

## What it does

| Concern | How it's handled |
|---|---|
| Public access | Cloudflare Tunnel → Traefik (`:8080`) |
| Routing | Docker labels on Compose services — no manual config |
| DNS | Controller creates / deletes exact CNAME records via the Cloudflare API |
| Host ports | None published — no app ports, no Traefik dashboard |

```
Internet ──▶ Cloudflare Tunnel ──▶ Traefik ──▶ your app (gateway_net)
                    │                  ▲
                    │                  │ routes
                    └──── controller ◀─┘ (polls Docker every 3 s)
                          │ (every 60 s for DNS)
                          └──▶ Cloudflare API (Zone: DNS Edit token)
```

## Prerequisites

- One host with rootful Docker (single gateway per host)
- An **existing locally-managed** Cloudflare tunnel
- If you want automatic DNS: a Cloudflare **Zone → DNS → Edit** API token for your domain

## Setup

### 1. Cloudflare tunnel + DNS

1. Create a tunnel in Cloudflare and keep its credential JSON at `cloudflared/credentials/<TUNNEL_ID>.json`.  
   The account-wide `cert.pem` is **not** needed.
2. For the apex and any permanent aliases, add proxied CNAMEs pointing to `<TUNNEL_ID>.cfargotunnel.com`.  
   ⚠️ **Do not create wildcard DNS** — the wildcard *ingress* rule in the tunnel config is not a DNS record.

### 2. Config files

```sh
cp cloudflared/config.example.yml cloudflared/config.yml   # set tunnel ID + domain
cp .env.example .env                                       # set tunnel ID, your UID/GID, Docker socket GID
cp .gateway.env.example .gateway.env                       # set domain + permanent aliases
```

**`.env`** — from the deployment user:

```sh
id -u          # → GATEWAY_UID
id -g          # → GATEWAY_GID
stat -c %g /var/run/docker.sock   # → DOCKER_SOCKET_GID
```

**`.gateway.env`** — domain, permanent aliases, and DNS token:

| Variable | Purpose |
|---|---|
| `GATEWAY_DOMAIN` | Your domain, e.g. `example.com` |
| `GATEWAY_STATIC_HOSTS` | Permanent aliases (e.g. `www.example.com`) — never managed |
| `GATEWAY_CF_ZONE_ID` | Cloudflare Zone ID for automatic DNS. **Leave empty** for path-only routing |
| `GATEWAY_DNS_TOKEN_FILE` | Path to a private file readable by the controller UID that contains a **Zone → DNS → Edit** token scoped to this domain only. No tunnel-admin permissions needed. For path-only routing, use `/dev/null` |

### 3. Network + state dirs

```sh
docker network inspect gateway_net >/dev/null 2>&1 || docker network create gateway_net
install -d -m 700 .gateway-runtime .gateway-runtime/state
install -d -m 755 .gateway-runtime/routes
docker compose up -d
```

## Routing: how apps get a public host

Add labels to any Compose web service and put it on `gateway_net` (see [`examples/app.compose.yml`](examples/app.compose.yml)):

```yaml
services:
  web:
    image: nginx:alpine
    labels:
      gateway.host: notes.example.com   # subdomain (DNS auto-created)
      gateway.port: '80'
    networks: [gateway_net]
```

| Label | Required | What it does |
|---|---|---|
| `gateway.host` | ✅ | Public host. Comma-separated for aliases. Must be under `GATEWAY_DOMAIN` or in `GATEWAY_STATIC_HOSTS` |
| `gateway.port` | ✅ | Container port to route to (1–65535) |
| `gateway.path` | — | Path prefix on a permanent host, e.g. `/notes`. **Preserved** — the app must serve under that base path |

**Subdomain routing** (default when DNS is enabled) — controller creates a CNAME `notes.example.com → <TUNNEL_ID>.cfargotunnel.com`.

**Path routing** — `gateway.host: example.com` + `gateway.path: /notes`. Only works for permanent hosts. The root app still serves its own paths after a path app is removed.

> ⚠️ Apps on a shared host share the same browser origin. Prefer subdomains for untrusted apps or apps that need separate cookies.

## How the controller works

The controller ([`controller/gateway.py`](controller/gateway.py), ~270 lines, Python stdlib only) runs in a loop:

1. Polls Docker every **3 s** for running containers on `gateway_net` with `gateway.host` labels.
2. Writes Traefik routes to `.gateway-runtime/routes/gateway.yml` (atomic write).
3. Reconciles Cloudflare DNS every **60 s** — creates the exact CNAME on first sight, deletes it **60 s** after the last replica stops.
4. Persists DNS-ownership markers to `.gateway-runtime/state/claims.json` (0600).

**Safety properties:**

- It **never** deletes a DNS record it doesn't own — manual records (and permanent `GATEWAY_STATIC_HOSTS`) are untouched.
- A stopped stack keeps its address reserved. After `docker compose down`, the claim is released only after the 60 s grace window **and** successful DNS cleanup.
- Duplicate claims (two projects claiming the same host/path) are refused — neither route is published.
- Multiple replicas of the same Compose service can serve the same route (round-robin via Traefik).
- A failed Docker read is **never** treated as “zero containers” — existing routes stay published.
- One-off migration is supported: for a matching unowned CNAME, set `GATEWAY_ADOPT=app.example.com=compose-project-name` once, then remove it.

**Decommissioning:** remove app stacks → let DNS cleanup finish → stop the controller. Keep `.gateway-runtime/state/` private and backed up — losing it means the controller will not take over records it previously owned.

## Security model & trust boundaries

| Component | Access |
|---|---|
| Docker reader (HAProxy) | Expose **only** `GET /containers/json?all=1` on a private network. Docker socket never reaches Traefik or apps |
| Controller | Runs as its own UID, `read_only`, `no-new-privileges`, `cap_drop: [ALL]`, on an internal network + egress |
| DNS token | Scoped to **Zone → DNS → Edit** for one zone only — no tunnel permissions |

> Treat Docker deployment and the shared `gateway_net` as **trusted**. This is not designed for mutually untrusted Docker users.

## Contributing / sharing the code

Publish only a sanitized checkout or fresh repository. Exclude:

- `cloudflared/config.yml`, `cert.pem`, `cloudflared/credentials/*.json`
- `.env`, `.gateway.env`, `GATEWAY_DNS_TOKEN_FILE`
- `.gateway-runtime/state/claims.json`

Scan all files **and all Git history** for secrets before making the repo public.

---

*Previously at `RaviEdho/prod-gateway` (redirects here). MIT licensed.*

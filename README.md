# compose-edge

**Label-driven Docker Compose gateway on Cloudflare Tunnel + Traefik — no published ports, DNS managed automatically.**

A single-host Docker Compose gateway using Cloudflare Tunnel, Traefik, and a small controller. Projects declare public hosts or paths via Docker labels. No app port or Traefik dashboard is published on the host.

## Setup

1. Create or reuse an **existing locally managed** tunnel. Keep its credential JSON in `cloudflared/credentials/`. The connector does not need the account-wide `cert.pem` to run. In Cloudflare, configure a proxied CNAME to `<TUNNEL_ID>.cfargotunnel.com` for the apex and any permanent aliases you want to serve. Do **not** create wildcard DNS. The tunnel's wildcard *ingress* is not a DNS record.
2. Copy `cloudflared/config.example.yml` to `cloudflared/config.yml` and replace the example domain and tunnel ID. Copy `.env.example` to `.env` and set the tunnel ID, the current user's IDs (`id -u`, `id -g`), and the Docker socket's group ID (`stat -c %g /var/run/docker.sock`). This setup assumes conventional rootful Docker and one gateway per host.
3. Copy `.gateway.env.example` to `.gateway.env` and set the domain and any permanent aliases. For automatic subdomain DNS, set the Cloudflare **Zone ID** and point `GATEWAY_DNS_TOKEN_FILE` at a private file readable by the controller UID. Use a **Zone → DNS → Edit** token scoped to that domain only; no tunnel administration permissions. For path-only routing, leave the Zone ID blank and set `GATEWAY_DNS_TOKEN_FILE=/dev/null`.
4. Prepare the shared network and the state directories, then start the gateway:

   ```sh
   docker network inspect gateway_net >/dev/null 2>&1 || docker network create gateway_net
   install -d -m 700 .gateway-runtime .gateway-runtime/state
   install -d -m 755 .gateway-runtime/routes
   docker compose up -d
   ```

5. Add `gateway.host` and `gateway.port` to a Compose web service and attach it to `gateway_net`. An example is in `examples/app.compose.yml`; replace `example.com` with your domain. `gateway.host` can be comma-separated for aliases. To use a path on a permanent host, also set `gateway.path` (for example `/notes`). The prefix is **preserved**, so configure the app's base URL, assets, and redirects accordingly. Apps on a shared host are on the same browser origin; prefer subdomains for untrusted apps or apps requiring separate cookies. The root app can still serve its own paths after a path app is removed.

## Lifecycle

- The controller polls Docker every three seconds. Running, opted-in containers on `gateway_net` receive routes. Multiple copies of the same Compose web service can serve the same route. Finished or one-off containers do not serve traffic.
- When the last web container is no longer running, its Traefik route is removed on the next successful reconciliation. After 60 seconds down, the controller deletes the exact subdomain DNS record it owns. Starting the service restores its route and, if needed, its DNS record. Public DNS caches may take longer to catch up.
- A stopped stack keeps its address reserved. After `docker compose down`, the controller releases the claim once the same 60-second window has elapsed and DNS cleanup has succeeded. Duplicate exact claims cannot take over an existing reservation.
- DNS records with no ownership marker from this controller are not deleted. To migrate an existing proxied CNAME pointing to this tunnel with no comment, temporarily set `GATEWAY_ADOPT=app.example.com=compose-project-name`. Remove the setting after successful adoption. Permanent records are never managed.
- Keep `.gateway-runtime/state` private and back it up: it records which DNS markers the controller owns. If it is lost, the controller will not take over marked records. If you are decommissioning the gateway itself, remove the app stacks and let DNS cleanup finish before stopping the controller.

The Docker reader accepts only a container-list GET on a private network. It does not expose the socket to Traefik or application services. Treat Docker deployment and the shared application network as trusted; this is not designed for mutually untrusted Docker users.

**Sharing the code:** publish only a sanitized checkout or fresh repository. Exclude the live `cloudflared/config.yml`, credential files, `cert.pem`, deployment environment files, and runtime state. Scan the files and all Git history that will be published for secrets before making the repo public.

Previous URL `RaviEdho/prod-gateway` redirects to this repository.

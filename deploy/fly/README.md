# Deploy on Fly.io (always on, inside the $5/month free usage)

**Cost:** one `shared-cpu-1x` 512 MB machine (about $3.69 a month) plus a 1 GB volume (about $0.15) is **about $3.85 a month**. That's covered by the Free plan's $5 of monthly usage once a card is on file. HTTPS, the shared IPv4, image builds and the first 10 GB of volume snapshots are free.

**What you get:**
- `https://<app>.fly.dev` with HTTPS
- A database that survives restarts and redeploys
- Daily volume snapshots, kept for 5 days
- An admin UI reachable only over Fly's private network

```
Claude Code ──https──▶ Fly proxy (sets Fly-Client-IP) ──▶ machine [::]:8000 ──▶ OpenRouter
You (admin) ──fly proxy (WireGuard, private)─────────────▶ /admin
```

## Steps (about 10 minutes, all from your Mac)

1. **Create an account** at <https://fly.io> and add a card. It's needed for the $5 monthly credit; without one you only get $1.
2. **Install the CLI:**
   ```bash
   brew install flyctl
   ```
3. **Deploy:**
   ```bash
   cd ~/Desktop/CLaude/openrouter-server      # wherever you cloned the repo
   deploy/fly/deploy.sh
   ```
   On the first run it asks for:
   - an **app name**, which becomes `https://<name>.fly.dev`
   - a **region** (pick the nearest)
   - your **OpenRouter key** (hidden input; use a dedicated key with a credit limit)

   It then:
   - creates the app and a 1 GB volume
   - stores the secrets in Fly, piped through stdin so they never appear in your shell history
   - builds the image on Fly's free remote builder (no Docker needed on your Mac)
   - deploys **exactly one machine**
4. **Open the admin UI.** Keep this running:
   ```bash
   deploy/fly/admin.sh
   ```
   Then browse to <http://localhost:8000/admin> and sign in with `cat deploy/fly/secrets/admin_token`.
5. **Create an API key** in the admin UI. Tick **admin** if you want Claude to manage models through the `admin_*` tools.
6. **Connect Claude Code:**
   ```bash
   claude mcp add --transport http --scope user openrouter https://<app>.fly.dev/mcp --header "Authorization: Bearer ork_..."
   ```
7. **Back up `deploy/fly/secrets/master_secret`** in your password manager. If it's lost, every API key stops working.

**Updates:** run `deploy/fly/deploy.sh` again. It remembers the app and region in `deploy/fly/app.env`.

## Keeping it inside $5

- **One machine only.** The script deploys with `--ha=false` and runs `fly scale count 1`. Fly's default of two machines would double the cost, and SQLite needs a single machine anyway.
- **Data limit.** Fly doesn't stop at $5: going over bills the whole month. The server refuses public requests after `MONTHLY_TRAFFIC_GB` (5) so data transfer can't get it there.
- **Don't add** other apps, a dedicated IPv4 ($2/month), Managed Postgres, or a bigger VM.
- Check spend at <https://fly.io/dashboard> → Billing.

## Useful commands

| Task | Command |
|---|---|
| Logs (never contain keys or prompts) | `fly logs -a <app>` |
| Status | `fly status -a <app>` |
| Restart | `fly machine restart -a <app>` |
| Change budgets | edit `PER_KEY_*` / `PER_REQUEST_MAX_USD` in `deploy/fly/fly.toml.template`, re-run `deploy.sh` |
| Restore a snapshot | `fly volumes snapshots list <vol-id>`, then create a volume from it (see Fly docs) |
| Rotate the OpenRouter key | `deploy/fly/deploy.sh --new-key` (hidden prompt, then redeploys) |

## How it's secured on Fly

- Machines have no public interface. Every public request comes through Fly's proxy, which sets `Fly-Client-IP`. That's why the server trusts that header from any peer (`TRUSTED_PROXY_CIDRS=0.0.0.0/0,::/0`), and why the brute-force throttle sees real client IPs.
- The admin UI only answers requests from Fly's private network (`ADMIN_NETWORKS=fdaa::/16`, which is what `fly proxy` uses) that carry **no** proxy header. Public requests always carry `Fly-Client-IP`, so `/admin` returns 404 on the public URL.
- The container starts as root only to fix ownership of the volume Fly mounts, then permanently drops to an unprivileged user.
- Secrets live in Fly's encrypted secret store and reach the app as environment variables.

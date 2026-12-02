# Deploy on Oracle Cloud Always Free (24/7, $0)

What you get:
- The model router running around the clock on a free ARM VM.
- A free HTTPS address through Cloudflare Tunnel.
- **No open ports** except SSH.
- An admin UI that only you can reach, over SSH.
- Nightly database backups.

```
Claude Code ──https──▶ Cloudflare ──tunnel──▶ cloudflared ──▶ router (127.0.0.1:8000) ──▶ OpenRouter
You (admin) ──ssh -L 8000──────────────────────────────────▶ router /admin
```

Time: about 30 minutes, most of it waiting for Oracle and the first Docker build.

## 1. Create the VM (Oracle Cloud console)

1. Sign up at <https://www.oracle.com/cloud/free/>. A card is required for identity checks; Always Free resources are not charged. Pick a home region close to you. It can't be changed later.
2. **Compute → Instances → Create instance**:
   - **Image:** Canonical Ubuntu 24.04
   - **Shape:** Ampere → `VM.Standard.A1.Flex`, **1 OCPU, 6 GB RAM**. That's plenty, and well within the free 4 OCPU / 24 GB.
   - **Networking:** keep the defaults (new VCN, public IPv4). The default security list only allows SSH (22), which is what we want.
   - **SSH keys:** upload your public key (`~/.ssh/id_ed25519.pub`), or let Oracle generate one and download it.
3. Click **Create**. If you see "Out of capacity", try another availability domain or retry later. Free ARM capacity comes and goes.
4. Copy the instance's **public IP**.

```bash
ssh ubuntu@<vm-ip>          # check you can log in, then exit
```

## 2. Copy the code (from your Mac)

```bash
cd ~/Desktop/CLaude/openrouter-server
deploy/oracle/push.sh ubuntu@<vm-ip>            # add the key path as 2nd argument if Oracle generated it
```

This copies only `python/` and `deploy/`. It never copies secrets, databases or virtualenvs.

## 3. (Optional, recommended) Set up a named Cloudflare tunnel

A **named tunnel** gives a stable address on your own domain, for example `https://router.yourdomain.com`. It needs a domain whose DNS is on Cloudflare (a free Cloudflare account works; a domain costs about $10 a year).

1. In the Cloudflare dashboard, go to **Zero Trust → Networks → Tunnels → Create a tunnel → Cloudflared**. Name it `model-router`.
2. Copy the **token** (the long string after `--token` in the install command). Ignore the install command itself; Docker runs cloudflared for you.
3. Under **Public hostnames**, add `router.yourdomain.com` → service **HTTP** → `localhost:8000`.

Skip this step to use a **quick tunnel** instead. It's free and needs no account or domain, but the address is random (`https://<words>.trycloudflare.com`) and **changes whenever the tunnel container restarts**. Each time it changes you'd have to re-run `claude mcp add`. It's fine for trying things out.

## 4. Run the setup (on the VM)

```bash
ssh ubuntu@<vm-ip>
~/model-router/deploy/oracle/setup.sh
```

The first run installs Docker and then asks you to **log out and back in**. Do that and run it again. The second run:
- turns on the firewall (SSH only) and automatic security updates
- asks for your **OpenRouter key** (hidden input) and generates the admin token and master secret, stored in `deploy/oracle/secrets/` with mode 0600
- asks for the tunnel token and hostname from step 3 (press Enter for a quick tunnel)
- builds and starts the containers, which restart automatically on reboot
- installs a nightly backup at 03:15 that keeps 14 copies
- prints your server URL and the next commands

Check it from your Mac: `curl https://<your-url>/health` should print `{"ok":true}`.

## 5. Create an API key and connect Claude Code (from your Mac)

```bash
ssh -L 8000:127.0.0.1:8000 ubuntu@<vm-ip>      # keep this open
```

1. Browse to <http://127.0.0.1:8000/admin>. Sign in with the token from `cat ~/model-router/deploy/oracle/secrets/admin_token` (on the VM).
2. Create a key. Tick **admin** if you want Claude to manage models through the `admin_*` tools.
3. Connect Claude Code:

   ```bash
   claude mcp add --transport http --scope user openrouter https://<your-url>/mcp --header "Authorization: Bearer ork_..."
   ```

The admin UI returns 404 through the public URL. It only answers direct local requests, which is what the SSH tunnel provides.

## 6. Don't skip: back up the master secret

Copy `~/model-router/deploy/oracle/secrets/master_secret` (on the VM) into your password manager. Every API key and all encrypted data depend on it. The nightly backups are on the same VM, so also copy them off now and then:

```bash
scp -r ubuntu@<vm-ip>:~/model-router/deploy/oracle/data/backups ./router-backups
```

## Day-to-day

| Task | Command |
|---|---|
| Deploy new code | Mac: `deploy/oracle/push.sh ubuntu@<vm-ip>`; VM: `cd ~/model-router/deploy/oracle && docker compose --profile <named\|quick> up -d --build` |
| Logs | `docker compose logs -f router` (never contains keys or prompts) |
| Restart | `docker compose restart router` |
| Status | `docker compose ps` |
| Manual backup | `./backup.sh` |
| Change budgets | edit `PER_KEY_*_USD` / `PER_REQUEST_MAX_USD` in `.env`, then `docker compose up -d router` |
| Quick-tunnel URL changed | `docker compose --profile quick logs quick-tunnel \| grep trycloudflare`, update `PUBLIC_URL` in `.env`, `docker compose up -d router`, re-run `claude mcp add` |

## Why it's built this way

- **Host networking, server on 127.0.0.1.** Nothing listens on a public interface. Tunnel requests carry `CF-Connecting-IP`, so:
  - the brute-force throttle sees real client IPs
  - the admin UI treats them as remote and hides
  - your SSH tunnel looks like a local request, so the admin UI works for you
- **Container runs as your VM user,** so it can read the 0600 secret files without loosening their permissions.
- **SQLite on the VM's boot volume** survives restarts and redeploys. That's why this host and not Render or Hugging Face Spaces, whose disks are wiped.
- **Upgrading later:** if you ever outgrow 1 OCPU, raise it in the console. The free tier allows up to 4.

# Deploying radar on a server (a shared server)

radar runs as a systemd **user** service on `127.0.0.1:8078`, with Caddy in front for HTTPS on port **8443** (80/443 stay free for the other apps on the server):
**https://radar.example.internal:8443**.
Everyone signs in (`auth.mode: password`); admins manage accounts under **Users** and change
`config.yaml` under **Settings**.

| Where | What | Touched by a deploy? |
|---|---|---|
| `~/radar` | the code (`deploy/sync.sh` rsyncs it) | yes |
| `~/radar-config/config.yaml` | the configuration — edited from Settings | no |
| `~/radar-config/Caddyfile` | HTTPS | no |
| `~/radar-data` | `radar.db` (events, runs, accounts, audit log), `logs/` | no |
| `~/.config/radar/env` | GitLab / Jira / Jenkins tokens (`chmod 600`) | no |
| `~/.config/sso/oauth2-proxy.env` | Auth0 client secret for `auth.mode: oidc`, shared by this host's apps (`chmod 600`) | no |
| `~/repos/*` | the repositories skills read (hub-backend, scass, …) | no |

## First time, on the server

1. Tools: `uv` (`curl -LsSf https://astral.sh/uv/install.sh | sh`), `git`, `caddy` (the release
   binary in `~/.local/bin/caddy`), and the
   `claude` CLI signed in to the gateway account the config names (`gateway.config_dir`).
2. Clone the repositories the skills read into `~/repos` (e.g. `~/repos/hub-backend`).
3. From your Mac: `deploy/sync.sh` (copies the code, installs the services, starts radar).
   Override the host with `RADAR_VM=…` and the SSH key with `RADAR_VM_KEY=…`.
4. On the server:
   ```sh
   cp ~/radar/deploy/config.server.yaml ~/radar-config/config.yaml   # edit paths, REPLACE_USER
   cp ~/radar/deploy/Caddyfile ~/radar-config/Caddyfile
   install -m 600 ~/radar/deploy/env.example ~/.config/radar/env      # fill in the tokens
   cd ~/radar && uv run radar -c ~/radar-config/config.yaml users add <you> --admin --password
   sudo loginctl enable-linger "$USER"                               # survive logout/reboot
   systemctl --user enable --now radar radar-caddy
   uv run radar -c ~/radar-config/config.yaml check                  # config, DB, GitLab, Jira
   ```
5. Open https://radar.example.internal:8443, sign in, and add people under **Users**. Each gets a
   temporary password, shown once, which they replace at first sign-in. Give each their GitLab
   username: the board then opens on their own merge requests.

## Optional: single sign-on, release tracking, EKB

- **Single sign-on** (`auth.mode: oidc`): register one *Regular Web Application* in Auth0
  (or any OpenID Connect provider) with the callback `https://<host>/oauth2/callback` and
  the logout URL `https://<host>/`. Put its client secret in `~/.config/sso/oauth2-proxy.env`
  as `OAUTH2_PROXY_CLIENT_SECRET=` (mode 600; `radar.service` loads it). In `auth.oidc` set
  `issuer`, `client_id`, `redirect_uri` and `allowed_domains` (required while `auto_create`
  is on). Give existing accounts their company e-mail on the Users page *before* people
  sign in, so they land in their own account; a duplicate can be folded in with
  **Merge into…**.
- **Release tracking**: set `releases.project` and the Jira login in `~/.config/radar/env`.
- **Managers and My team from EKB**: set `releases.ekb_url` (and `ekb_ca_file` for a private
  certificate) and `EKB_MCP_TOKEN`. The board's **My team** needs each account's company
  e-mail.
- **Letting another service read releases**: put a random token (32+ characters) in
  `RADAR_SERVICE_TOKENS`; it opens `GET /releases/data` and nothing else.

## Day to day

- **Deploy**: `deploy/sync.sh` (HEAD) or `--dirty` (working tree); `status`; `logs`.
- **Change settings**: Settings → edit → Check (shows the diff, validated as `radar validate`
  would) → Save → **Restart radar to apply**. Restart waits until no skill is running. Every
  save is in Settings → History with who and the diff; the previous file is `config.yaml.bak`.
- **Locked out admin**: on the server, `uv run radar -c ~/radar-config/config.yaml users
  set-password <name>` (or `users reset <name>` for a temporary one).
- **Credentials** change in `~/.config/radar/env`, then `systemctl --user restart radar`.
  Settings → Environment shows which are set, never their values.

## Security notes

- Admins can edit every key from the browser, including a skill's `command`, `working_dir`,
  `source` and the `gateway`. That runs commands on the server as radar's user: make admin only
  people you would give SSH access. Every such change is audited with its diff.
- Members see the board and run, stop and retry skills (each run records who started it, in
  `runs.started_by`). They cannot open Settings or Users.
- Sessions are HttpOnly cookies (Secure behind Caddy), stored only as hashes; every change
  needs the CSRF token; repeated wrong passwords lock that name from that address for 15 minutes.

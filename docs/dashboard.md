# Dashboard

```sh
ghr ui
```

The dashboard opens on `http://127.0.0.1:8765`. It shows stored accounts, folder routes, and owner rules. Scan a workspace to discover repositories and inspect fetch and push remotes, then assign accounts from the list. Scans skip dependency and hidden folders, check five levels deep, and stop at 200 repositories or 10,000 visited folders.

The route dialog has an optional `OWNER/REPO` field for remote-specific bindings. Repository scan cards let you choose the folder default or an individual remote target, and show each remote's assigned account.

The server binds only to loopback. Open its session URL once to pair a browser. The page exchanges the fragment secret for an HttpOnly, SameSite browser cookie, then uses that cookie for API requests. The plain dashboard URL works across tabs and browser restarts. Browser sessions expire after 30 days without use and renew when used. HTTPS cookies are Secure. The API rejects cross-origin requests and unexpected Host headers. GitHub tokens are never sent to the dashboard, written to its config, or returned by its account-list endpoint. No external scripts, styles, fonts, or analytics are loaded.

Use `ghr ui --no-browser --port 8766` for another port, or `--port 0` for an available port. Stop with Ctrl-C. The dashboard session URL authorizes mapping changes on the hosting machine.

### Access over Tailscale

Use Tailscale Serve to access the dashboard from another device on your tailnet without an SSH tunnel. MagicDNS supplies the hostname; Serve terminates HTTPS and proxies to the loopback server.

Find this machine's full `*.ts.net` DNS name with `tailscale status --json`, under `Self.DNSName`. Then, on the hosting machine:

```sh
ghr ui --no-browser --public-url https://YOUR-MACHINE.YOUR-TAILNET.ts.net
```

In another terminal on that same machine:

```sh
tailscale serve --bg http://127.0.0.1:8765
```

If Serve is disabled, Tailscale prints a link to enable it for your tailnet. Open the full HTTPS session URL printed by `ghr ui` once in each browser, then bookmark the plain HTTPS URL. The other device must be connected to the tailnet and allowed to reach the hosting machine. Use `--persistent-session` so paired browsers remain connected after dashboard restarts; without it, a restart requires pairing again. Clearing cookies or using a new private browsing session also requires pairing.

`--public-url` adds one exact trusted HTTPS origin and host. The backend still binds only to loopback and requires a valid bearer secret or browser cookie. Browser writes require the exact dashboard origin. Cookies are signed by the dashboard session key and scoped to their origin; rotating the key invalidates them. The backend does not trust arbitrary forwarded headers. Tailscale Serve limits network access to your tailnet.

Stop this Serve endpoint with `tailscale serve --https=443 off`. Mapping changes apply to folders and accounts on the hosting machine.

## Multiple computers

Pair other running dashboards with the computer you use as a management hub. Accounts, paths, Git settings, and remote bindings belong to their own computer. The hub forwards management requests; GitHub credentials are read and used on the computer where the agent runs.

On each computer, start a dashboard with a stable session and expose it through Tailscale Serve:

```sh
ghr ui --no-browser --persistent-session --public-url https://COMPUTER.TAILNET.ts.net
tailscale serve --bg http://127.0.0.1:8765
```

On the hub, register its full session URL:

```sh
ghr machines add work-mac --url 'https://COMPUTER.TAILNET.ts.net/#SESSION'
ghr machines list
ghr accounts --machine work-mac
ghr scan --machine work-mac '~/Projects'
ghr map --machine work-mac '~/Projects/migration' --account USER --repo OWNER/REPO
```

Quote remote paths containing `~` so your local shell does not expand them to its own home directory. Use `--repo OWNER/REPO` for remote management; remote aliases are resolved locally on the computer that owns the checkout.

The dashboard's **Active computer** selector switches accounts, routes, scans, and generated commands together. **Pair a computer** registers or updates a dashboard connection. An unavailable or expired session is shown as unavailable, with no fallback to another computer. Use `ghr machines remove NAME` to forget a connection.

Pairing secrets are dashboard session keys, not GitHub tokens. They are stored in `~/.config/ghr/machines.json` with owner-only permissions and are omitted from machine lists and browser responses. `--persistent-session` stores the dashboard's own key in `ui-session` beside the routing config so connections survive restarts. Agents still launch on the computer owning the checkout, using that computer's `ghr exec` command.

The public demo includes separate sample computers with independent browser-local route data.

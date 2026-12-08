# Fleet dashboard

The collector serves a dashboard for your machines. Each agent reports total and per-core CPU, GPU when available, memory, disk, uptime, and top processes. Both scripts use the Python 3 standard library.

## Run locally

From the checkout, start the collector and agent in separate terminals with the same token. Replace `your-token` with a secret using URL-safe characters such as letters, digits, hyphens, and underscores.

```sh
FLEET_TOKEN=your-token python3 collector.py
```

```sh
COLLECTOR_URL=http://127.0.0.1:8787 FLEET_TOKEN=your-token python3 agent.py
```

Open `http://127.0.0.1:8787/` and enter the token. The browser remembers a successful sign-in in local storage for that origin. A URL such as `http://127.0.0.1:8787/?token=your-token` still works and takes precedence over the saved token. Click a node’s header to see its top processes. Each card’s CPU sparkline shows up to 60 reports from oldest to newest, with a fixed 0–100% scale.

`FLEET_PORT` sets the collector port and defaults to `8787`. `FLEET_INTERVAL` sets the agent’s pause between reports and defaults to three seconds. A node becomes stale after 15 seconds without a report. The collector binds to all IPv4 interfaces and uses plain HTTP. Run it on a private network such as a Tailnet and set `FLEET_TOKEN`. With an empty token, the API accepts unauthenticated requests. Browser site data may be cleared to forget a saved token.

## HTTP API

| Method and path | Response |
| --- | --- |
| `GET /` | Dashboard HTML |
| `GET /api/nodes` | `{"nodes": [...], "now": ...}` with the latest report per host, plus `last_seen` and `stale` on each node |
| `GET /api/history?host=NAME` | `{"hostname": "NAME", "samples": [...]}` with up to 60 reports in arrival order, each with a collector `last_seen` timestamp in Unix seconds |
| `GET /api/agents` | `{"snapshots": [...], "now": ...}` with the latest agent-fleet snapshot per host sorted by hostname, plus `received` (Unix seconds) and `stale` (after 30 seconds) |
| `POST /report` | Accepts a JSON metrics report and returns `{"ok": true}` |
| `POST /report-agents` | Accepts a JSON agent-fleet snapshot (`kind: "agent-fleets"`, non-empty string `hostname`, list `fleets`), up to 1 MiB (`1048576` bytes), and returns `{"ok": true}` |

When the collector has a token, send it as a `token` query parameter on all API and report routes (`/api/nodes`, `/api/history`, `/api/agents`, `/report`, and `/report-agents`). An absent or invalid token returns HTTP `401`. History requires a nonempty `host` parameter and returns HTTP `400` if it is missing. For a host with no reports, `samples` is an empty array.

Agent-fleet snapshots are posted by `tools/fleet/agent_reporter.py` in the Myprod repo and stored separately from node metrics (they never appear in `/api/nodes` or `/api/history`). Requests to `/report-agents` with `Content-Length` exceeding `1048576` bytes (1 MiB) are discarded and rejected with HTTP `413`; malformed or invalid snapshots return HTTP `400`. Node metrics, history, and agent-fleet snapshots are kept in memory and reset on collector restart.

```sh
curl --get --data-urlencode 'token=your-token' http://127.0.0.1:8787/api/nodes
curl --get --data-urlencode 'token=your-token' --data-urlencode 'host=my-host' http://127.0.0.1:8787/api/history
curl --get --data-urlencode 'token=your-token' http://127.0.0.1:8787/api/agents
```

### Bearer auth and per-host report tokens

Every route that accepts `?token=<FLEET_TOKEN>` also accepts `Authorization: Bearer <FLEET_TOKEN>` with the same access.

To grant a reporter write-only access for a single host on `POST /report-agents`, set `FLEET_REPORT_TOKENS_FILE` to a file readable only by its owner (mode `600`; the collector refuses to start if the file is missing or accessible to group or others). Each non-blank line not starting with `#` has the form `<hostname> <sha256-hex-of-token>`. Report tokens are accepted only via `Authorization: Bearer <token>` on `POST /report-agents` when the snapshot's `hostname` matches the entry; mismatched hostnames return HTTP `403`, and using a report token in `?token=` or on any other route returns HTTP `401`.

```sh
# Create a tokens file entry (mode 600)
printf 'my-host %s\n' "$(printf '%s' 'host-secret' | sha256sum | awk '{print $1}')" > ~/.config/fleet/report-tokens
chmod 600 ~/.config/fleet/report-tokens
FLEET_TOKEN=your-token FLEET_REPORT_TOKENS_FILE=~/.config/fleet/report-tokens python3 collector.py
```

## Deployment

### Linux with systemd

The units in `deploy/` run as user services. They expect the checkout in `~/fleet-dev` and Python at `/usr/bin/python3`. If either path differs, edit `WorkingDirectory` and `ExecStart` in the installed units as needed.

```sh
mkdir -p ~/.config/systemd/user ~/.config/fleet
install -m 644 deploy/fleet-collector.service ~/.config/systemd/user/
install -m 644 deploy/fleet-agent.service ~/.config/systemd/user/
```

On the collector machine, create `~/.config/fleet/collector.env` with mode `600` and these values.

```ini
FLEET_TOKEN=your-token
FLEET_PORT=8787
```

On each reporting machine, create `~/.config/fleet/agent.env` with mode `600` and replace `collector-host` with the collector’s private hostname or IP address.

```ini
COLLECTOR_URL=http://collector-host:8787
FLEET_TOKEN=your-token
FLEET_INTERVAL=3
```

Reload the user unit definitions and enable the service for the machine’s role. Run both enable commands on a machine that fills both roles.

```sh
systemctl --user daemon-reload
systemctl --user enable --now fleet-collector.service
systemctl --user enable --now fleet-agent.service
```

These units start with the user’s systemd manager. Starting them at boot without a login requires the OS to have lingering enabled for that user.

### macOS with launchd

Install the agent plist in your user LaunchAgents directory, then edit the installed copy to set the absolute Python and `agent.py` paths, collector URL, and token. `command -v python3` prints the Python path. The agent starts at login.

```sh
mkdir -p ~/Library/LaunchAgents
install -m 600 deploy/local.fleet.agent.plist ~/Library/LaunchAgents/
```

After editing the installed copy, validate and load it from your logged-in session.

```sh
plutil -lint ~/Library/LaunchAgents/local.fleet.agent.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.fleet.agent.plist
```

### Android with Termux

With Python installed in Termux, run the agent in the foreground from this checkout. Stop it with `Ctrl+C`.

```sh
COLLECTOR_URL=http://collector-host:8787 FLEET_TOKEN=your-token sh deploy/termux-agent.sh
```

## herdr bridge

`herdr_bridge.py` mirrors active headless fleet worker and review attempts from local `FLEET_HOME` SQLite databases (`fleet.db`) into a dedicated `fleet` workspace in `herdr`. For each active attempt (`ended IS NULL`) with a matching live log under `<home>/live/<provider>/`, it splits a pane named `<project>/<task_id> <role> <provider>`, follows the log with `tail -n 200 -F`, reports the provider and `working` status (`--source fleet-herdr-bridge`), and closes the pane once the attempt ends.

Safety limits:
- Every `fleet.db` is opened read-only and the bridge never reads log file contents or writes to any fleet home.
- Only `workspace list/create` and `pane list/split/run/rename/report-agent/close` are ever called, with all `HERDR_*` environment variables stripped.
- It operates strictly inside the workspace labelled `fleet` (created with `--no-focus` only when needed) and only mutates or closes panes it split itself; the root pane of `fleet` stays as an idle anchor.
- It never touches any other workspace or pane, never renames or deletes workspaces, never invokes `server`, `session`, `machine`, or `agent` commands, and never sends input (`send-keys`, `send-text`, `agent prompt`, etc.) to any worker.

Run from the checkout (defaults: `--home ~/.fleet --home ~/.fleet-phase3`, `--interval 10`, `--herdr herdr`, `--state ~/.local/state/fleet-herdr-bridge/state.json`):

```sh
python3 herdr_bridge.py [--home DIR]... [--interval SECONDS] [--once] [--herdr PATH] [--state FILE]
```

An optional systemd user unit is provided at `deploy/fleet-herdr-bridge.service` (not installed or started automatically).


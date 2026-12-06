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
| `POST /report` | Accepts a JSON metrics report and returns `{"ok": true}` |

When the collector has a token, send it as a `token` query parameter on the API and report routes. An absent or invalid token returns HTTP `401`. History requires a nonempty `host` parameter and returns HTTP `400` if it is missing. For a host with no reports, `samples` is an empty array. The latest report and history are kept in memory and reset on collector restart.

```sh
curl --get --data-urlencode 'token=your-token' http://127.0.0.1:8787/api/nodes
curl --get --data-urlencode 'token=your-token' --data-urlencode 'host=my-host' http://127.0.0.1:8787/api/history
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

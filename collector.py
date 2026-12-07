#!/usr/bin/env python3
"""Fleet dashboard collector (Python stdlib only).

Nodes POST metrics to /report. The dashboard reads /api/nodes and /api/history.
Agent-fleet reporters (tools/fleet/agent_reporter.py in the Myprod repo) POST
snapshots (max 1048576 bytes / 1 MiB; HTTP 413 if exceeded) to /report-agents,
and clients read the latest per-host snapshots from /api/agents (stale after
30s). When FLEET_TOKEN is set, all API and report requests (/api/nodes,
/api/history, /api/agents, /report, /report-agents) must carry ?token=<value>.
Run the collector on a private network.

Run:  FLEET_TOKEN=yoursecret python3 collector.py
Open: http://<host>:8787/?token=yoursecret
"""
import json
import os
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

TOKEN = os.environ.get("FLEET_TOKEN", "")
PORT = int(os.environ.get("FLEET_PORT", "8787"))
STALE_AFTER = 15.0  # seconds without a report => node shown as stale
HISTORY_LIMIT = 60
AGENTS_STALE_AFTER = 30.0  # seconds without a report => agent snapshot shown as stale
AGENTS_MAX_BYTES = 1048576  # 1 MiB max body size for /report-agents

_lock = threading.Lock()
_nodes = {}  # hostname -> deque of (received time, metrics)
_agents = {}  # hostname -> (received time, snapshot)


def _authed(qs):
    return not TOKEN or qs.get("token", [""])[0] == TOKEN


INDEX_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>fleet</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin: 0; background: #0b0e14; color: #e6e6e6;
         font: 14px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace; padding: 24px; }
  h1 { font-size: 15px; font-weight: 600; letter-spacing: .04em; color: #9aa4b2; margin: 0 0 18px; }
  .grid { display: grid; gap: 16px; grid-template-columns: repeat(auto-fill, minmax(min(320px,100%), 1fr)); }
  .login { max-width: 320px; margin: 0 0 18px; }
  .login label { display: block; margin-bottom: 6px; }
  .login-fields { display: flex; gap: 8px; }
  .login input, .login button { font: inherit; color: inherit; background: #131722;
         border: 1px solid #39445b; border-radius: 6px; padding: 8px; }
  .login input { min-width: 0; flex: 1; }
  .login button { cursor: pointer; }
  .card { background: #131722; border: 1px solid #222838; border-radius: 12px; padding: 16px; }
  .card.stale { opacity: .45; }
  .head { display: flex; justify-content: space-between; align-items: baseline; gap: 8px;
          width: 100%; margin-bottom: 12px; padding: 0; border: 0; background: none;
          font: inherit; color: inherit; text-align: left; cursor: pointer; }
  .host { font-size: 15px; font-weight: 600; }
  .os { color: #6b7686; font-size: 12px; }
  .row { display: flex; justify-content: space-between; margin: 6px 0; color: #c2c8d2; }
  .bar { height: 6px; background: #1d2433; border-radius: 4px; overflow: hidden; margin-top: 3px; }
  .bar > i { display: block; height: 100%; background: #4f8cff; }
  .bar > i.hot { background: #ff5f57; } .bar > i.warm { background: #febc2e; }
  .sparkline { display: block; width: 100%; height: 28px; margin-top: 6px; background: #10141e; border-radius: 4px; }
  .cores { display: grid; gap: 4px; grid-template-columns: repeat(auto-fill, minmax(26px,1fr)); margin: 4px 0 12px; }
  .core { height: 26px; background: #1d2433; border-radius: 3px; position: relative; overflow: hidden; }
  .core > i { position: absolute; bottom: 0; left: 0; right: 0; background: #4f8cff; }
  .muted { color: #6b7686; font-size: 12px; }
  .dot { display:inline-block; width:7px; height:7px; border-radius:50%; background:#3fb950; margin-right:6px; }
  .dot.stale { background:#6b7686; }
  .procs { margin-top:12px; border-top:1px solid #222838; padding-top:8px; }
  .prow { display:grid; grid-template-columns:1fr 46px 46px; gap:6px; font-size:12px; padding:2px 0; color:#c2c8d2; }
  .prow.phead { color:#6b7686; }
  .pcpu, .pmem { text-align:right; }
  .pname { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
</style></head>
<body>
<h1><span id="status" role="status">connecting...</span></h1>
<form class="login" id="login" hidden>
  <label for="token">Fleet token</label>
  <div class="login-fields">
    <input id="token" type="password" autocomplete="current-password" required>
    <button type="submit">Sign in</button>
  </div>
</form>
<div class="grid" id="grid"></div>
<script>
const pageParams = new URLSearchParams(location.search);
const storageKey = "fleet.token";
const statusLabel = document.getElementById("status");
const login = document.getElementById("login");
const tokenInput = document.getElementById("token");
const grid = document.getElementById("grid");
const expanded = new Set();
const histories = new Map();
let token = pageParams.get("token") ?? readToken();
let pending = false;
let last = {nodes:[]};
function readToken(){
  try { return localStorage.getItem(storageKey) || ""; }
  catch { return ""; }
}
function api(path, params = new URLSearchParams()){
  if(token) params.set("token", token);
  return fetch(`${path}?${params}`, {cache:"no-store"});
}
function pct(x){ return Math.max(0, Math.min(100, x||0)); }
function cls(x){ return x>=85?"hot":x>=60?"warm":""; }
function gb(b){ return (b/1073741824).toFixed(1)+"G"; }
function fmtUp(s){ s=Math.floor(s||0); const d=Math.floor(s/86400), h=Math.floor(s%86400/3600), m=Math.floor(s%3600/60);
  return d?`${d}d ${h}h`:h?`${h}h ${m}m`:`${m}m`; }
function esc(s){ return String(s).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
function hostname(n){ return String(n.hostname ?? "unknown"); }
function bar(label,val,txt){ const v=pct(val); return `<div class="row" style="margin-top:10px"><span>${label}</span><span>${txt}</span></div><div class="bar"><i class="${cls(v)}" style="width:${v}%"></i></div>`; }
function procs(n){
  if(!expanded.has(hostname(n))) return "";
  const rows=(n.top||[]).map(p=>`<div class="prow"><span class="pname">${esc(p.name)}</span><span class="pcpu">${(p.cpu||0).toFixed(0)}%</span><span class="pmem">${(p.mem||0).toFixed(0)}%</span></div>`).join("");
  return `<div class="procs"><div class="prow phead"><span>process</span><span>cpu</span><span>mem</span></div>${rows||'<div class="muted">no data</div>'}</div>`;
}
function render(n){
  const cpu=pct(n.cpu_total), ram=pct(100*n.mem_used/n.mem_total), dsk=pct(100*n.disk_used/n.disk_total);
  const cores=(n.cpu_cores||[]).map(c=>`<div class="core"><i style="height:${pct(c)}%;background:${c>=85?'#ff5f57':c>=60?'#febc2e':'#4f8cff'}"></i></div>`).join("");
  const h=esc(hostname(n)), isExpanded=expanded.has(hostname(n));
  return `<div class="card ${n.stale?'stale':''}">
    <button type="button" class="head" data-host="${h}" aria-expanded="${isExpanded}"><span class="host"><span class="dot ${n.stale?'stale':''}"></span>${h}</span><span class="os">${esc(n.os||'')}</span></button>
    <div class="row"><span>CPU</span><span>${cpu.toFixed(0)}%</span></div>
    <div class="bar"><i class="${cls(cpu)}" style="width:${cpu}%"></i></div>
    <canvas class="sparkline" width="320" height="28" role="img"></canvas>
    ${cores?`<div class="cores" style="margin-top:8px">${cores}</div>`:''}
    ${n.gpu!=null?bar("GPU",pct(n.gpu),pct(n.gpu).toFixed(0)+"%"):''}
    ${bar("RAM",ram,gb(n.mem_used)+" / "+gb(n.mem_total))}
    ${bar("Disk",dsk,gb(n.disk_used)+" / "+gb(n.disk_total))}
    <div class="row" style="margin-top:10px"><span class="muted">up ${fmtUp(n.uptime)}</span><span class="muted">${isExpanded?'tap to hide':n.stale?'stale':'tap for procs'}</span></div>
    ${procs(n)}
  </div>`;
}
function sparkline(canvas, samples){
  const values = samples.map(sample => sample.cpu_total).filter(Number.isFinite);
  canvas.setAttribute("aria-label", values.length ?
    `CPU history, ${values.length} samples, latest ${pct(values.at(-1)).toFixed(0)}%` : "CPU history unavailable");
  if(!values.length) return;
  const ctx = canvas.getContext("2d");
  const inset = 3;
  const width = canvas.width - 2 * inset;
  const height = canvas.height - 2 * inset;
  ctx.strokeStyle = ctx.fillStyle = "#4f8cff";
  ctx.lineWidth = 2;
  ctx.lineJoin = "round";
  ctx.beginPath();
  values.forEach((value, i) => {
    const x = inset + width * i / Math.max(1, values.length - 1);
    const y = inset + height * (1 - pct(value) / 100);
    if(values.length === 1) ctx.arc(x, y, 2, 0, 2 * Math.PI);
    else if(i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  if(values.length === 1) ctx.fill();
  else ctx.stroke();
}
function draw(){
  const focusedHost = grid.contains(document.activeElement) ? document.activeElement.dataset.host : undefined;
  grid.innerHTML = last.nodes.map(render).join("");
  grid.querySelectorAll(".sparkline").forEach((canvas, i) => {
    const node = last.nodes[i];
    sparkline(canvas, histories.get(hostname(node))?.samples ?? [node]);
  });
  if(focusedHost !== undefined){
    Array.from(grid.querySelectorAll(".head")).find(button => button.dataset.host === focusedHost)?.focus();
  }
  const count = last.nodes.length+" node"+(last.nodes.length==1?"":"s");
  if(statusLabel.textContent !== count) statusLabel.textContent = count;
}
grid.addEventListener("click", event => {
  const button = event.target.closest(".head");
  if(!button) return;
  const host = button.dataset.host;
  if(expanded.has(host)) expanded.delete(host);
  else expanded.add(host);
  draw();
});
async function refreshHistory(node){
  const host = hostname(node);
  const cached = histories.get(host);
  if(cached && cached.lastSeen >= node.last_seen) return;
  const response = await api("/api/history", new URLSearchParams({host}));
  if(!response.ok) return;
  const {samples} = await response.json();
  histories.set(host, {samples, lastSeen: samples.at(-1)?.last_seen ?? node.last_seen});
}
async function tick(submitted = false){
  if(pending || (!login.hidden && !submitted)) return;
  pending = true;
  const signIn = login.querySelector("button");
  signIn.disabled = true;
  try {
    const response = await api("/api/nodes");
    if(response.status === 401){
      login.hidden = false;
      grid.replaceChildren();
      histories.clear();
      statusLabel.textContent = token ? "Token rejected" : "Sign in to fleet";
      return;
    }
    if(!response.ok) throw new Error(response.status);
    last = await response.json();
    if(submitted){
      try { localStorage.setItem(storageKey, token); } catch {}
      const url = new URL(location.href);
      if(url.searchParams.has("token")){
        url.searchParams.delete("token");
        history.replaceState(null, "", url);
      }
      tokenInput.value = "";
    }
    login.hidden = true;
    await Promise.allSettled(last.nodes.map(refreshHistory));
    draw();
  } catch {
    statusLabel.textContent = "offline";
  } finally {
    signIn.disabled = false;
    pending = false;
  }
}
login.addEventListener("submit", event => {
  event.preventDefault();
  if(pending) return;
  token = tokenInput.value;
  tick(true);
});
tick(); setInterval(tick, 2000);
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        b = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/":
            self._send(200, INDEX_HTML, "text/html; charset=utf-8")
            return
        if u.path in ("/api/nodes", "/api/history", "/api/agents"):
            if not _authed(qs):
                self._send(401, json.dumps({"error": "unauthorized"}))
                return
        if u.path == "/api/nodes":
            now = time.time()
            with _lock:
                out = []
                for _, samples in sorted(_nodes.items()):
                    seen, metrics = samples[-1]
                    out.append({**metrics, "last_seen": seen, "stale": now - seen > STALE_AFTER})
            self._send(200, json.dumps({"nodes": out, "now": now}))
            return
        if u.path == "/api/agents":
            now = time.time()
            with _lock:
                out = []
                for _, (received, snap) in sorted(_agents.items()):
                    out.append({**snap, "received": received, "stale": now - received > AGENTS_STALE_AFTER})
            self._send(200, json.dumps({"snapshots": out, "now": now}))
            return
        if u.path == "/api/history":
            host = qs.get("host", [""])[0]
            if not host:
                self._send(400, json.dumps({"error": "host required"}))
                return
            with _lock:
                samples = list(_nodes.get(host, ()))
            samples = [{**metrics, "last_seen": seen} for seen, metrics in samples]
            self._send(200, json.dumps({"hostname": host, "samples": samples}))
            return
        self._send(404, json.dumps({"error": "not found"}))

    def _handle_report_agents(self):
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send(400, json.dumps({"error": "invalid content-length"}))
            return
        if n < 0:
            self._send(400, json.dumps({"error": "invalid content-length"}))
            return
        if n > AGENTS_MAX_BYTES:
            remaining = n
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
            self._send(413, json.dumps({"error": "payload too large"}))
            return
        try:
            payload = json.loads(self.rfile.read(n))
        except (ValueError, UnicodeDecodeError):
            self._send(400, json.dumps({"error": "invalid json"}))
            return
        if not isinstance(payload, dict):
            self._send(400, json.dumps({"error": "expected json object"}))
            return
        if payload.get("kind") != "agent-fleets":
            self._send(400, json.dumps({"error": "invalid kind"}))
            return
        host = payload.get("hostname")
        if not isinstance(host, str) or not host.strip():
            self._send(400, json.dumps({"error": "invalid hostname"}))
            return
        if not isinstance(payload.get("fleets"), list):
            self._send(400, json.dumps({"error": "invalid fleets"}))
            return
        with _lock:
            _agents[host] = (time.time(), payload)
        self._send(200, json.dumps({"ok": True}))

    def do_POST(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path not in ("/report", "/report-agents"):
            self._send(404, json.dumps({"error": "not found"}))
            return
        if not _authed(qs):
            self._send(401, json.dumps({"error": "unauthorized"}))
            return
        if u.path == "/report-agents":
            self._handle_report_agents()
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            m = json.loads(self.rfile.read(n) or b"{}")
            host = str(m.get("hostname", "unknown"))
            with _lock:
                if host not in _nodes:
                    _nodes[host] = deque(maxlen=HISTORY_LIMIT)
                _nodes[host].append((time.time(), m))
            self._send(200, json.dumps({"ok": True}))
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}))


if __name__ == "__main__":
    print(f"fleet collector on :{PORT}  (auth: {'on' if TOKEN else 'OFF - set FLEET_TOKEN'})")
    ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()

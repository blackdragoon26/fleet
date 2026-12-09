#!/usr/bin/env python3
"""Fleet dashboard agent (Python stdlib only).

Collects CPU / RAM / disk / uptime and POSTs them to the collector every
few seconds. Works on Linux, macOS, and Android (Termux).

Run:  COLLECTOR_URL=http://vivobook:8787 FLEET_TOKEN=yoursecret python3 agent.py
  or: python3 agent.py http://100.x.x.x:8787 yoursecret
"""
import ctypes
import ctypes.util
import glob
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

INTERVAL = float(os.environ.get("FLEET_INTERVAL", "3"))
IS_MAC = platform.system() == "Darwin"


def _read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def _proc_cpu_sample():
    """Return list of (idle, total) per cpu line from /proc/stat (cpu0, cpu1, ...)."""
    out = []
    for line in _read("/proc/stat").splitlines():
        if line.startswith("cpu") and line[3:4].isdigit():
            parts = [int(x) for x in line.split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            out.append((idle, sum(parts)))
    return out


def cpu_linux():
    a = _proc_cpu_sample()
    time.sleep(0.4)
    b = _proc_cpu_sample()
    cores = []
    for (i0, t0), (i1, t1) in zip(a, b):
        dt = t1 - t0
        cores.append(round(100.0 * (1 - (i1 - i0) / dt), 1) if dt > 0 else 0.0)
    total = round(sum(cores) / len(cores), 1) if cores else 0.0
    return total, cores


def _mac_cpu_ticks():
    """Per-core [user, system, idle, nice] tick counts via host_processor_info (no sudo)."""
    libc = ctypes.CDLL(ctypes.util.find_library("System"))
    libc.mach_host_self.restype = ctypes.c_uint
    libc.host_processor_info.restype = ctypes.c_int
    libc.host_processor_info.argtypes = [
        ctypes.c_uint, ctypes.c_int,
        ctypes.POINTER(ctypes.c_uint),
        ctypes.POINTER(ctypes.POINTER(ctypes.c_int)),
        ctypes.POINTER(ctypes.c_uint),
    ]
    PROCESSOR_CPU_LOAD_INFO = 2
    CPU_STATE_MAX = 4  # user, system, idle, nice
    host = libc.mach_host_self()
    ncpu = ctypes.c_uint(0)
    cnt = ctypes.c_uint(0)
    info = ctypes.POINTER(ctypes.c_int)()
    kr = libc.host_processor_info(
        host, PROCESSOR_CPU_LOAD_INFO, ctypes.byref(ncpu), ctypes.byref(info), ctypes.byref(cnt)
    )
    if kr != 0:
        return []
    n = ncpu.value
    ticks = [[int(info[i * CPU_STATE_MAX + s]) for s in range(CPU_STATE_MAX)] for i in range(n)]
    try:
        libc.vm_deallocate.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_size_t]
        task = ctypes.c_uint.in_dll(libc, "mach_task_self_").value
        libc.vm_deallocate(task, ctypes.cast(info, ctypes.c_void_p), cnt.value * ctypes.sizeof(ctypes.c_int))
    except Exception:
        pass
    return ticks


def cpu_mac():
    try:
        a = _mac_cpu_ticks()
        time.sleep(0.4)
        b = _mac_cpu_ticks()
        if a and b and len(a) == len(b):
            cores = []
            for ca, cb in zip(a, b):
                busy = (cb[0] + cb[1] + cb[3]) - (ca[0] + ca[1] + ca[3])
                tot = sum(cb) - sum(ca)
                cores.append(round(100.0 * busy / tot, 1) if tot > 0 else 0.0)
            total = round(sum(cores) / len(cores), 1) if cores else 0.0
            return total, cores
    except Exception:
        pass
    # Fallback: aggregate from `top`, no per-core.
    try:
        out = subprocess.check_output(
            ["top", "-l", "2", "-n", "0"], text=True, stderr=subprocess.DEVNULL
        )
        line = [l for l in out.splitlines() if l.startswith("CPU usage")][-1]
        idle = float(line.split(",")[-1].strip().split("%")[0])
        return round(100 - idle, 1), []
    except Exception:
        return 0.0, []


def gpu_util():
    """Best-effort GPU utilization %. None if unavailable."""
    if IS_MAC:
        try:
            out = subprocess.check_output(
                ["ioreg", "-r", "-d", "1", "-c", "IOAccelerator", "-w", "0"],
                text=True, stderr=subprocess.DEVNULL,
            )
            m = re.search(r'"Device Utilization %"=(\d+)', out)
            if m:
                return float(m.group(1))
        except Exception:
            pass
        return None
    # Linux: AMD/Intel expose gpu_busy_percent in sysfs; NVIDIA via nvidia-smi.
    for p in glob.glob("/sys/class/drm/card*/device/gpu_busy_percent"):
        try:
            with open(p) as f:
                return float(f.read().strip())
        except Exception:
            continue
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, stderr=subprocess.DEVNULL,
        )
        return float(out.strip().splitlines()[0])
    except Exception:
        return None


def mem_linux():
    kv = {}
    for line in _read("/proc/meminfo").splitlines():
        p = line.split(":")
        if len(p) == 2:
            kv[p[0]] = int(p[1].strip().split()[0]) * 1024  # kB -> bytes
    total = kv.get("MemTotal", 0)
    avail = kv.get("MemAvailable", kv.get("MemFree", 0))
    return total - avail, total


def mem_mac():
    try:
        total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True))
        vm = subprocess.check_output(["vm_stat"], text=True)
        lines = vm.splitlines()
        pg = 4096
        if lines and "page size of" in lines[0]:
            pg = int(lines[0].split("page size of")[1].split("bytes")[0].strip())
        pages = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                v = v.strip().rstrip(".")
                if v.isdigit():
                    pages[k.strip()] = int(v)
        # Reclaimable memory counts as available, otherwise macOS looks pinned at 100%.
        available = (
            pages.get("Pages free", 0)
            + pages.get("Pages inactive", 0)
            + pages.get("Pages speculative", 0)
            + pages.get("Pages purgeable", 0)
        ) * pg
        return max(0, total - available), total
    except Exception:
        return 0, 0


def uptime_seconds():
    up = _read("/proc/uptime")
    if up:
        return float(up.split()[0])
    if IS_MAC:
        try:
            out = subprocess.check_output(["sysctl", "-n", "kern.boottime"], text=True)
            boot = int(out.split("sec =")[1].split(",")[0].strip())
            return time.time() - boot
        except Exception:
            return 0.0
    return 0.0


def top_procs(n=6):
    """Top processes by CPU. [{pid, cpu, mem, name}]."""
    try:
        if IS_MAC:
            cmd = ["ps", "-Aceo", "pid,%cpu,%mem,comm", "-r"]
        else:
            cmd = ["ps", "-eo", "pid,%cpu,%mem,comm", "--sort=-%cpu"]
        out = subprocess.check_output(cmd, text=True, stderr=subprocess.DEVNULL)
        rows = []
        for line in out.splitlines()[1 : n + 1]:
            p = line.split(None, 3)
            if len(p) == 4:
                rows.append({"pid": p[0], "cpu": float(p[1]), "mem": float(p[2]), "name": p[3][:30]})
        return rows
    except Exception:
        return []


_OVERLAY_IFACE_PREFIXES = ("wg", "tailscale", "docker", "br-", "veth")


def detect_primary_iface(route_path="/proc/net/route"):
    """Return primary outbound NIC name from FLEET_EGRESS_IFACE or Linux route table."""
    override = os.environ.get("FLEET_EGRESS_IFACE", "").strip()
    if override:
        return override
    if IS_MAC and route_path == "/proc/net/route":
        return None
    text = _read(route_path) if route_path else ""
    best_iface = None
    best_metric = None
    for line in text.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 7:
            continue
        iface, dest = parts[0], parts[1]
        if dest != "00000000":
            continue
        if iface == "lo" or iface.startswith(_OVERLAY_IFACE_PREFIXES):
            continue
        try:
            metric = int(parts[6])
        except ValueError:
            continue
        if best_metric is None or metric < best_metric:
            best_metric = metric
            best_iface = iface
    return best_iface


def read_iface_tx_bytes(iface):
    """Read Linux sysfs tx_bytes counter for iface, or None if unavailable."""
    if not iface or IS_MAC or "/" in str(iface):
        return None
    raw = _read(f"/sys/class/net/{iface}/statistics/tx_bytes").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val >= 0 else None
    except ValueError:
        return None


def _is_valid_tx(val):
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def update_monthly_usage(state_dir=None, now=None, tx_bytes=None, iface=None, host_uptime=None):
    """Track and atomically persist reboot-safe monthly uptime hours and NIC egress bytes."""
    now = time.time() if now is None else float(now)
    month = time.strftime("%Y-%m", time.gmtime(now))
    if not state_dir:
        state_dir = os.environ.get("FLEET_STATE_DIR") or os.path.expanduser("~/.local/state/fleet")
    state_path = os.path.join(state_dir, f"usage-{month}.json")

    state = None
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict) and loaded.get("month") == month:
            state = {
                "month": month,
                "tracked_since": float(loaded.get("tracked_since", now)),
                "last_ts": float(loaded.get("last_ts", now)),
                "uptime_hours_month": float(loaded.get("uptime_hours_month", 0.0)),
                "last_tx": loaded.get("last_tx") if _is_valid_tx(loaded.get("last_tx")) else None,
                "egress_bytes_month": int(loaded.get("egress_bytes_month", 0)),
                "egress_iface": loaded.get("egress_iface", iface),
            }
    except Exception:
        state = None

    if state is None:
        state = {
            "month": month,
            "tracked_since": now,
            "last_ts": now,
            "uptime_hours_month": 0.0,
            "last_tx": tx_bytes if _is_valid_tx(tx_bytes) else None,
            "egress_bytes_month": 0,
            "egress_iface": iface,
        }
    else:
        dt = max(0.0, now - float(state.get("last_ts", now)))
        if host_uptime is not None and host_uptime >= 0:
            dt = min(dt, float(host_uptime))
        if dt > 0:
            state["uptime_hours_month"] = float(state.get("uptime_hours_month", 0.0)) + dt / 3600.0
            state["last_ts"] = now
        if _is_valid_tx(tx_bytes):
            prev_iface = state.get("egress_iface")
            last_tx = state.get("last_tx")
            if prev_iface is not None and iface is not None and prev_iface != iface:
                delta = 0
            elif _is_valid_tx(last_tx):
                if tx_bytes >= last_tx:
                    delta = tx_bytes - last_tx
                else:
                    delta = tx_bytes
            else:
                delta = 0
            state["egress_bytes_month"] = int(state.get("egress_bytes_month", 0)) + delta
            state["last_tx"] = tx_bytes
            state["egress_iface"] = iface

    tmp_path = None
    try:
        os.makedirs(state_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=f".usage-{month}.", suffix=".tmp", dir=state_dir)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, state_path)
        tmp_path = None
    except OSError:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {
        "month": state["month"],
        "tracked_since": state["tracked_since"],
        "uptime_hours_month": state["uptime_hours_month"],
        "egress_bytes_month": state["egress_bytes_month"],
        "egress_iface": state["egress_iface"],
    }


def collect():
    if IS_MAC:
        total, cores = cpu_mac()
        mem_used, mem_total = mem_mac()
    else:
        total, cores = cpu_linux()
        mem_used, mem_total = mem_linux()
    du = shutil.disk_usage("/")
    cpu_count = os.cpu_count() or len(cores) or 1
    iface = detect_primary_iface()
    tx = read_iface_tx_bytes(iface)
    up = uptime_seconds()
    monthly = update_monthly_usage(tx_bytes=tx, iface=iface, host_uptime=up)
    return {
        "hostname": socket.gethostname(),
        "os": platform.system() + " " + platform.release(),
        "arch": platform.machine(),
        "cpu_count": cpu_count,
        "cpu_total": total,
        "cpu_cores": cores,
        "mem_used": mem_used,
        "mem_total": mem_total,
        "disk_used": du.used,
        "disk_total": du.total,
        "uptime": up,
        "gpu": gpu_util(),
        "top": top_procs(),
        "cost_guard": {
            "month": monthly["month"],
            "tracked_since": monthly["tracked_since"],
            "ocpu_count": cpu_count,
            "ram_gb": round(mem_total / (1024**3), 1),
            "disk_gb": round(du.total / (1024**3), 1),
            "uptime_hours_month": round(monthly["uptime_hours_month"], 3),
            "egress_bytes_month": int(monthly["egress_bytes_month"]),
            "egress_iface": monthly["egress_iface"],
        },
    }


def main():
    url = os.environ.get("COLLECTOR_URL") or (sys.argv[1] if len(sys.argv) > 1 else "")
    token = os.environ.get("FLEET_TOKEN") or (sys.argv[2] if len(sys.argv) > 2 else "")
    if not url:
        sys.exit("usage: COLLECTOR_URL=http://host:8787 [FLEET_TOKEN=secret] python3 agent.py")
    endpoint = url.rstrip("/") + "/report" + (("?token=" + token) if token else "")
    print(f"reporting {socket.gethostname()} -> {url} every {INTERVAL}s")
    while True:
        try:
            body = json.dumps(collect()).encode()
            req = urllib.request.Request(
                endpoint, data=body, headers={"Content-Type": "application/json"}
            )
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:
            print("report failed:", e)
        time.sleep(INTERVAL)


if __name__ == "__main__":
    main()

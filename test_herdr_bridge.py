"""Acceptance tests for herdr_bridge.py.

Stdlib-only unittest suite that drives herdr_bridge.py as a subprocess against
temporary fleet homes and a fake herdr CLI executable.
"""

from __future__ import annotations

import json
import os
import shlex
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any

ALLOWED_SUBCOMMANDS: frozenset[tuple[str, str]] = frozenset(
    {
        ("workspace", "list"),
        ("workspace", "create"),
        ("pane", "list"),
        ("pane", "split"),
        ("pane", "run"),
        ("pane", "rename"),
        ("pane", "report-agent"),
        ("pane", "close"),
    }
)

FORBIDDEN_GROUPS: frozenset[str] = frozenset(
    {"agent", "server", "session", "machine"}
)

FORBIDDEN_TOKENS: frozenset[str] = frozenset({"send-text", "send-keys"})

FLEET_SCHEMA_SQL = """
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    repo TEXT,
    base TEXT,
    base_sha TEXT,
    task TEXT,
    paths TEXT,
    acceptance TEXT,
    work_limit INTEGER,
    status TEXT,
    revisions INTEGER DEFAULT 0,
    created REAL,
    last_feedback TEXT
);
CREATE TABLE attempts (
    id TEXT PRIMARY KEY,
    task_id TEXT,
    kind TEXT,
    status TEXT,
    started REAL,
    ended REAL,
    tree_id TEXT,
    digest TEXT,
    verdict TEXT
);
CREATE TABLE patches (
    attempt_id TEXT PRIMARY KEY,
    task_id TEXT,
    base_sha TEXT,
    tree_id TEXT,
    digest TEXT,
    path TEXT
);
"""

FAKE_HERDR_TEMPLATE = r'''#!__PYTHON__
import json
import os
import sys

STATE_PATH = __STATE_PATH__
CALLS_PATH = __CALLS_PATH__


def load_state():
    with open(STATE_PATH, "r", encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state):
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp_path, STATE_PATH)


def emit(payload):
    sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
    sys.stdout.flush()


def parse_opts(args, value_flags, bool_flags):
    pos = []
    opts = {}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in bool_flags:
            opts[tok] = True
            i += 1
        elif tok in value_flags:
            if i + 1 < len(args):
                opts[tok] = args[i + 1]
                i += 2
            else:
                opts[tok] = ""
                i += 1
        elif tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in value_flags:
                opts[flag] = val
                i += 1
            else:
                pos.append(tok)
                i += 1
        else:
            pos.append(tok)
            i += 1
    return pos, opts


def main():
    argv = sys.argv[1:]
    herdr_env = sorted(k for k in os.environ if k.startswith("HERDR_"))
    with open(CALLS_PATH, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"argv": argv, "herdr_env": herdr_env}) + "\n")

    state = load_state()
    if state.get("fail_all"):
        emit(
            {
                "error": {
                    "code": "server_unavailable",
                    "message": "herdr server unavailable",
                },
                "id": "cli:error",
            }
        )
        return 1

    if argv[:2] == ["workspace", "list"]:
        workspaces = []
        for ws_id, ws in state["workspaces"].items():
            pane_count = sum(
                1 for p in state["panes"].values() if p["workspace_id"] == ws_id
            )
            workspaces.append(
                {
                    "active_tab_id": ws["active_tab_id"],
                    "agent_status": ws["agent_status"],
                    "focused": ws["focused"],
                    "label": ws["label"],
                    "number": ws["number"],
                    "pane_count": pane_count,
                    "tab_count": ws["tab_count"],
                    "workspace_id": ws["workspace_id"],
                }
            )
        emit(
            {
                "id": "cli:workspace:list",
                "result": {
                    "type": "workspace_list",
                    "workspaces": workspaces,
                },
            }
        )
        return 0

    if argv[:2] == ["workspace", "create"]:
        _, opts = parse_opts(argv[2:], {"--label", "--cwd"}, {"--no-focus"})
        num = state["next_ws_num"]
        state["next_ws_num"] = num + 1
        ws_id = f"w{num}"
        tab_id = f"{ws_id}:t1"
        pane_id = f"{ws_id}:p1"
        term_id = f"term_{ws_id}p1"
        cwd = opts.get("--cwd", "/tmp")
        label = opts.get("--label", str(num))
        focused = not opts.get("--no-focus", False)

        ws = {
            "active_tab_id": tab_id,
            "agent_status": "unknown",
            "focused": focused,
            "label": label,
            "number": num,
            "tab_count": 1,
            "workspace_id": ws_id,
            "next_pane_num": 2,
        }
        root_pane = {
            "agent_status": "unknown",
            "cwd": cwd,
            "focused": focused,
            "foreground_cwd": cwd,
            "pane_id": pane_id,
            "revision": 0,
            "scroll": {
                "max_offset_from_bottom": 0,
                "offset_from_bottom": 0,
                "viewport_rows": 40,
            },
            "tab_id": tab_id,
            "terminal_id": term_id,
            "workspace_id": ws_id,
        }
        state["workspaces"][ws_id] = ws
        state["panes"][pane_id] = root_pane
        save_state(state)

        emit(
            {
                "id": "cli:workspace:create",
                "result": {
                    "root_pane": root_pane,
                    "tab": {
                        "agent_status": "unknown",
                        "focused": focused,
                        "label": "1",
                        "number": 1,
                        "pane_count": 1,
                        "tab_id": tab_id,
                        "workspace_id": ws_id,
                    },
                    "type": "workspace_created",
                    "workspace": {
                        "active_tab_id": tab_id,
                        "agent_status": "unknown",
                        "focused": focused,
                        "label": label,
                        "number": num,
                        "pane_count": 1,
                        "tab_count": 1,
                        "workspace_id": ws_id,
                    },
                },
            }
        )
        return 0

    if argv[:2] == ["pane", "list"]:
        _, opts = parse_opts(argv[2:], {"--workspace"}, set())
        ws_id = opts.get("--workspace")
        if ws_id is not None and ws_id not in state["workspaces"]:
            emit(
                {
                    "error": {
                        "code": "workspace_not_found",
                        "message": f"workspace {ws_id} not found",
                    },
                    "id": "cli:pane:list",
                }
            )
            return 1
        panes = [
            p
            for p in state["panes"].values()
            if ws_id is None or p["workspace_id"] == ws_id
        ]
        emit(
            {
                "id": "cli:pane:list",
                "result": {
                    "panes": panes,
                    "type": "pane_list",
                },
            }
        )
        return 0

    if argv[:2] == ["pane", "split"]:
        pos, opts = parse_opts(argv[2:], {"--direction", "--cwd"}, set())
        if not pos:
            emit(
                {
                    "error": {"code": "invalid_args", "message": "missing pane_id"},
                    "id": "cli:pane:split",
                }
            )
            return 1
        src_pane_id = pos[0]
        if src_pane_id not in state["panes"]:
            emit(
                {
                    "error": {
                        "code": "pane_not_found",
                        "message": f"pane {src_pane_id} not found",
                    },
                    "id": "cli:pane:split",
                }
            )
            return 1
        src_pane = state["panes"][src_pane_id]
        ws_id = src_pane["workspace_id"]
        ws = state["workspaces"][ws_id]
        pnum = ws["next_pane_num"]
        ws["next_pane_num"] = pnum + 1
        new_pane_id = f"{ws_id}:p{pnum}"
        cwd = opts.get("--cwd", src_pane.get("cwd", "/tmp"))
        new_pane = {
            "agent_status": "unknown",
            "cwd": cwd,
            "focused": False,
            "foreground_cwd": cwd,
            "pane_id": new_pane_id,
            "revision": 0,
            "scroll": {
                "max_offset_from_bottom": 0,
                "offset_from_bottom": 0,
                "viewport_rows": 18,
            },
            "tab_id": src_pane["tab_id"],
            "terminal_id": f"term_{ws_id}p{pnum}",
            "workspace_id": ws_id,
        }
        state["panes"][new_pane_id] = new_pane
        save_state(state)
        emit(
            {
                "id": "cli:pane:split",
                "result": {
                    "pane": new_pane,
                    "type": "pane_info",
                },
            }
        )
        return 0

    if argv[:2] == ["pane", "run"]:
        if len(argv) < 4:
            emit(
                {
                    "error": {
                        "code": "invalid_args",
                        "message": "missing pane_id or command",
                    },
                    "id": "cli:pane:run",
                }
            )
            return 1
        pane_id = argv[2]
        if pane_id not in state["panes"]:
            emit(
                {
                    "error": {
                        "code": "pane_not_found",
                        "message": f"pane {pane_id} not found",
                    },
                    "id": "cli:pane:run",
                }
            )
            return 1
        return 0

    if argv[:2] == ["pane", "rename"]:
        if len(argv) < 4:
            emit(
                {
                    "error": {
                        "code": "invalid_args",
                        "message": "missing pane_id or name",
                    },
                    "id": "cli:pane:rename",
                }
            )
            return 1
        pane_id = argv[2]
        label = argv[3]
        if pane_id not in state["panes"]:
            emit(
                {
                    "error": {
                        "code": "pane_not_found",
                        "message": f"pane {pane_id} not found",
                    },
                    "id": "cli:pane:rename",
                }
            )
            return 1
        pane = state["panes"][pane_id]
        pane["label"] = label
        save_state(state)
        emit(
            {
                "id": "cli:pane:rename",
                "result": {
                    "pane": pane,
                    "type": "pane_info",
                },
            }
        )
        return 0

    if argv[:2] == ["pane", "report-agent"]:
        pos, opts = parse_opts(argv[2:], {"--source", "--agent", "--state"}, set())
        if not pos:
            emit(
                {
                    "error": {"code": "invalid_args", "message": "missing pane_id"},
                    "id": "cli:pane:report-agent",
                }
            )
            return 1
        pane_id = pos[0]
        if pane_id not in state["panes"]:
            emit(
                {
                    "error": {
                        "code": "pane_not_found",
                        "message": f"pane {pane_id} not found",
                    },
                    "id": "cli:pane:report-agent",
                }
            )
            return 1
        pane = state["panes"][pane_id]
        if "--agent" in opts:
            pane["agent"] = opts["--agent"]
        if "--state" in opts:
            pane["agent_status"] = opts["--state"]
        save_state(state)
        return 0

    if argv[:2] == ["pane", "close"]:
        if len(argv) < 3:
            emit(
                {
                    "error": {"code": "invalid_args", "message": "missing pane_id"},
                    "id": "cli:pane:close",
                }
            )
            return 1
        pane_id = argv[2]
        not_found = state.get("fail_close_not_found", [])
        if pane_id in not_found or pane_id not in state["panes"]:
            state["panes"].pop(pane_id, None)
            save_state(state)
            emit(
                {
                    "error": {
                        "code": "pane_not_found",
                        "message": f"pane {pane_id} not found",
                    },
                    "id": "cli:pane:close",
                }
            )
            return 1
        del state["panes"][pane_id]
        save_state(state)
        emit({"id": "cli:pane:close", "result": {"type": "ok"}})
        return 0

    emit(
        {
            "error": {
                "code": "unknown_command",
                "message": f"unsupported command: {argv}",
            },
            "id": "cli:error",
        }
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
'''


def make_base_timestamp() -> float:
    """Return a local timestamp safely away from a year boundary."""
    now = time.localtime()
    if now.tm_mon == 1 and now.tm_mday == 1 and now.tm_hour == 0 and now.tm_min < 15:
        return float(
            time.mktime((now.tm_year, 1, 1, 0, 5, 0, 0, 0, -1))
        )
    return float(int(time.time()) - 300)


def format_log_stamp(ts: float) -> str:
    """Format epoch seconds as local MMDD-HHMMSS matching fleet.py live logs."""
    return time.strftime("%m%d-%H%M%S", time.localtime(ts))


def parse_cli_flags(
    args: list[str], value_flags: set[str], bool_flags: set[str]
) -> tuple[list[str], dict[str, Any]]:
    """Parse CLI options in any order, supporting --flag val and --flag=val."""
    pos: list[str] = []
    opts: dict[str, Any] = {}
    i = 0
    while i < len(args):
        tok = args[i]
        if tok in bool_flags:
            opts[tok] = True
            i += 1
        elif tok in value_flags and i + 1 < len(args):
            opts[tok] = args[i + 1]
            i += 2
        elif tok.startswith("--") and "=" in tok:
            flag, val = tok.split("=", 1)
            if flag in value_flags:
                opts[flag] = val
                i += 1
            else:
                pos.append(tok)
                i += 1
        else:
            pos.append(tok)
            i += 1
    return pos, opts


def json_has_string(obj: Any, target: str) -> bool:
    """Return True if target appears as an exact string key or value in obj."""
    if isinstance(obj, str):
        return obj == target
    if isinstance(obj, dict):
        return any(
            (isinstance(k, str) and k == target) or json_has_string(v, target)
            for k, v in obj.items()
        )
    if isinstance(obj, list):
        return any(json_has_string(item, target) for item in obj)
    return False


def json_contains_substring(obj: Any, needle: str) -> bool:
    """Return True if needle appears inside any string key or value in obj."""
    if isinstance(obj, str):
        return needle in obj
    if isinstance(obj, dict):
        return any(
            (isinstance(k, str) and needle in k)
            or json_contains_substring(v, needle)
            for k, v in obj.items()
        )
    if isinstance(obj, list):
        return any(json_contains_substring(item, needle) for item in obj)
    return False


class FakeHerdr:
    """Fake herdr 0.9.5 binary backed by JSON state and JSONL call log."""

    def __init__(self, directory: Path) -> None:
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.dir / "herdr_state.json"
        self.calls_path = self.dir / "calls.jsonl"
        self.script_path = self.dir / "herdr"

        initial_state = {
            "next_ws_num": 2,
            "workspaces": {
                "w1": {
                    "active_tab_id": "w1:t1",
                    "agent_status": "unknown",
                    "focused": True,
                    "label": "main",
                    "number": 1,
                    "tab_count": 1,
                    "workspace_id": "w1",
                    "next_pane_num": 2,
                }
            },
            "panes": {
                "w1:p1": {
                    "agent_status": "unknown",
                    "cwd": "/tmp",
                    "focused": True,
                    "foreground_cwd": "/tmp",
                    "pane_id": "w1:p1",
                    "revision": 1,
                    "scroll": {
                        "max_offset_from_bottom": 0,
                        "offset_from_bottom": 0,
                        "viewport_rows": 40,
                    },
                    "tab_id": "w1:t1",
                    "terminal_id": "term_w1p1",
                    "terminal_title": "@vivobook:/tmp",
                    "terminal_title_stripped": "@vivobook:/tmp",
                    "workspace_id": "w1",
                }
            },
            "fail_all": False,
            "fail_close_not_found": [],
        }
        self.write_state(initial_state)

        script = (
            FAKE_HERDR_TEMPLATE.replace("__PYTHON__", sys.executable)
            .replace("__STATE_PATH__", repr(str(self.state_path)))
            .replace("__CALLS_PATH__", repr(str(self.calls_path)))
        )
        self.script_path.write_text(script, encoding="utf-8")
        mode = self.script_path.stat().st_mode
        self.script_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def read_state(self) -> dict[str, Any]:
        return json.loads(self.state_path.read_text(encoding="utf-8"))

    def write_state(self, state: dict[str, Any]) -> None:
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def seed_fleet_workspace(self, ws_num: int = 2) -> str:
        state = self.read_state()
        ws_id = f"w{ws_num}"
        tab_id = f"{ws_id}:t1"
        pane_id = f"{ws_id}:p1"
        state["next_ws_num"] = max(state["next_ws_num"], ws_num + 1)
        state["workspaces"][ws_id] = {
            "active_tab_id": tab_id,
            "agent_status": "unknown",
            "focused": False,
            "label": "fleet",
            "number": ws_num,
            "tab_count": 1,
            "workspace_id": ws_id,
            "next_pane_num": 2,
        }
        state["panes"][pane_id] = {
            "agent_status": "unknown",
            "cwd": "/tmp",
            "focused": False,
            "foreground_cwd": "/tmp",
            "pane_id": pane_id,
            "revision": 0,
            "scroll": {
                "max_offset_from_bottom": 0,
                "offset_from_bottom": 0,
                "viewport_rows": 40,
            },
            "tab_id": tab_id,
            "terminal_id": f"term_{ws_id}p1",
            "workspace_id": ws_id,
        }
        self.write_state(state)
        return ws_id

    def remove_pane(self, pane_id: str) -> None:
        state = self.read_state()
        state["panes"].pop(pane_id, None)
        self.write_state(state)

    def set_fail_all(self, enabled: bool) -> None:
        state = self.read_state()
        state["fail_all"] = enabled
        self.write_state(state)

    def set_fail_close_not_found(self, pane_ids: list[str]) -> None:
        state = self.read_state()
        state["fail_close_not_found"] = list(pane_ids)
        self.write_state(state)

    def read_calls(self, since: int = 0) -> list[dict[str, Any]]:
        if not self.calls_path.exists():
            return []
        lines = [
            line
            for line in self.calls_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return [json.loads(line) for line in lines[since:]]

    def call_count(self) -> int:
        return len(self.read_calls())


class FakeFleetHome:
    """Temporary FLEET_HOME with sqlite fleet.db and live/<provider> logs."""

    def __init__(self, directory: Path, *, create_db: bool = True) -> None:
        self.path = directory
        self.path.mkdir(parents=True, exist_ok=True)
        self.db_path = self.path / "fleet.db"
        if create_db:
            conn = sqlite3.connect(self.db_path)
            try:
                conn.executescript(FLEET_SCHEMA_SQL)
                conn.commit()
            finally:
                conn.close()

    def add_task(
        self,
        task_id: str,
        repo: str,
        *,
        status: str = "running",
        created: float | None = None,
    ) -> None:
        created_ts = created if created is not None else make_base_timestamp() - 10.0
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    repo,
                    "main",
                    "deadbeef0001",
                    f"task {task_id}",
                    "src/",
                    "pytest",
                    1800,
                    status,
                    0,
                    created_ts,
                    None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def add_attempt(
        self,
        attempt_id: str,
        task_id: str,
        *,
        kind: str = "worker",
        status: str = "running",
        started: float | None = None,
        ended: float | None = None,
    ) -> None:
        started_ts = started if started is not None else make_base_timestamp()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    attempt_id,
                    task_id,
                    kind,
                    status,
                    started_ts,
                    ended,
                    None,
                    None,
                    None,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def end_attempt(
        self,
        attempt_id: str,
        *,
        ended: float | None = None,
        status: str = "done",
    ) -> None:
        ended_ts = ended if ended is not None else make_base_timestamp() + 60.0
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE attempts SET status = ?, ended = ? WHERE id = ?",
                (status, ended_ts, attempt_id),
            )
            conn.commit()
        finally:
            conn.close()

    def add_live_log(
        self,
        provider: str,
        ts: float,
        task_id: str,
        kind: str,
        *,
        content: bytes = b"worker output\n",
    ) -> Path:
        log_dir = self.path / "live" / provider
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = format_log_stamp(ts)
        log_path = log_dir / f"{stamp}.{task_id}.{kind}.log"
        log_path.write_bytes(content)
        os.utime(log_path, (ts, ts))
        return log_path


class TestHerdrBridge(unittest.TestCase):
    """Acceptance tests for herdr_bridge.py."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="test-herdr-bridge-")
        self.addCleanup(self._tmpdir.cleanup)
        self.root = Path(self._tmpdir.name).resolve()
        self.bridge_path = Path(__file__).resolve().parent / "herdr_bridge.py"
        self.env_home = self.root / "env_home"
        self.env_home.mkdir()
        self.state_path = self.root / "state" / "state.json"
        self.herdr = FakeHerdr(self.root / "fake_herdr")

    def run_bridge(
        self,
        homes: list[Path],
        *,
        herdr_path: Path | None = None,
        state_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
        extra_args: list[str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.assertTrue(
            self.bridge_path.is_file(),
            f"herdr_bridge.py does not exist at {self.bridge_path}",
        )
        argv = [
            sys.executable,
            str(self.bridge_path),
            "--once",
            "--herdr",
            str(herdr_path if herdr_path is not None else self.herdr.script_path),
            "--state",
            str(state_path if state_path is not None else self.state_path),
        ]
        for home in homes:
            argv.extend(["--home", str(home)])
        if extra_args:
            argv.extend(extra_args)

        env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        env["HOME"] = str(self.env_home)
        if extra_env:
            env.update(extra_env)

        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            env=env,
            stdin=subprocess.DEVNULL,
            timeout=10,
        )

    def read_bridge_state(self, path: Path | None = None) -> Any:
        target = path if path is not None else self.state_path
        self.assertTrue(target.is_file(), f"state file missing: {target}")
        return json.loads(target.read_text(encoding="utf-8"))

    def assert_calls_safe(self, calls: list[dict[str, Any]]) -> None:
        for call in calls:
            argv = call["argv"]
            self.assertGreaterEqual(len(argv), 2, f"unexpected herdr argv: {argv}")
            self.assertNotIn(
                argv[0], FORBIDDEN_GROUPS, f"forbidden herdr command group: {argv}"
            )
            self.assertIn(
                (argv[0], argv[1]),
                ALLOWED_SUBCOMMANDS,
                f"herdr subcommand not in allowlist: {argv}",
            )
            for tok in argv:
                self.assertNotIn(
                    tok, FORBIDDEN_TOKENS, f"forbidden token in herdr argv: {argv}"
                )
                self.assertNotEqual(tok, "w1", f"main workspace w1 touched: {argv}")
                self.assertNotEqual(
                    tok, "w1:p1", f"main pane w1:p1 touched: {argv}"
                )
                self.assertFalse(
                    tok.startswith("w1:"),
                    f"main workspace pane touched: {argv}",
                )
                self.assertNotEqual(
                    tok,
                    "--workspace=w1",
                    f"main workspace targeted via flag: {argv}",
                )
            self.assertEqual(
                call["herdr_env"],
                [],
                f"HERDR_* env vars leaked to herdr subprocess: {call}",
            )

    def extract_pane_ops(
        self, calls: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Collect rename, run, and report-agent ops grouped by pane label."""
        by_pane: dict[str, dict[str, Any]] = {}
        for call in calls:
            argv = call["argv"]
            cmd = tuple(argv[:2])
            if cmd == ("pane", "rename") and len(argv) >= 4:
                pane_id = argv[2]
                by_pane.setdefault(pane_id, {})["label"] = argv[3]
            elif cmd == ("pane", "run") and len(argv) >= 4:
                pane_id = argv[2]
                run_args = argv[3:]
                self.assertEqual(
                    len(run_args),
                    1,
                    f"pane run must pass command as one argv element: {argv}",
                )
                by_pane.setdefault(pane_id, {})["run_cmd"] = run_args[0]
                by_pane[pane_id]["tail_argv"] = shlex.split(run_args[0])
            elif cmd == ("pane", "report-agent"):
                pos, opts = parse_cli_flags(
                    argv[2:], {"--source", "--agent", "--state"}, set()
                )
                self.assertEqual(len(pos), 1, f"unexpected report-agent argv: {argv}")
                pane_id = pos[0]
                by_pane.setdefault(pane_id, {})["report"] = opts

        by_label: dict[str, dict[str, Any]] = {}
        for pane_id, info in by_pane.items():
            if "label" in info:
                by_label[info["label"]] = {"pane_id": pane_id, **info}
        return by_label

    def get_fleet_workspace_id(self) -> str:
        state = self.herdr.read_state()
        matches = [
            ws_id
            for ws_id, ws in state["workspaces"].items()
            if ws["label"] == "fleet"
        ]
        self.assertEqual(
            len(matches), 1, f"expected exactly one fleet workspace, got: {matches}"
        )
        return matches[0]

    def test_creates_fleet_workspace_once_and_not_w1(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-1", "/srv/repos/alpha")
        home.add_attempt("worker_001", "task-1", kind="worker", status="running", started=ts)
        home.add_live_log("vibe", ts + 1, "task-1", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)

        calls1 = self.herdr.read_calls()
        self.assert_calls_safe(calls1)
        create_calls1 = [c for c in calls1 if c["argv"][:2] == ["workspace", "create"]]
        self.assertEqual(len(create_calls1), 1)
        _, create_opts = parse_cli_flags(
            create_calls1[0]["argv"][2:], {"--label", "--cwd"}, {"--no-focus"}
        )
        self.assertEqual(create_opts.get("--label"), "fleet")
        self.assertTrue(create_opts.get("--no-focus"))

        fleet_ws_id = self.get_fleet_workspace_id()
        self.assertNotEqual(fleet_ws_id, "w1")

        # Add a second attempt and run again: fleet workspace must not be created again.
        offset = self.herdr.call_count()
        home.add_task("task-2", "/srv/repos/beta")
        home.add_attempt("worker_002", "task-2", kind="worker", status="running", started=ts + 5)
        home.add_live_log("codex", ts + 6, "task-2", "worker")

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        create_calls2 = [c for c in calls2 if c["argv"][:2] == ["workspace", "create"]]
        self.assertEqual(create_calls2, [])
        self.assertEqual(self.get_fleet_workspace_id(), fleet_ws_id)

    def test_reuses_preexisting_fleet_workspace_without_recreating(self) -> None:
        fleet_ws_id = self.herdr.seed_fleet_workspace(ws_num=2)
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-pre", "/srv/repos/gamma")
        home.add_attempt("worker_pre", "task-pre", kind="worker", status="running", started=ts)
        log_path = home.add_live_log("vibe", ts + 2, "task-pre", "worker")

        proc = self.run_bridge([home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self.herdr.read_calls()
        self.assert_calls_safe(calls)
        create_calls = [c for c in calls if c["argv"][:2] == ["workspace", "create"]]
        self.assertEqual(create_calls, [])

        panes = self.extract_pane_ops(calls)
        label = "gamma/task-pre worker vibe"
        self.assertIn(label, panes)
        pane_id = panes[label]["pane_id"]
        self.assertTrue(pane_id.startswith(f"{fleet_ws_id}:"))
        self.assertEqual(
            panes[label]["tail_argv"], ["tail", "-n", "200", "-F", str(log_path)]
        )

    def test_active_worker_and_review_attempts_setup_and_ended_ignored(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("fix-parser", "/home/dev/projects/alpha")
        home.add_task("audit-auth", "/srv/repos/beta")
        home.add_task("finished-task", "/srv/repos/gamma")

        home.add_attempt(
            "worker_a1", "fix-parser", kind="worker", status="running", started=ts
        )
        home.add_attempt(
            "review_b1", "audit-auth", kind="review", status="launching", started=ts + 2
        )
        home.add_attempt(
            "worker_done",
            "finished-task",
            kind="worker",
            status="done",
            started=ts - 20,
            ended=ts + 10,
        )

        # Include non-UTF-8 bytes to verify the bridge never tries to read log contents.
        log1 = home.add_live_log(
            "vibe", ts + 1, "fix-parser", "worker", content=b"\xff\xfe\x00binary\n"
        )
        log2 = home.add_live_log(
            "antigravity", ts + 3, "audit-auth", "review", content=b"\x80\x81raw\n"
        )
        home.add_live_log("codex", ts - 19, "finished-task", "worker")

        proc = self.run_bridge([home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self.herdr.read_calls()
        self.assert_calls_safe(calls)

        fleet_ws_id = self.get_fleet_workspace_id()
        panes = self.extract_pane_ops(calls)
        label1 = "alpha/fix-parser worker vibe"
        label2 = "beta/audit-auth review antigravity"
        self.assertEqual(set(panes.keys()), {label1, label2})

        p1 = panes[label1]
        p2 = panes[label2]
        self.assertNotEqual(p1["pane_id"], p2["pane_id"])
        self.assertTrue(p1["pane_id"].startswith(f"{fleet_ws_id}:"))
        self.assertTrue(p2["pane_id"].startswith(f"{fleet_ws_id}:"))

        self.assertEqual(p1["tail_argv"], ["tail", "-n", "200", "-F", str(log1)])
        self.assertEqual(
            p1["report"],
            {
                "--source": "fleet-herdr-bridge",
                "--agent": "vibe",
                "--state": "working",
            },
        )

        self.assertEqual(p2["tail_argv"], ["tail", "-n", "200", "-F", str(log2)])
        self.assertEqual(
            p2["report"],
            {
                "--source": "fleet-herdr-bridge",
                "--agent": "antigravity",
                "--state": "working",
            },
        )

        # At least one split must occur to host two active attempts, with --direction down.
        split_calls = [c for c in calls if c["argv"][:2] == ["pane", "split"]]
        self.assertGreaterEqual(len(split_calls), 1)
        for sc in split_calls:
            pos, opts = parse_cli_flags(sc["argv"][2:], {"--direction", "--cwd"}, set())
            self.assertEqual(opts.get("--direction"), "down")
            self.assertEqual(len(pos), 1)
            self.assertTrue(pos[0].startswith(f"{fleet_ws_id}:"))

        state = self.read_bridge_state()
        self.assertTrue(json_has_string(state, p1["pane_id"]))
        self.assertTrue(json_has_string(state, p2["pane_id"]))
        self.assertFalse(json_contains_substring(state, "worker_done"))

    def test_selects_newest_live_log_within_60s_window_and_matching_kind(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-pick", "/srv/repos/delta")
        home.add_attempt(
            "worker_pick", "task-pick", kind="worker", status="running", started=ts
        )

        # Too old (earlier than started - 60 s)
        home.add_live_log("codex", ts - 180, "task-pick", "worker")
        # Within window, older
        home.add_live_log("vibe", ts - 10, "task-pick", "worker")
        # Within window, newest matching kind
        newest_log = home.add_live_log("antigravity", ts + 4, "task-pick", "worker")
        # Even newer, but wrong kind (review instead of worker)
        home.add_live_log("codex", ts + 10, "task-pick", "review")

        proc = self.run_bridge([home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self.herdr.read_calls()
        self.assert_calls_safe(calls)

        panes = self.extract_pane_ops(calls)
        label = "delta/task-pick worker antigravity"
        self.assertEqual(set(panes.keys()), {label})
        self.assertEqual(
            panes[label]["tail_argv"], ["tail", "-n", "200", "-F", str(newest_log)]
        )
        self.assertEqual(panes[label]["report"].get("--agent"), "antigravity")

    def test_idempotent_second_pass_makes_no_create_split_run_or_close_calls(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-1", "/srv/repos/alpha")
        home.add_task("task-2", "/srv/repos/beta")
        home.add_attempt("worker_1", "task-1", kind="worker", status="running", started=ts)
        home.add_attempt("worker_2", "task-2", kind="worker", status="running", started=ts + 1)
        home.add_live_log("vibe", ts + 1, "task-1", "worker")
        home.add_live_log("codex", ts + 2, "task-2", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        mutating = [
            c["argv"]
            for c in calls2
            if tuple(c["argv"][:2])
            in {
                ("workspace", "create"),
                ("pane", "split"),
                ("pane", "run"),
                ("pane", "close"),
            }
        ]
        self.assertEqual(mutating, [], f"unexpected mutating calls on idle pass: {mutating}")

    def test_ended_attempt_closes_pane_and_drops_from_state(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-1", "/srv/repos/alpha")
        home.add_task("task-2", "/srv/repos/beta")
        home.add_attempt("worker_end_1", "task-1", kind="worker", status="running", started=ts)
        home.add_attempt("worker_stay_2", "task-2", kind="worker", status="running", started=ts + 1)
        home.add_live_log("vibe", ts + 1, "task-1", "worker")
        home.add_live_log("codex", ts + 2, "task-2", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        panes1 = self.extract_pane_ops(self.herdr.read_calls())
        pane1 = panes1["alpha/task-1 worker vibe"]["pane_id"]
        pane2 = panes1["beta/task-2 worker codex"]["pane_id"]

        home.end_attempt("worker_end_1", ended=ts + 90, status="done")
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        close_calls = [c["argv"] for c in calls2 if c["argv"][:2] == ["pane", "close"]]
        self.assertEqual(close_calls, [["pane", "close", pane1]])

        herdr_panes = self.herdr.read_state()["panes"]
        self.assertNotIn(pane1, herdr_panes)
        self.assertIn(pane2, herdr_panes)

        state2 = self.read_bridge_state()
        self.assertFalse(json_has_string(state2, pane1))
        self.assertFalse(json_contains_substring(state2, "worker_end_1"))
        self.assertTrue(json_has_string(state2, pane2))

        # Third pass must not attempt to close pane1 again.
        offset3 = self.herdr.call_count()
        proc3 = self.run_bridge([home.path])
        self.assertEqual(proc3.returncode, 0, proc3.stderr)
        calls3 = self.herdr.read_calls(since=offset3)
        self.assertEqual(
            [c for c in calls3 if c["argv"][:2] == ["pane", "close"]], []
        )

    def test_pane_gone_from_herdr_dropped_without_close_call(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-gone", "/srv/repos/alpha")
        home.add_task("task-keep", "/srv/repos/beta")
        home.add_attempt("worker_gone", "task-gone", kind="worker", status="running", started=ts)
        home.add_attempt("worker_keep", "task-keep", kind="worker", status="running", started=ts + 1)
        home.add_live_log("vibe", ts + 1, "task-gone", "worker")
        home.add_live_log("codex", ts + 2, "task-keep", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        panes1 = self.extract_pane_ops(self.herdr.read_calls())
        pane_gone = panes1["alpha/task-gone worker vibe"]["pane_id"]
        pane_keep = panes1["beta/task-keep worker codex"]["pane_id"]

        # Simulate pane_gone disappearing externally before pass 2.
        self.herdr.remove_pane(pane_gone)
        home.end_attempt("worker_gone", ended=ts + 80, status="done")
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        close_calls = [c["argv"] for c in calls2 if c["argv"][:2] == ["pane", "close"]]
        self.assertEqual(close_calls, [])

        state2 = self.read_bridge_state()
        self.assertFalse(json_has_string(state2, pane_gone))
        self.assertFalse(json_contains_substring(state2, "worker_gone"))
        self.assertTrue(json_has_string(state2, pane_keep))

    def test_pane_close_not_found_treated_as_already_gone(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-race", "/srv/repos/alpha")
        home.add_task("task-stay", "/srv/repos/beta")
        home.add_attempt("worker_race", "task-race", kind="worker", status="running", started=ts)
        home.add_attempt("worker_stay", "task-stay", kind="worker", status="running", started=ts + 1)
        home.add_live_log("vibe", ts + 1, "task-race", "worker")
        home.add_live_log("codex", ts + 2, "task-stay", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        panes1 = self.extract_pane_ops(self.herdr.read_calls())
        pane_race = panes1["alpha/task-race worker vibe"]["pane_id"]
        pane_stay = panes1["beta/task-stay worker codex"]["pane_id"]

        # Pane still appears in pane list, but pane close returns exit 1 pane_not_found.
        self.herdr.set_fail_close_not_found([pane_race])
        home.end_attempt("worker_race", ended=ts + 75, status="done")
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        close_calls = [c["argv"] for c in calls2 if c["argv"][:2] == ["pane", "close"]]
        self.assertEqual(close_calls, [["pane", "close", pane_race]])

        state2 = self.read_bridge_state()
        self.assertFalse(json_has_string(state2, pane_race))
        self.assertFalse(json_contains_substring(state2, "worker_race"))
        self.assertTrue(json_has_string(state2, pane_stay))

    def test_two_homes_with_same_attempt_id_do_not_collide(self) -> None:
        home_a = FakeFleetHome(self.root / "home_a")
        home_b = FakeFleetHome(self.root / "home_b")
        ts = make_base_timestamp()

        home_a.add_task("task-a", "/srv/repos/proj-a")
        home_a.add_attempt(
            "worker_shared_id", "task-a", kind="worker", status="running", started=ts
        )
        log_a = home_a.add_live_log("vibe", ts + 1, "task-a", "worker")

        home_b.add_task("task-b", "/srv/repos/proj-b")
        home_b.add_attempt(
            "worker_shared_id", "task-b", kind="worker", status="running", started=ts + 2
        )
        log_b = home_b.add_live_log("codex", ts + 3, "task-b", "worker")

        proc1 = self.run_bridge([home_a.path, home_b.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)

        calls1 = self.herdr.read_calls()
        self.assert_calls_safe(calls1)
        panes1 = self.extract_pane_ops(calls1)

        label_a = "proj-a/task-a worker vibe"
        label_b = "proj-b/task-b worker codex"
        self.assertEqual(set(panes1.keys()), {label_a, label_b})
        pane_a = panes1[label_a]["pane_id"]
        pane_b = panes1[label_b]["pane_id"]
        self.assertNotEqual(pane_a, pane_b)
        self.assertEqual(
            panes1[label_a]["tail_argv"], ["tail", "-n", "200", "-F", str(log_a)]
        )
        self.assertEqual(
            panes1[label_b]["tail_argv"], ["tail", "-n", "200", "-F", str(log_b)]
        )

        # End the attempt only in home_a; home_b's pane must remain open.
        home_a.end_attempt("worker_shared_id", ended=ts + 60, status="done")
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home_a.path, home_b.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        close_calls = [c["argv"] for c in calls2 if c["argv"][:2] == ["pane", "close"]]
        self.assertEqual(close_calls, [["pane", "close", pane_a]])

        state2 = self.read_bridge_state()
        self.assertFalse(json_has_string(state2, pane_a))
        self.assertTrue(json_has_string(state2, pane_b))

    def test_active_attempt_without_live_log_skipped_then_picked_up(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-delayed", "/srv/repos/omega")
        home.add_attempt(
            "worker_delayed", "task-delayed", kind="worker", status="launching", started=ts
        )
        # Only a stale log from earlier than started - 60 s exists on pass 1.
        home.add_live_log("vibe", ts - 120, "task-delayed", "worker")

        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)

        calls1 = self.herdr.read_calls()
        self.assert_calls_safe(calls1)
        self.assertEqual(self.extract_pane_ops(calls1), {})
        if self.state_path.is_file():
            self.assertFalse(
                json_contains_substring(self.read_bridge_state(), "worker_delayed")
            )

        # Now the matching live log appears; pass 2 must pick it up.
        log_path = home.add_live_log("vibe", ts + 3, "task-delayed", "worker")
        offset = self.herdr.call_count()

        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 0, proc2.stderr)

        calls2 = self.herdr.read_calls(since=offset)
        self.assert_calls_safe(calls2)
        panes2 = self.extract_pane_ops(calls2)
        label = "omega/task-delayed worker vibe"
        self.assertIn(label, panes2)
        self.assertEqual(
            panes2[label]["tail_argv"], ["tail", "-n", "200", "-F", str(log_path)]
        )
        self.assertTrue(
            json_has_string(self.read_bridge_state(), panes2[label]["pane_id"])
        )

    def test_main_workspace_never_touched_and_strict_command_allowlist(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-1", "/srv/repos/alpha")
        home.add_task("task-2", "/srv/repos/beta")
        home.add_attempt("worker_s1", "task-1", kind="worker", status="running", started=ts)
        home.add_attempt("review_s2", "task-2", kind="review", status="running", started=ts + 1)
        home.add_live_log("vibe", ts + 1, "task-1", "worker")
        home.add_live_log("antigravity", ts + 2, "task-2", "review")

        main_ws_before = self.herdr.read_state()["workspaces"]["w1"]
        main_pane_before = self.herdr.read_state()["panes"]["w1:p1"]

        # Pass 1: create fleet workspace + 2 attempt panes.
        self.assertEqual(self.run_bridge([home.path]).returncode, 0)
        # Pass 2: no changes.
        self.assertEqual(self.run_bridge([home.path]).returncode, 0)
        # Pass 3: end first attempt -> closes its pane.
        home.end_attempt("worker_s1", ended=ts + 50)
        self.assertEqual(self.run_bridge([home.path]).returncode, 0)
        # Pass 4: end second attempt -> closes its pane.
        home.end_attempt("review_s2", ended=ts + 60)
        self.assertEqual(self.run_bridge([home.path]).returncode, 0)

        all_calls = self.herdr.read_calls()
        self.assertGreater(len(all_calls), 0)
        self.assert_calls_safe(all_calls)

        herdr_state = self.herdr.read_state()
        self.assertEqual(herdr_state["workspaces"]["w1"], main_ws_before)
        self.assertEqual(herdr_state["panes"]["w1:p1"], main_pane_before)

    def test_herdr_env_vars_stripped_from_all_calls(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-env", "/srv/repos/envproj")
        home.add_attempt("worker_env", "task-env", kind="worker", status="running", started=ts)
        home.add_live_log("vibe", ts + 1, "task-env", "worker")

        proc = self.run_bridge(
            [home.path],
            extra_env={
                "HERDR_SOCKET_PATH": "/tmp/parent-herdr.sock",
                "HERDR_PANE_ID": "w1:p1",
                "HERDR_WORKSPACE_ID": "w1",
                "HERDR_CUSTOM_FLAG": "1",
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self.herdr.read_calls()
        self.assertGreaterEqual(len(calls), 4)
        for call in calls:
            self.assertEqual(
                call["herdr_env"],
                [],
                f"HERDR_* variables were not stripped: {call}",
            )

    def test_fleet_db_read_only_unchanged_no_shm_or_wal_created(self) -> None:
        home = FakeFleetHome(self.root / "home_ro")
        ts = make_base_timestamp()
        home.add_task("task-ro", "/srv/repos/roproj")
        home.add_attempt("worker_ro", "task-ro", kind="worker", status="running", started=ts)
        home.add_live_log("vibe", ts + 1, "task-ro", "worker")

        self.assertFalse((home.path / "fleet.db-shm").exists())
        self.assertFalse((home.path / "fleet.db-wal").exists())
        db_bytes_before = home.db_path.read_bytes()
        entries_before = sorted(p.name for p in home.path.iterdir())

        proc = self.run_bridge([home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        self.assertEqual(home.db_path.read_bytes(), db_bytes_before)
        self.assertFalse((home.path / "fleet.db-shm").exists())
        self.assertFalse((home.path / "fleet.db-wal").exists())
        self.assertEqual(sorted(p.name for p in home.path.iterdir()), entries_before)

    def test_reads_active_attempt_from_wal_mode_fleet_db(self) -> None:
        home = FakeFleetHome(self.root / "home_wal", create_db=False)
        conn = sqlite3.connect(home.db_path)
        self.addCleanup(conn.close)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.executescript(FLEET_SCHEMA_SQL)
        ts = make_base_timestamp()
        conn.execute(
            "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "wal-task",
                "/srv/repos/walproj",
                "main",
                "abc12345",
                "wal task",
                "src/",
                "ok",
                600,
                "running",
                0,
                ts - 10,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("worker_wal", "wal-task", "worker", "running", ts, None, None, None, None),
        )
        conn.commit()
        self.assertTrue((home.path / "fleet.db-wal").exists())
        log_path = home.add_live_log("vibe", ts + 1, "wal-task", "worker")

        proc = self.run_bridge([home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)

        calls = self.herdr.read_calls()
        self.assert_calls_safe(calls)
        panes = self.extract_pane_ops(calls)
        label = "walproj/wal-task worker vibe"
        self.assertIn(label, panes)
        self.assertEqual(
            panes[label]["tail_argv"], ["tail", "-n", "200", "-F", str(log_path)]
        )

    def test_missing_fleet_db_skipped_gracefully_with_stderr(self) -> None:
        missing_home = self.root / "no_db_home"
        missing_home.mkdir()

        proc = self.run_bridge([missing_home])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(
            proc.stderr.strip(),
            "expected a diagnostic line on stderr for missing fleet.db",
        )
        self.assertFalse((missing_home / "fleet.db").exists())
        self.assert_calls_safe(self.herdr.read_calls())

    def test_missing_db_home_does_not_block_valid_home(self) -> None:
        missing_home = self.root / "missing_home"
        missing_home.mkdir()

        valid_home = FakeFleetHome(self.root / "valid_home")
        ts = make_base_timestamp()
        valid_home.add_task("task-ok", "/srv/repos/goodproj")
        valid_home.add_attempt(
            "worker_ok", "task-ok", kind="worker", status="running", started=ts
        )
        log_path = valid_home.add_live_log("vibe", ts + 1, "task-ok", "worker")

        proc = self.run_bridge([missing_home, valid_home.path])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(proc.stderr.strip())

        calls = self.herdr.read_calls()
        self.assert_calls_safe(calls)
        panes = self.extract_pane_ops(calls)
        label = "goodproj/task-ok worker vibe"
        self.assertIn(label, panes)
        self.assertEqual(
            panes[label]["tail_argv"], ["tail", "-n", "200", "-F", str(log_path)]
        )

    def test_herdr_nonzero_exit_returns_1_and_keeps_valid_state_json(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-1", "/srv/repos/alpha")
        home.add_attempt("worker_fail", "task-1", kind="worker", status="running", started=ts)
        home.add_live_log("vibe", ts + 1, "task-1", "worker")

        # Seed valid bridge state via an initial healthy pass.
        proc1 = self.run_bridge([home.path])
        self.assertEqual(proc1.returncode, 0, proc1.stderr)
        panes1 = self.extract_pane_ops(self.herdr.read_calls())
        pane_id = panes1["alpha/task-1 worker vibe"]["pane_id"]

        # Force every herdr invocation to fail with exit 1.
        self.herdr.set_fail_all(True)
        proc2 = self.run_bridge([home.path])
        self.assertEqual(proc2.returncode, 1)
        self.assertTrue(proc2.stderr.strip())

        state = self.read_bridge_state()
        self.assertIsInstance(state, dict)
        self.assertTrue(json_has_string(state, pane_id))

    def test_missing_herdr_binary_returns_1_and_keeps_valid_state_json(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-miss-bin", "/srv/repos/alpha")
        home.add_attempt(
            "worker_miss_bin", "task-miss-bin", kind="worker", status="running", started=ts
        )
        home.add_live_log("vibe", ts + 1, "task-miss-bin", "worker")

        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text("{}\n", encoding="utf-8")

        missing_herdr = self.root / "does-not-exist-herdr"
        proc = self.run_bridge([home.path], herdr_path=missing_herdr)
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(proc.stderr.strip())

        state = self.read_bridge_state()
        self.assertIsInstance(state, dict)

    def test_creates_missing_state_parent_directories(self) -> None:
        home = FakeFleetHome(self.root / "home1")
        ts = make_base_timestamp()
        home.add_task("task-dir", "/srv/repos/dirproj")
        home.add_attempt("worker_dir", "task-dir", kind="worker", status="running", started=ts)
        home.add_live_log("vibe", ts + 1, "task-dir", "worker")

        nested_state = self.root / "a" / "b" / "c" / "state.json"
        self.assertFalse(nested_state.parent.exists())

        proc = self.run_bridge([home.path], state_path=nested_state)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(nested_state.is_file())
        state = self.read_bridge_state(nested_state)
        self.assertIsInstance(state, dict)


if __name__ == "__main__":
    unittest.main()

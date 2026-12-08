#!/usr/bin/env python3
"""Show headless fleet workers and reviewers as panes/agents in herdr."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any

DEFAULT_HOMES: tuple[str, ...] = ("~/.fleet", "~/.fleet-phase3")
DEFAULT_INTERVAL: float = 10.0
DEFAULT_HERDR: str = "herdr"
DEFAULT_STATE: str = "~/.local/state/fleet-herdr-bridge/state.json"

HERDR_TIMEOUT_SECONDS: float = 5.0
SQLITE_TIMEOUT_SECONDS: float = 2.0
LOG_WINDOW_SECONDS: float = 60.0
BRIDGE_SOURCE: str = "fleet-herdr-bridge"
WORK_CWD: str = "/tmp"

STAMP_RE: re.Pattern[str] = re.compile(r"^\d{4}-\d{6}$")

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

_stop_requested: bool = False


class HerdrError(Exception):
    """Raised when a herdr CLI invocation fails or returns unexpected output."""


class StateError(Exception):
    """Raised when the bridge state file cannot be read or parsed."""


@dataclass(frozen=True)
class ActiveAttempt:
    attempt_id: str
    task_id: str
    kind: str
    started: float
    project: str


@dataclass(frozen=True)
class HomeSnapshot:
    active_ids: frozenset[str]
    active_attempts: tuple[ActiveAttempt, ...]


@dataclass(frozen=True)
class PendingPane:
    home_key: str
    attempt: ActiveAttempt
    provider: str
    log_path: Path


def log_err(message: str) -> None:
    one_line = " ".join(message.splitlines()).strip()
    sys.stderr.write(f"herdr_bridge: {one_line}\n")
    sys.stderr.flush()


def _handle_signal(signum: int, _frame: Any) -> None:
    global _stop_requested
    _stop_requested = True


def sleep_interruptible(seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not _stop_requested:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.2, remaining))


def project_name_from_repo(repo: Any) -> str:
    if not isinstance(repo, str):
        return "unknown"
    cleaned = repo.rstrip("/")
    if not cleaned:
        return "unknown"
    name = Path(cleaned).name
    return name if name else "unknown"


def query_fleet_home(home: Path) -> HomeSnapshot | None:
    db_path = home / "fleet.db"
    try:
        if not db_path.is_file():
            log_err(f"skipping {home}: fleet.db not found")
            return None
        has_wal = (home / "fleet.db-wal").exists()
        has_shm = (home / "fleet.db-shm").exists()
        uri = db_path.as_uri() + "?mode=ro"
        if not has_wal and not has_shm:
            uri += "&immutable=1"
    except OSError as exc:
        log_err(f"skipping {home}: {exc}")
        return None

    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_TIMEOUT_SECONDS)
        rows = conn.execute(
            "SELECT a.id, a.task_id, a.kind, a.started, t.repo "
            "FROM attempts AS a "
            "LEFT JOIN tasks AS t ON t.id = a.task_id "
            "WHERE a.ended IS NULL "
            "ORDER BY a.started ASC, a.id ASC"
        ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        log_err(f"skipping {home}: failed to query fleet.db: {exc}")
        return None
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    active_ids: set[str] = set()
    active_attempts: list[ActiveAttempt] = []
    for row in rows:
        attempt_id, task_id, kind, started, repo = row
        if not isinstance(attempt_id, str) or not attempt_id:
            continue
        active_ids.add(attempt_id)
        if started is None:
            continue
        try:
            started_ts = float(started)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(started_ts):
            continue
        if not isinstance(task_id, str) or not task_id:
            continue
        if not isinstance(kind, str) or not kind:
            continue
        active_attempts.append(
            ActiveAttempt(
                attempt_id=attempt_id,
                task_id=task_id,
                kind=kind,
                started=started_ts,
                project=project_name_from_repo(repo),
            )
        )

    return HomeSnapshot(
        active_ids=frozenset(active_ids),
        active_attempts=tuple(active_attempts),
    )


def parse_log_stamp_near(stamp: str, started: float) -> float | None:
    month = int(stamp[0:2])
    day = int(stamp[2:4])
    hour = int(stamp[5:7])
    minute = int(stamp[7:9])
    second = int(stamp[9:11])
    try:
        started_year = time.localtime(started).tm_year
    except (OverflowError, OSError, ValueError):
        return None

    best_ts: float | None = None
    best_diff: float | None = None
    for year in (started_year - 1, started_year, started_year + 1):
        try:
            datetime(year, month, day, hour, minute, second)
            cand_ts = time.mktime((year, month, day, hour, minute, second, 0, 0, -1))
        except (ValueError, OverflowError):
            continue
        diff = abs(cand_ts - started)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_ts = cand_ts
    return best_ts


def find_live_log(
    home: Path, task_id: str, kind: str, started: float
) -> tuple[str, Path] | None:
    live_dir = home / "live"
    try:
        if not live_dir.is_dir():
            return None
        provider_dirs = list(live_dir.iterdir())
    except OSError:
        return None

    suffix = f".{task_id}.{kind}.log"
    min_ts = started - LOG_WINDOW_SECONDS
    best: tuple[float, str, str, Path] | None = None

    for provider_dir in provider_dirs:
        try:
            if not provider_dir.is_dir():
                continue
            provider = provider_dir.name
            if not provider:
                continue
            entries = list(provider_dir.iterdir())
        except OSError:
            continue

        for entry in entries:
            name = entry.name
            if not name.endswith(suffix):
                continue
            prefix = name[: -len(suffix)]
            if not STAMP_RE.fullmatch(prefix):
                continue
            try:
                if not entry.is_file():
                    continue
            except OSError:
                continue
            name_ts = parse_log_stamp_near(prefix, started)
            if name_ts is None or name_ts < min_ts:
                continue
            path_str = str(entry)
            candidate = (name_ts, path_str, provider, entry)
            if best is None or (candidate[0], candidate[1]) > (best[0], best[1]):
                best = candidate

    if best is None:
        return None
    return best[2], best[3]


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"workspace_id": None, "attempts": {}}

    try:
        raw = state_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StateError(f"failed to read state file {state_path}: {exc}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StateError(f"invalid JSON in state file {state_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise StateError(f"state file {state_path} must contain a JSON object")

    workspace_id = data.get("workspace_id")
    if workspace_id is not None and not isinstance(workspace_id, str):
        raise StateError(f"invalid workspace_id in state file {state_path}")

    raw_attempts = data.get("attempts", {})
    if not isinstance(raw_attempts, dict):
        raise StateError(f"invalid attempts table in state file {state_path}")

    attempts: dict[str, dict[str, dict[str, str]]] = {}
    for home_key, home_entries in raw_attempts.items():
        if not isinstance(home_key, str) or not isinstance(home_entries, dict):
            raise StateError(f"invalid home entry in state file {state_path}")
        cleaned_home: dict[str, dict[str, str]] = {}
        for attempt_id, entry in home_entries.items():
            if not isinstance(attempt_id, str) or not isinstance(entry, dict):
                raise StateError(f"invalid attempt entry in state file {state_path}")
            pane_id = entry.get("pane_id")
            terminal_id = entry.get("terminal_id")
            if (
                not isinstance(pane_id, str)
                or not pane_id
                or not isinstance(terminal_id, str)
                or not terminal_id
            ):
                raise StateError(
                    f"invalid pane metadata for {attempt_id} in state file {state_path}"
                )
            cleaned_home[attempt_id] = {
                "pane_id": pane_id,
                "terminal_id": terminal_id,
            }
        if cleaned_home:
            attempts[home_key] = cleaned_home

    return {"workspace_id": workspace_id, "attempts": attempts}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    payload: dict[str, Any] = {}
    workspace_id = state.get("workspace_id")
    if isinstance(workspace_id, str) and workspace_id:
        payload["workspace_id"] = workspace_id
    attempts = state.get("attempts", {})
    cleaned_attempts = {
        home_key: dict(home_entries)
        for home_key, home_entries in attempts.items()
        if home_entries
    }
    if cleaned_attempts:
        payload["attempts"] = cleaned_attempts

    state_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{state_path.name}.",
        suffix=".tmp",
        dir=str(state_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, state_path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class HerdrClient:
    def __init__(self, executable: str, timeout: float = HERDR_TIMEOUT_SECONDS) -> None:
        self.executable = executable
        self.timeout = timeout

    def _run(
        self,
        args: list[str],
        *,
        expect_json: bool = True,
        allow_pane_not_found: bool = False,
    ) -> tuple[dict[str, Any] | None, bool]:
        if len(args) < 2 or (args[0], args[1]) not in ALLOWED_SUBCOMMANDS:
            raise HerdrError(f"disallowed herdr command: {args!r}")

        env = {k: v for k, v in os.environ.items() if not k.startswith("HERDR_")}
        argv = [self.executable, *args]
        try:
            proc = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=env,
                timeout=self.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise HerdrError(
                f"herdr {' '.join(args[:2])} timed out after {self.timeout}s"
            ) from exc
        except OSError as exc:
            raise HerdrError(f"failed to execute {self.executable}: {exc}") from exc

        stdout = proc.stdout.strip()
        if proc.returncode != 0:
            parsed_err: dict[str, Any] | None = None
            if stdout:
                try:
                    obj = json.loads(stdout)
                    if isinstance(obj, dict):
                        parsed_err = obj
                except json.JSONDecodeError:
                    parsed_err = None

            if (
                allow_pane_not_found
                and proc.returncode == 1
                and parsed_err is not None
                and isinstance(parsed_err.get("error"), dict)
                and parsed_err["error"].get("code") == "pane_not_found"
            ):
                return parsed_err, True

            detail = ""
            if parsed_err is not None and isinstance(parsed_err.get("error"), dict):
                code = parsed_err["error"].get("code", "")
                msg = parsed_err["error"].get("message", "")
                detail = f"{code}: {msg}".strip(": ")
            elif proc.stderr.strip():
                detail = proc.stderr.strip()
            elif stdout:
                detail = stdout
            suffix = f" ({detail})" if detail else ""
            raise HerdrError(
                f"herdr {' '.join(args[:2])} exited {proc.returncode}{suffix}"
            )

        if not expect_json and not stdout:
            return None, False

        if not stdout:
            raise HerdrError(f"herdr {' '.join(args[:2])} returned empty stdout")

        try:
            data = json.loads(stdout)
        except json.JSONDecodeError as exc:
            raise HerdrError(
                f"herdr {' '.join(args[:2])} returned invalid JSON: {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise HerdrError(f"herdr {' '.join(args[:2])} returned non-object JSON")
        if "error" in data:
            raise HerdrError(
                f"herdr {' '.join(args[:2])} returned error payload: {data['error']}"
            )
        if expect_json and not isinstance(data.get("result"), dict):
            raise HerdrError(
                f"herdr {' '.join(args[:2])} missing result object in JSON"
            )
        return data, False

    def workspace_list(self) -> list[dict[str, Any]]:
        data, _ = self._run(["workspace", "list"], expect_json=True)
        assert data is not None
        workspaces = data["result"].get("workspaces")
        if not isinstance(workspaces, list):
            raise HerdrError("herdr workspace list missing workspaces list")
        return [ws for ws in workspaces if isinstance(ws, dict)]

    def workspace_create_fleet(self) -> tuple[str, str, str]:
        data, _ = self._run(
            ["workspace", "create", "--label", "fleet", "--no-focus", "--cwd", WORK_CWD],
            expect_json=True,
        )
        assert data is not None
        result = data["result"]
        ws = result.get("workspace")
        root_pane = result.get("root_pane")
        if not isinstance(ws, dict) or not isinstance(root_pane, dict):
            raise HerdrError("herdr workspace create missing workspace or root_pane")
        ws_id = ws.get("workspace_id")
        pane_id = root_pane.get("pane_id")
        term_id = root_pane.get("terminal_id")
        if (
            not isinstance(ws_id, str)
            or not ws_id
            or not isinstance(pane_id, str)
            or not pane_id
            or not isinstance(term_id, str)
            or not term_id
        ):
            raise HerdrError("herdr workspace create returned incomplete ids")
        return ws_id, pane_id, term_id

    def pane_list(self, workspace_id: str) -> list[dict[str, Any]]:
        data, _ = self._run(
            ["pane", "list", "--workspace", workspace_id],
            expect_json=True,
        )
        assert data is not None
        panes = data["result"].get("panes")
        if not isinstance(panes, list):
            raise HerdrError("herdr pane list missing panes list")
        return [pane for pane in panes if isinstance(pane, dict)]

    def pane_split(self, parent_pane_id: str) -> tuple[str, str, str | None]:
        data, _ = self._run(
            ["pane", "split", parent_pane_id, "--direction", "down", "--cwd", WORK_CWD],
            expect_json=True,
        )
        assert data is not None
        pane = data["result"].get("pane")
        if not isinstance(pane, dict):
            raise HerdrError("herdr pane split missing pane object")
        pane_id = pane.get("pane_id")
        term_id = pane.get("terminal_id")
        ws_id = pane.get("workspace_id")
        if (
            not isinstance(pane_id, str)
            or not pane_id
            or not isinstance(term_id, str)
            or not term_id
        ):
            raise HerdrError("herdr pane split returned incomplete pane metadata")
        return pane_id, term_id, ws_id if isinstance(ws_id, str) else None

    def pane_rename(self, pane_id: str, label: str) -> None:
        data, _ = self._run(["pane", "rename", pane_id, label], expect_json=True)
        assert data is not None
        if not isinstance(data["result"].get("pane"), dict):
            raise HerdrError("herdr pane rename missing pane object")

    def pane_run(self, pane_id: str, command: str) -> None:
        self._run(["pane", "run", pane_id, command], expect_json=False)

    def pane_report_agent(self, pane_id: str, provider: str) -> None:
        self._run(
            [
                "pane",
                "report-agent",
                pane_id,
                "--source",
                BRIDGE_SOURCE,
                "--agent",
                provider,
                "--state",
                "working",
            ],
            expect_json=False,
        )

    def pane_close(self, pane_id: str) -> bool:
        _, not_found = self._run(
            ["pane", "close", pane_id],
            expect_json=True,
            allow_pane_not_found=True,
        )
        return not not_found


def select_fleet_workspace(
    workspaces: list[dict[str, Any]], preferred_id: str | None
) -> str | None:
    candidates = [
        ws
        for ws in workspaces
        if ws.get("label") == "fleet"
        and isinstance(ws.get("workspace_id"), str)
        and ws["workspace_id"]
    ]
    if not candidates:
        return None
    if preferred_id is not None:
        for ws in candidates:
            if ws["workspace_id"] == preferred_id:
                return preferred_id

    def sort_key(ws: dict[str, Any]) -> tuple[float, str]:
        num = ws.get("number")
        if isinstance(num, (int, float)) and not isinstance(num, bool):
            return (float(num), ws["workspace_id"])
        return (float("inf"), ws["workspace_id"])

    return min(candidates, key=sort_key)["workspace_id"]


def _drop_state_attempt(
    state: dict[str, Any], home_key: str, attempt_id: str
) -> bool:
    attempts = state["attempts"]
    home_entries = attempts.get(home_key)
    if not home_entries or attempt_id not in home_entries:
        return False
    del home_entries[attempt_id]
    if not home_entries:
        del attempts[home_key]
    return True


def sync_once(
    homes: list[Path],
    herdr: HerdrClient,
    state_path: Path,
    state: dict[str, Any],
) -> bool:
    snapshots: dict[str, HomeSnapshot] = {}
    for home in homes:
        snapshot = query_fleet_home(home)
        if snapshot is not None:
            snapshots[str(home)] = snapshot

    try:
        workspaces = herdr.workspace_list()
    except HerdrError as exc:
        log_err(str(exc))
        return False

    had_herdr_error = False
    fleet_ws_id = select_fleet_workspace(workspaces, state.get("workspace_id"))
    live_panes: dict[str, str] = {}
    fleet_pane_ids: list[str] = []

    if fleet_ws_id is not None:
        try:
            panes = herdr.pane_list(fleet_ws_id)
        except HerdrError as exc:
            log_err(str(exc))
            return False

        for pane in panes:
            if pane.get("workspace_id") != fleet_ws_id:
                continue
            pid = pane.get("pane_id")
            tid = pane.get("terminal_id")
            if isinstance(pid, str) and pid:
                fleet_pane_ids.append(pid)
                if isinstance(tid, str) and tid:
                    live_panes[pid] = tid

        for home_key in snapshots:
            home_entries = state["attempts"].get(home_key, {})
            for attempt_id, entry in list(home_entries.items()):
                pid = entry["pane_id"]
                tid = entry["terminal_id"]
                if pid not in live_panes or live_panes[pid] != tid:
                    if _drop_state_attempt(state, home_key, attempt_id):
                        save_state(state_path, state)

        if not fleet_pane_ids:
            log_err(f"fleet workspace {fleet_ws_id} has no panes")
            return False

        if state.get("workspace_id") != fleet_ws_id:
            state["workspace_id"] = fleet_ws_id
            save_state(state_path, state)
    else:
        changed = False
        if state.get("workspace_id") is not None:
            state["workspace_id"] = None
            changed = True
        for home_key in snapshots:
            home_entries = state["attempts"].get(home_key, {})
            for attempt_id in list(home_entries.keys()):
                if _drop_state_attempt(state, home_key, attempt_id):
                    changed = True
        if changed:
            save_state(state_path, state)

    # Close panes for ended attempts in successfully queried homes.
    if fleet_ws_id is not None:
        for home_key, snapshot in snapshots.items():
            home_entries = state["attempts"].get(home_key, {})
            for attempt_id, entry in list(home_entries.items()):
                if _stop_requested:
                    return not had_herdr_error
                if attempt_id in snapshot.active_ids:
                    continue
                pid = entry["pane_id"]
                tid = entry["terminal_id"]
                if pid not in live_panes or live_panes[pid] != tid:
                    if _drop_state_attempt(state, home_key, attempt_id):
                        save_state(state_path, state)
                    continue
                try:
                    herdr.pane_close(pid)
                except HerdrError as exc:
                    log_err(str(exc))
                    had_herdr_error = True
                    continue
                live_panes.pop(pid, None)
                if pid in fleet_pane_ids:
                    fleet_pane_ids.remove(pid)
                if _drop_state_attempt(state, home_key, attempt_id):
                    save_state(state_path, state)

    # Collect active attempts that do not yet have a live pane.
    pending: list[PendingPane] = []
    for home in homes:
        home_key = str(home)
        snapshot = snapshots.get(home_key)
        if snapshot is None:
            continue
        recorded = state["attempts"].get(home_key, {})
        for attempt in snapshot.active_attempts:
            if attempt.attempt_id in recorded:
                continue
            match = find_live_log(home, attempt.task_id, attempt.kind, attempt.started)
            if match is None:
                continue
            provider, log_path = match
            pending.append(
                PendingPane(
                    home_key=home_key,
                    attempt=attempt,
                    provider=provider,
                    log_path=log_path,
                )
            )

    if not pending or _stop_requested:
        return not had_herdr_error

    # Create the fleet workspace only when at least one active attempt needs a pane.
    if fleet_ws_id is None:
        try:
            ws_id, root_pane_id, root_term_id = herdr.workspace_create_fleet()
        except HerdrError as exc:
            log_err(str(exc))
            return False
        fleet_ws_id = ws_id
        live_panes = {root_pane_id: root_term_id}
        fleet_pane_ids = [root_pane_id]
        state["workspace_id"] = fleet_ws_id
        save_state(state_path, state)

    if not fleet_pane_ids:
        log_err(f"fleet workspace {fleet_ws_id} has no anchor pane to split")
        return False

    anchor_pane_id = fleet_pane_ids[0]

    for item in pending:
        if _stop_requested:
            return not had_herdr_error
        try:
            new_pane_id, new_term_id, new_ws_id = herdr.pane_split(anchor_pane_id)
        except HerdrError as exc:
            log_err(str(exc))
            had_herdr_error = True
            continue

        if new_ws_id is not None and new_ws_id != fleet_ws_id:
            log_err(
                f"pane split returned pane {new_pane_id} in unexpected workspace {new_ws_id}"
            )
            had_herdr_error = True
            continue

        label = (
            f"{item.attempt.project}/{item.attempt.task_id} "
            f"{item.attempt.kind} {item.provider}"
        )
        command = "tail -n 200 -F " + shlex.quote(str(item.log_path))

        try:
            herdr.pane_rename(new_pane_id, label)
            herdr.pane_run(new_pane_id, command)
            herdr.pane_report_agent(new_pane_id, item.provider)
        except HerdrError as exc:
            log_err(str(exc))
            had_herdr_error = True
            try:
                herdr.pane_close(new_pane_id)
            except HerdrError as close_exc:
                log_err(f"rollback close of {new_pane_id} failed: {close_exc}")
            continue

        live_panes[new_pane_id] = new_term_id
        fleet_pane_ids.append(new_pane_id)
        state["attempts"].setdefault(item.home_key, {})[item.attempt.attempt_id] = {
            "pane_id": new_pane_id,
            "terminal_id": new_term_id,
        }
        save_state(state_path, state)

    return not had_herdr_error


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Mirror active headless fleet workers into herdr panes."
    )
    parser.add_argument(
        "--home",
        action="append",
        default=None,
        metavar="DIR",
        help="Fleet home (FLEET_HOME) to watch; repeatable (default: ~/.fleet and ~/.fleet-phase3).",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL,
        metavar="SECONDS",
        help="Polling interval in seconds (default: 10).",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync pass and exit (exit 1 if any herdr call failed).",
    )
    parser.add_argument(
        "--herdr",
        default=DEFAULT_HERDR,
        metavar="PATH",
        help='Path to the herdr CLI executable (default: "herdr").',
    )
    parser.add_argument(
        "--state",
        default=DEFAULT_STATE,
        metavar="FILE",
        help="State file path (default: ~/.local/state/fleet-herdr-bridge/state.json).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval < 0:
        parser.error("--interval must be a non-negative finite number")

    raw_homes = args.home if args.home else list(DEFAULT_HOMES)
    homes: list[Path] = []
    seen_homes: set[Path] = set()
    for raw_home in raw_homes:
        resolved = Path(raw_home).expanduser().resolve()
        if resolved not in seen_homes:
            seen_homes.add(resolved)
            homes.append(resolved)

    state_path = Path(args.state).expanduser().resolve()
    herdr_bin = os.path.expanduser(args.herdr)

    try:
        state = load_state(state_path)
    except StateError as exc:
        log_err(str(exc))
        return 1

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    herdr = HerdrClient(herdr_bin)

    while not _stop_requested:
        ok = sync_once(homes, herdr, state_path, state)
        if args.once:
            return 0 if ok else 1
        if _stop_requested:
            break
        sleep_interruptible(args.interval)

    return 0


if __name__ == "__main__":
    sys.exit(main())

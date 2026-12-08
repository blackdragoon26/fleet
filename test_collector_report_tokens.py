"""Behavioral tests for collector Bearer header auth and per-host report tokens.
Run from the repo root: python3 -m unittest -v test_collector_report_tokens
"""
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.getcwd())
FLEET_TOKEN = "fleet-admin-9a3f"
REPORT_TOKEN_A = "rpt-vivobook-4c8e"
REPORT_HASH_A = hashlib.sha256(REPORT_TOKEN_A.encode("utf-8")).hexdigest()
REPORT_TOKEN_B = "rpt-alpha-7b2d"
REPORT_HASH_B = hashlib.sha256(REPORT_TOKEN_B.encode("utf-8")).hexdigest()


def snapshot(host="vivobook", n=1):
    return {
        "kind": "agent-fleets",
        "hostname": host,
        "generated_at": time.time(),
        "fleets": [
            {
                "name": "phase2",
                "available": True,
                "counts": {"ready": n},
                "total_tasks": n,
                "tasks": [],
                "live": [],
            }
        ],
    }


def node_report(host="phone"):
    return {
        "hostname": host,
        "cpu_total": 5.0,
        "mem_used": 1,
        "mem_total": 2,
        "disk_used": 1,
        "disk_total": 2,
    }


def _env_without(*keys):
    env = os.environ.copy()
    for k in keys:
        env.pop(k, None)
    return env


class _CollectorHarness(unittest.TestCase):
    def _start_collector(self, fleet_token=FLEET_TOKEN, tokens_file=None):
        self._saved_token = os.environ.get("FLEET_TOKEN")
        self._saved_file = os.environ.get("FLEET_REPORT_TOKENS_FILE")
        self._env_saved = True
        if fleet_token is None:
            os.environ.pop("FLEET_TOKEN", None)
        else:
            os.environ["FLEET_TOKEN"] = fleet_token
        if tokens_file is None:
            os.environ.pop("FLEET_REPORT_TOKENS_FILE", None)
        else:
            os.environ["FLEET_REPORT_TOKENS_FILE"] = tokens_file
        import collector
        self.c = importlib.reload(collector)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.c.H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def _stop_collector(self):
        if hasattr(self, "srv") and self.srv is not None:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None
        if getattr(self, "_env_saved", False):
            self._env_saved = False
            if self._saved_token is None:
                os.environ.pop("FLEET_TOKEN", None)
            else:
                os.environ["FLEET_TOKEN"] = self._saved_token
            if self._saved_file is None:
                os.environ.pop("FLEET_REPORT_TOKENS_FILE", None)
            else:
                os.environ["FLEET_REPORT_TOKENS_FILE"] = self._saved_file

    def call(self, path, body=None, bearer=None, headers=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        hdrs = dict(headers or {})
        if data is not None:
            hdrs.setdefault("Content-Type", "application/json")
        if bearer is not None:
            hdrs["Authorization"] = f"Bearer {bearer}"
        req = urllib.request.Request(self.base + path, data=data, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
                text = r.read().decode("utf-8")
                resp_headers = dict(r.headers.items())
        except urllib.error.HTTPError as e:
            with e:
                code = e.code
                text = e.read().decode("utf-8")
                resp_headers = dict(e.headers.items())
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return code, parsed, text, resp_headers

    def assertNoSecretLeak(self, text, resp_headers, secrets):
        header_blob = "\n".join(f"{k}: {v}" for k, v in resp_headers.items())
        for secret in secrets:
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, header_blob)


class CollectorReportTokensTest(_CollectorHarness):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.tokens_path = os.path.join(self.tmp.name, "report_tokens")
        with open(self.tokens_path, "w", encoding="utf-8") as f:
            f.write("# per-host report tokens\n\n")
            f.write(f"vivobook {REPORT_HASH_A}\n")
            f.write(f"alpha    {REPORT_HASH_B.upper()}\n")
        os.chmod(self.tokens_path, 0o600)
        self._start_collector(fleet_token=FLEET_TOKEN, tokens_file=self.tokens_path)
        self.secrets = (
            FLEET_TOKEN,
            REPORT_TOKEN_A,
            REPORT_HASH_A,
            REPORT_HASH_A.upper(),
            REPORT_TOKEN_B,
            REPORT_HASH_B,
            REPORT_HASH_B.upper(),
        )

    def tearDown(self):
        self._stop_collector()
        self.tmp.cleanup()

    def test_bearer_fleet_token_works_on_agents_and_other_routes(self):
        code, body, text, hdrs = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["snapshots"], [])
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/report-agents", snapshot("vivobook", 3), bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual(body, {"ok": True})
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual([s["hostname"] for s in body["snapshots"]], ["vivobook"])
        self.assertEqual(body["snapshots"][0]["fleets"][0]["counts"], {"ready": 3})
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/report", node_report("phone"), bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/api/nodes", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual([n["hostname"] for n in body["nodes"]], ["phone"])
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/api/history?host=phone", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual(len(body["samples"]), 1)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, _, text, hdrs = self.call("/", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

    def test_query_fleet_token_still_works(self):
        code, body, text, hdrs = self.call(f"/report-agents?token={FLEET_TOKEN}", snapshot("vivobook", 2))
        self.assertEqual(code, 200, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call(f"/api/agents?token={FLEET_TOKEN}")
        self.assertEqual(code, 200, body)
        self.assertEqual(len(body["snapshots"]), 1)
        self.assertEqual(body["snapshots"][0]["hostname"], "vivobook")
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call(f"/report?token={FLEET_TOKEN}", node_report("phone"))
        self.assertEqual(code, 200, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call(f"/api/nodes?token={FLEET_TOKEN}")
        self.assertEqual(code, 200, body)
        self.assertEqual(len(body["nodes"]), 1)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

    def test_wrong_bearer_returns_401(self):
        for path, body in (
            ("/api/agents", None),
            ("/api/nodes", None),
            ("/api/history?host=phone", None),
            ("/", None),
            ("/report", node_report("phone")),
            ("/report-agents", snapshot("vivobook")),
        ):
            for bad in ("wrong-token", "", f"{FLEET_TOKEN}x"):
                code, _, text, hdrs = self.call(path, body=body, bearer=bad)
                self.assertEqual(code, 401, (path, bad))
                self.assertNoSecretLeak(text, hdrs, self.secrets + ("wrong-token",))

        # Non-Bearer scheme and non-ASCII query token also return 401 (never 500)
        code, _, text, hdrs = self.call("/api/agents", headers={"Authorization": "Basic dXNlcjpwYXNz"})
        self.assertEqual(code, 401)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, _, text, hdrs = self.call("/api/agents?token=%C3%A9")
        self.assertEqual(code, 401)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

    def test_report_token_own_hostname_roundtrip(self):
        code, body, text, hdrs = self.call("/report-agents", snapshot("vivobook", 5), bearer=REPORT_TOKEN_A)
        self.assertEqual(code, 200, body)
        self.assertEqual(body, {"ok": True})
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/report-agents", snapshot("alpha", 9), bearer=REPORT_TOKEN_B)
        self.assertEqual(code, 200, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual([s["hostname"] for s in body["snapshots"]], ["alpha", "vivobook"])
        self.assertEqual(body["snapshots"][0]["fleets"][0]["counts"], {"ready": 9})
        self.assertEqual(body["snapshots"][1]["fleets"][0]["counts"], {"ready": 5})
        self.assertNoSecretLeak(text, hdrs, self.secrets)

    def test_report_token_wrong_hostname_returns_403_and_not_stored(self):
        code, body, text, hdrs = self.call("/report-agents", snapshot("other-host", 4), bearer=REPORT_TOKEN_A)
        self.assertEqual(code, 403, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/report-agents", snapshot("alpha", 4), bearer=REPORT_TOKEN_A)
        self.assertEqual(code, 403, body)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, text, hdrs = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200, body)
        self.assertEqual(body["snapshots"], [])
        self.assertNoSecretLeak(text, hdrs, self.secrets)

    def test_report_token_in_query_returns_401(self):
        code, _, text, hdrs = self.call(f"/report-agents?token={REPORT_TOKEN_A}", snapshot("vivobook", 1))
        self.assertEqual(code, 401)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        for path in (
            f"/api/agents?token={REPORT_TOKEN_A}",
            f"/api/nodes?token={REPORT_TOKEN_A}",
            f"/api/history?token={REPORT_TOKEN_A}&host=vivobook",
            f"/?token={REPORT_TOKEN_A}",
        ):
            code, _, text, hdrs = self.call(path)
            self.assertEqual(code, 401, path)
            self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, _, text, hdrs = self.call(f"/report?token={REPORT_TOKEN_A}", node_report("vivobook"))
        self.assertEqual(code, 401)
        self.assertNoSecretLeak(text, hdrs, self.secrets)

        code, body, _, _ = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual(body["snapshots"], [])

    def test_report_token_rejected_on_all_other_routes(self):
        for path, body in (
            ("/api/agents", None),
            ("/api/nodes", None),
            ("/api/history?host=vivobook", None),
            ("/", None),
            ("/report", node_report("vivobook")),
            ("/unknown", None),
            ("/unknown", {"x": 1}),
        ):
            code, _, text, hdrs = self.call(path, body=body, bearer=REPORT_TOKEN_A)
            self.assertEqual(code, 401, (path, body is not None))
            self.assertNoSecretLeak(text, hdrs, self.secrets)


class CollectorReportTokensStartupAndDefaultsTest(_CollectorHarness):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._stop_collector()
        self.tmp.cleanup()

    def _run_collector_expect_fail(self, path):
        env = _env_without("FLEET_REPORT_TOKENS_FILE", "FLEET_TOKEN", "FLEET_PORT")
        env["FLEET_TOKEN"] = FLEET_TOKEN
        env["FLEET_PORT"] = "0"
        env["FLEET_REPORT_TOKENS_FILE"] = path
        return subprocess.run(
            [sys.executable, os.path.join(os.getcwd(), "collector.py")],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_insecure_mode_0644_refuses_to_start(self):
        bad_path = os.path.join(self.tmp.name, "open_tokens")
        with open(bad_path, "w", encoding="utf-8") as f:
            f.write(f"vivobook {REPORT_HASH_A}\n")
        os.chmod(bad_path, 0o644)

        res = self._run_collector_expect_fail(bad_path)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(res.stdout, "")
        stderr_lines = res.stderr.splitlines()
        self.assertEqual(len(stderr_lines), 1, res.stderr)
        self.assertIn(bad_path, stderr_lines[0])
        self.assertNotIn(REPORT_HASH_A, res.stderr)
        self.assertNotIn(REPORT_TOKEN_A, res.stderr)
        self.assertNotIn("vivobook", res.stderr)

    def test_other_group_or_world_modes_and_missing_file_refuse_to_start(self):
        for mode in (0o640, 0o604, 0o660):
            p = os.path.join(self.tmp.name, f"tok_{mode:04o}")
            with open(p, "w", encoding="utf-8") as f:
                f.write(f"vivobook {REPORT_HASH_A}\n")
            os.chmod(p, mode)
            res = self._run_collector_expect_fail(p)
            self.assertNotEqual(res.returncode, 0, oct(mode))
            self.assertEqual(len(res.stderr.splitlines()), 1, res.stderr)
            self.assertIn(p, res.stderr)
            self.assertNotIn(REPORT_HASH_A, res.stderr)

        missing = os.path.join(self.tmp.name, "does_not_exist")
        res = self._run_collector_expect_fail(missing)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(len(res.stderr.splitlines()), 1, res.stderr)
        self.assertIn(missing, res.stderr)

        bad_fmt = os.path.join(self.tmp.name, "bad_format")
        with open(bad_fmt, "w", encoding="utf-8") as f:
            f.write(f"vivobook {REPORT_TOKEN_A}\n")
        os.chmod(bad_fmt, 0o600)
        res = self._run_collector_expect_fail(bad_fmt)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(len(res.stderr.splitlines()), 1, res.stderr)
        self.assertIn(bad_fmt, res.stderr)
        self.assertNotIn(REPORT_TOKEN_A, res.stderr)

    def test_report_tokens_file_unset_preserves_behaviour(self):
        self._start_collector(fleet_token=FLEET_TOKEN, tokens_file=None)
        self.assertEqual(self.call("/api/agents")[0], 401)
        self.assertEqual(self.call("/api/agents", bearer=REPORT_TOKEN_A)[0], 401)
        self.assertEqual(self.call("/report-agents", snapshot("vivobook"), bearer=REPORT_TOKEN_A)[0], 401)
        self.assertEqual(self.call(f"/report-agents?token={FLEET_TOKEN}", snapshot("vivobook", 1))[0], 200)
        self.assertEqual(self.call("/report-agents", snapshot("alpha", 2), bearer=FLEET_TOKEN)[0], 200)
        code, body, _, _ = self.call("/api/agents", bearer=FLEET_TOKEN)
        self.assertEqual(code, 200)
        self.assertEqual([s["hostname"] for s in body["snapshots"]], ["alpha", "vivobook"])
        self.assertEqual(self.call("/")[0], 200)

    def test_auth_off_unchanged_when_fleet_token_empty(self):
        self._start_collector(fleet_token="", tokens_file=None)
        self.assertEqual(self.call("/api/agents")[0], 200)
        self.assertEqual(self.call("/report-agents", snapshot("vivobook", 1))[0], 200)
        self.assertEqual(self.call("/report", node_report("phone"))[0], 200)
        self.assertEqual(self.call("/api/nodes")[0], 200)
        self.assertEqual(self.call("/")[0], 200)


if __name__ == "__main__":
    unittest.main()

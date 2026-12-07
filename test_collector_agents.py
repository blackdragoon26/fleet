"""Behavioral acceptance test for the collector's agent-fleet endpoints.
Run from the repo root: python3 -m unittest -v test_collector_agents
"""
import importlib
import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.getcwd())
TOKEN = "tok-test-7d1e"


def snapshot(host="vivobook", n=1):
    return {"kind": "agent-fleets", "hostname": host, "generated_at": time.time(),
            "fleets": [{"name": "phase2", "available": True, "counts": {"ready": n}, "total_tasks": n,
                        "tasks": [], "live": []}]}


class CollectorAgentsTest(unittest.TestCase):
    def setUp(self):
        self.saved = os.environ.get("FLEET_TOKEN")
        os.environ["FLEET_TOKEN"] = TOKEN
        import collector
        self.c = importlib.reload(collector)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.c.H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        if self.saved is None:
            os.environ.pop("FLEET_TOKEN", None)
        else:
            os.environ["FLEET_TOKEN"] = self.saved

    def call(self, path, body=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"} if data is not None else {})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            code, text = e.code, e.read().decode()
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = None
        return code, parsed, text

    def agents(self):
        code, body, _ = self.call(f"/api/agents?token={TOKEN}")
        self.assertEqual(code, 200, body)
        return body

    def test_read_requires_token(self):
        for path in ("/api/agents", "/api/agents?token=wrong", "/api/agents?token=", f"/api/agents?token={TOKEN}x"):
            code, _, text = self.call(path)
            self.assertEqual(code, 401, path)
            self.assertNotIn(TOKEN, text)
        body = self.agents()
        self.assertEqual(body["snapshots"], [])
        self.assertIsInstance(body["now"], float)

    def test_report_requires_token(self):
        for path in ("/report-agents", "/report-agents?token=wrong"):
            code, _, _ = self.call(path, snapshot())
            self.assertEqual(code, 401, path)
        self.assertEqual(self.agents()["snapshots"], [])

    def test_roundtrip_latest_per_host(self):
        code, _, _ = self.call(f"/report-agents?token={TOKEN}", snapshot("vivobook", 1))
        self.assertEqual(code, 200)
        first = self.agents()["snapshots"]
        self.assertEqual(len(first), 1)
        s = first[0]
        self.assertEqual(s["kind"], "agent-fleets")
        self.assertEqual(s["hostname"], "vivobook")
        self.assertEqual(s["fleets"][0]["counts"], {"ready": 1})
        self.assertIsInstance(s["received"], float)
        self.assertLess(abs(time.time() - s["received"]), 30)
        self.assertIs(s["stale"], False)
        self.call(f"/report-agents?token={TOKEN}", snapshot("vivobook", 7))
        self.call(f"/report-agents?token={TOKEN}", snapshot("alpha", 2))
        snaps = self.agents()["snapshots"]
        self.assertEqual([x["hostname"] for x in snaps], ["alpha", "vivobook"])
        self.assertEqual(snaps[1]["fleets"][0]["counts"], {"ready": 7})

    def test_stale_flag(self):
        self.c.AGENTS_STALE_AFTER = 0.05
        self.call(f"/report-agents?token={TOKEN}", snapshot())
        time.sleep(0.2)
        self.assertIs(self.agents()["snapshots"][0]["stale"], True)

    def test_validation(self):
        bad = [b"{not json", b"[]", json.dumps({**snapshot(), "kind": "other"}).encode(),
               json.dumps({**snapshot(), "fleets": "x"}).encode(), json.dumps({**snapshot(), "hostname": ""}).encode(),
               json.dumps({k: v for k, v in snapshot().items() if k != "hostname"}).encode()]
        for raw in bad:
            code, _, _ = self.call(f"/report-agents?token={TOKEN}", raw=raw)
            self.assertEqual(code, 400, raw[:60])
        big = json.dumps({**snapshot(), "pad": "x" * (2 * 1024 * 1024)}).encode()
        code, _, _ = self.call(f"/report-agents?token={TOKEN}", raw=big)
        self.assertEqual(code, 413)
        self.assertEqual(self.agents()["snapshots"], [])

    def test_existing_endpoints_unchanged(self):
        node = {"hostname": "phone", "cpu_total": 5.0, "mem_used": 1, "mem_total": 2, "disk_used": 1, "disk_total": 2}
        self.assertEqual(self.call("/report", node)[0], 401)
        self.assertEqual(self.call(f"/report?token={TOKEN}", node)[0], 200)
        self.call(f"/report-agents?token={TOKEN}", snapshot("vivobook"))
        self.assertEqual(self.call("/api/nodes")[0], 401)
        self.assertEqual(self.call("/api/history?host=phone")[0], 401)
        code, body, _ = self.call(f"/api/nodes?token={TOKEN}")
        self.assertEqual(code, 200)
        self.assertEqual([n["hostname"] for n in body["nodes"]], ["phone"])
        code, body, _ = self.call(f"/api/history?token={TOKEN}&host=phone")
        self.assertEqual(code, 200)
        self.assertEqual(len(body["samples"]), 1)
        code, _, text = self.call("/")
        self.assertEqual(code, 200)


if __name__ == "__main__":
    unittest.main()

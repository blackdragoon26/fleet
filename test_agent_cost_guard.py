import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import agent


class TestAgentCostGuard(unittest.TestCase):
    def test_detect_primary_iface_picks_default_route_and_skips_overlays(self):
        route_table = (
            "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\n"
            "wg0\t00000000\t01002C0A\t0003\t0\t0\t50\t00000000\n"
            "tailscale0\t00000000\t00000000\t0001\t0\t0\t60\t00000000\n"
            "ens3\t00000000\t0100000A\t0003\t0\t0\t100\t00000000\n"
            "docker0\t000011AC\t00000000\t0001\t0\t0\t0\t0000FFFF\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            route_path = Path(tmp) / "route"
            route_path.write_text(route_table, encoding="ascii")
            self.assertEqual(agent.detect_primary_iface(route_path=str(route_path)), "ens3")

    def test_monthly_tracker_accumulates_survives_reboot_and_rolls_month(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 2026-12-09 10:00:00 UTC
            t0 = 1796810400.0
            s1 = agent.update_monthly_usage(
                state_dir=tmp, now=t0, tx_bytes=1_000_000, iface="ens3"
            )
            self.assertEqual(s1["month"], "2026-12")
            self.assertAlmostEqual(s1["uptime_hours_month"], 0.0, places=4)
            self.assertEqual(s1["egress_bytes_month"], 0)
            self.assertEqual(s1["egress_iface"], "ens3")

            # +1 hour, +500 MB TX
            s2 = agent.update_monthly_usage(
                state_dir=tmp, now=t0 + 3600.0, tx_bytes=501_000_000, iface="ens3"
            )
            self.assertAlmostEqual(s2["uptime_hours_month"], 1.0, places=4)
            self.assertEqual(s2["egress_bytes_month"], 500_000_000)

            # Simulated reboot: kernel tx_bytes drops below last_tx (200 MB since boot)
            s3 = agent.update_monthly_usage(
                state_dir=tmp, now=t0 + 7200.0, tx_bytes=200_000_000, iface="ens3"
            )
            self.assertAlmostEqual(s3["uptime_hours_month"], 2.0, places=4)
            self.assertEqual(s3["egress_bytes_month"], 700_000_000)

            # Persisted on disk as usage-2026-12.json
            saved = json.loads((Path(tmp) / "usage-2026-12.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["egress_bytes_month"], 700_000_000)

            # Month rollover to 2027-01-01 00:05:00 UTC resets counters
            t_jan = 1798761900.0
            s4 = agent.update_monthly_usage(
                state_dir=tmp, now=t_jan, tx_bytes=999_000_000, iface="ens3"
            )
            self.assertEqual(s4["month"], "2027-01")
            self.assertAlmostEqual(s4["uptime_hours_month"], 0.0, places=4)
            self.assertEqual(s4["egress_bytes_month"], 0)

    def test_downtime_capped_by_host_uptime_and_iface_switch_resets_baseline(self):
        with tempfile.TemporaryDirectory() as tmp:
            t0 = 1796810400.0
            agent.update_monthly_usage(state_dir=tmp, now=t0, tx_bytes=500_000, iface="ens3", host_uptime=3600)
            # Host was powered off for 24h and booted 600s ago -> only 600s (1/6 h) counted!
            # Also switched interface from ens3 to eth0 -> delta=0 (re-baselined, no corruption!)
            s = agent.update_monthly_usage(
                state_dir=tmp, now=t0 + 86400.0, tx_bytes=9_999_999, iface="eth0", host_uptime=600.0
            )
            self.assertAlmostEqual(s["uptime_hours_month"], 600.0 / 3600.0, places=4)
            self.assertEqual(s["egress_bytes_month"], 0)
            self.assertEqual(s["egress_iface"], "eth0")

    def test_collect_includes_arch_cpu_count_and_cost_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"FLEET_STATE_DIR": tmp}), \
                 mock.patch.object(agent, "cpu_linux", return_value=(12.5, [10.0, 15.0, 12.0, 13.0])), \
                 mock.patch.object(agent, "mem_linux", return_value=(2 * 1024**3, 24 * 1024**3)), \
                 mock.patch.object(agent, "gpu_util", return_value=None), \
                 mock.patch.object(agent, "top_procs", return_value=[]), \
                 mock.patch.object(agent, "detect_primary_iface", return_value="ens3"), \
                 mock.patch.object(agent, "read_iface_tx_bytes", return_value=123456), \
                 mock.patch.object(agent, "IS_MAC", False):
                doc = agent.collect()
            self.assertIn("arch", doc)
            self.assertIsInstance(doc["cpu_count"], int)
            self.assertGreater(doc["cpu_count"], 0)
            cg = doc["cost_guard"]
            self.assertIsInstance(cg, dict)
            for key in (
                "month", "tracked_since", "ocpu_count", "ram_gb",
                "disk_gb", "uptime_hours_month", "egress_bytes_month", "egress_iface",
            ):
                self.assertIn(key, cg)
            self.assertEqual(cg["egress_iface"], "ens3")
            self.assertGreater(cg["ram_gb"], 20)


if __name__ == "__main__":
    unittest.main()

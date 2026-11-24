"""多跳影响分析回归：传播路径、在途口径、枢纽屏蔽、权限与 API 契约。全离线。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"
os.environ["FINANCE_LLM_API_KEY"] = ""
os.environ.pop("FINANCE_AGENT_ENABLED", None)

from fastapi.testclient import TestClient

from api import app
from finance_platform.database import build_database
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.impact import ImpactAnalyzer
from finance_platform.ingestion import ROOT


class ImpactAnalyzerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "impact.db"
        build_database(ROOT, cls.db, rebuild=True)
        cls.repo = EnterpriseRepository(cls.db)
        cls.analyzer = ImpactAnalyzer(ROOT, cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def sid(self, user):
        return self.repo.create_session(user)["session_id"]

    def test_contract_impact_has_paths_and_inflight(self):
        r = self.analyzer.analyze(self.sid("U-FIN-HEAD"), "HT-2026-001", depth=4)
        s = r["summary"]
        self.assertGreater(s["affected_total"], 0)
        self.assertGreaterEqual(s["in_flight_items"] + s["pending_requests"], 1)
        self.assertGreater(float(s["at_risk_amount"]), 0)
        for x in r["affected"]:
            self.assertEqual(x["hops"], len(x["path"]))
            if x["path"]:
                self.assertEqual(x["path"][0]["from"], r["center"]["id"])
                self.assertEqual(x["path"][-1]["to"], x["id"])

    def test_hub_nodes_not_traversed(self):
        # 用户/预算枢纽不穿透：PR-001 的影响面不得包含申请人提交的无关报销单
        r = self.analyzer.analyze(self.sid("U-FIN-HEAD"), "PR-001", depth=4)
        ids = {x["id"] for x in r["affected"]}
        self.assertNotIn("WI-BX-2026-009", ids)
        self.assertIn("WI-PR-001", ids)
        # 枢纽本身可出现，但不得有经过枢纽继续扩展的更长路径
        for x in r["affected"]:
            mids = [p["to"] for p in x["path"][:-1]]
            self.assertFalse(any(nodes_type in {"user", "budget"} for nodes_type in
                                 [self._type_of(mid) for mid in mids]))

    def _type_of(self, node_id):
        graph = self.analyzer.graph.build()
        return next((n["type"] for n in graph["nodes"] if n["id"] == node_id), "")

    def test_permission_employee_denied_for_others(self):
        with self.assertRaises(PermissionError):
            self.analyzer.analyze(self.sid("U-EMP-001"), "PR-001")

    def test_unknown_record_raises(self):
        with self.assertRaises(KeyError):
            self.analyzer.analyze(self.sid("U-FIN-HEAD"), "NO-SUCH-999")

    def test_depth_clamped(self):
        r = self.analyzer.analyze(self.sid("U-FIN-HEAD"), "PR-001", depth=99)
        self.assertLessEqual(r["depth"], 6)
        r1 = self.analyzer.analyze(self.sid("U-FIN-HEAD"), "PR-001", depth=1)
        self.assertTrue(all(x["hops"] <= 1 for x in r1["affected"]))


class ImpactApiTest(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def session(self, user):
        r = self.client.post("/enterprise/session", json={"user_id": user})
        self.assertEqual(r.status_code, 200)
        return r.json()["session_id"]

    def test_impact_api_contract_and_permission(self):
        sid = self.session("U-FIN-HEAD")
        r = self.client.get("/enterprise/impact", params={"session_id": sid, "record_id": "HT-2026-001"})
        self.assertEqual(r.status_code, 200)
        body = r.json()
        for key in ("center", "summary", "affected", "narrative"):
            self.assertIn(key, body)
        denied = self.client.get("/enterprise/impact",
                                 params={"session_id": self.session("U-EMP-001"), "record_id": "PR-001"})
        self.assertEqual(denied.status_code, 403)


if __name__ == "__main__":
    unittest.main()

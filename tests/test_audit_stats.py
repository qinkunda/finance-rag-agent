"""P4 审计数据消费回归：只读聚合统计的口径、时间窗口与接口权限。"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"
os.environ["FINANCE_LLM_API_KEY"] = ""  # 测试隔离：强制走离线规则引擎，不触发真实 LLM 网关

from fastapi.testclient import TestClient

from api import app
from finance_platform.audit_trail import AgentAuditTrail
from finance_platform.database import build_database, connect
from finance_platform.ingestion import ROOT


class AuditStatsTest(unittest.TestCase):
    """聚合口径必须在临时库上用已知输入验证，不依赖演示库的历史数据。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "audit-stats.db"
        build_database(ROOT, cls.db, rebuild=True)
        cls.audit = AgentAuditTrail(cls.db)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def record(self, *, tool_name, status, execution_mode="offline_rules",
               model_name="", latency_ms=0, user_id="U-EMP-001", session_id="S-1",
               created_at=None):
        """写入一条审计事件；created_at 为空时用 record() 的当前时间。"""
        audit_id = self.audit.record(
            request_id=f"REQ-{tool_name}-{status}", session_id=session_id,
            identity={"user_id": user_id, "display_name": user_id}, question=f"{tool_name} 测试问题",
            tool_name=tool_name, arguments={"k": "v"}, result="结果摘要", status=status,
            model_name=model_name, execution_mode=execution_mode,
        )
        if created_at:
            with connect(self.db) as conn:
                conn.execute("UPDATE agent_audit_events SET created_at=?,latency_ms=? WHERE audit_id=?",
                             (created_at, latency_ms, audit_id))
        elif latency_ms:
            with connect(self.db) as conn:
                conn.execute("UPDATE agent_audit_events SET latency_ms=? WHERE audit_id=?", (latency_ms, audit_id))
        return audit_id

    def test_01_empty_table_returns_zeroed_contract(self):
        empty_db = Path(self.tmp.name) / "empty.db"
        build_database(ROOT, empty_db, rebuild=True)
        stats = AgentAuditTrail(empty_db).stats()
        self.assertEqual(stats["total"], 0)
        self.assertEqual(stats["failure_rate"], 0.0)
        self.assertEqual(stats["guard_blocked_rate"], 0.0)
        self.assertEqual(stats["model_fallbacks"], 0)
        self.assertEqual(stats["by_status"], [])
        self.assertEqual(stats["by_tool"], [])
        self.assertEqual(stats["status_counts"], {"error": 0, "guard_blocked": 0, "permission_denied": 0})

    def test_02_rates_and_counts_match_known_input(self):
        db = Path(self.tmp.name) / "rates.db"
        build_database(ROOT, db, rebuild=True)
        audit = AgentAuditTrail(db)
        payloads = [
            ("policy", "completed", "offline_rules", "", 10),
            ("policy", "completed", "offline_rules", "", 20),
            ("payment", "error", "offline_rules", "", 30),
            ("prepare_action", "guard_blocked", "LLM 工具调用（qwen-plus）", "qwen-plus", 40),
            ("payment", "permission_denied", "offline_rules", "", 50),
        ]
        for tool_name, status, mode, model, latency in payloads:
            audit.record(request_id=f"REQ-{tool_name}-{status}", session_id="S-1",
                         identity={"user_id": "U-EMP-001", "display_name": "张三"}, question="测试",
                         tool_name=tool_name, arguments={}, result="摘要", status=status,
                         model_name=model, execution_mode=mode, started_at=None)
        with connect(db) as conn:
            for index, (_, _, _, _, latency) in enumerate(payloads):
                conn.execute("UPDATE agent_audit_events SET latency_ms=? WHERE rowid=?",
                             (latency, index + 1))

        stats = audit.stats()
        self.assertEqual(stats["total"], 5)
        self.assertEqual(stats["status_counts"], {"error": 1, "guard_blocked": 1, "permission_denied": 1})
        self.assertEqual(stats["failure_rate"], round(1 / 5, 4))
        self.assertEqual(stats["guard_blocked_rate"], round(1 / 5, 4))
        self.assertEqual(stats["permission_denied_rate"], round(1 / 5, 4))
        self.assertEqual(stats["avg_latency_ms"], 30)
        self.assertEqual(stats["max_latency_ms"], 50)
        self.assertEqual(stats["distinct_sessions"], 1)
        self.assertEqual(stats["distinct_users"], 1)

        by_tool = {row["tool_name"]: row for row in stats["by_tool"]}
        self.assertEqual(by_tool["policy"]["count"], 2)
        self.assertEqual(by_tool["policy"]["errors"], 0)
        self.assertEqual(by_tool["policy"]["failure_rate"], 0.0)
        self.assertEqual(by_tool["payment"]["count"], 2)
        self.assertEqual(by_tool["payment"]["errors"], 1)
        self.assertEqual(by_tool["payment"]["failure_rate"], 0.5)
        self.assertEqual(by_tool["prepare_action"]["guard_blocked"], 1)
        self.assertEqual({row["status"] for row in stats["by_status"]},
                         {"completed", "error", "guard_blocked", "permission_denied"})

    def test_03_model_fallback_counted_from_both_markers(self):
        db = Path(self.tmp.name) / "fallback.db"
        build_database(ROOT, db, rebuild=True)
        audit = AgentAuditTrail(db)
        audit.record(request_id="REQ-A", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="网关不可用", tool_name="llm_gateway", arguments={}, result="超时",
                     status="error", execution_mode="fallback")
        audit.record(request_id="REQ-B", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="主模型降级", tool_name="assistant_final", arguments={}, result="回答",
                     status="completed", model_name="qwen-flash",
                     execution_mode="LLM 工具调用（qwen-flash，由 qwen-plus 回退）")
        audit.record(request_id="REQ-C", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="正常", tool_name="policy", arguments={}, result="回答",
                     status="completed", execution_mode="离线规则解析／模板摘要")

        stats = audit.stats()
        self.assertEqual(stats["total"], 3)
        self.assertEqual(stats["model_fallbacks"], 2)
        modes = {row["execution_mode"]: row["count"] for row in stats["by_execution_mode"]}
        self.assertEqual(modes["离线规则解析／模板摘要"], 1)
        self.assertEqual(modes["fallback"], 1)

    def test_04_time_window_excludes_older_records(self):
        db = Path(self.tmp.name) / "window.db"
        build_database(ROOT, db, rebuild=True)
        audit = AgentAuditTrail(db)
        now = datetime.now(timezone.utc)
        audit.record(request_id="REQ-NEW", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="新记录", tool_name="policy", arguments={}, result="回答", status="completed")
        with connect(db) as conn:
            conn.execute("UPDATE agent_audit_events SET created_at=? WHERE request_id='REQ-NEW'",
                         (now.isoformat(),))
            conn.execute(
                "INSERT INTO agent_audit_events VALUES ('AUD-OLD','REQ-OLD','S-1','U-EMP-001','张三','旧记录',"
                "'policy','{}','回答','error','','offline_rules',5,?)",
                ((now - timedelta(days=40)).isoformat(),),
            )

        self.assertEqual(audit.stats()["total"], 2)
        recent = audit.stats(days=7)
        self.assertEqual(recent["window_days"], 7)
        self.assertEqual(recent["total"], 1)
        self.assertEqual(recent["status_counts"]["error"], 0)
        self.assertEqual(recent["failure_rate"], 0.0)
        self.assertEqual(audit.stats(days=90)["total"], 2)
        self.assertEqual([row["count"] for row in audit.stats(days=7)["by_day"]], [1])

    def test_05_window_days_is_clamped(self):
        db = Path(self.tmp.name) / "clamp.db"
        build_database(ROOT, db, rebuild=True)
        audit = AgentAuditTrail(db)
        audit.record(request_id="REQ-1", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="问题", tool_name="policy", arguments={}, result="回答", status="completed")
        self.assertEqual(audit.stats(days=0)["window_days"], 1)
        self.assertEqual(audit.stats(days=-5)["window_days"], 1)
        self.assertEqual(audit.stats(days=99999)["window_days"], 365)
        self.assertEqual(audit.stats(days=30)["total"], 1)

    def test_06_stats_is_read_only(self):
        db = Path(self.tmp.name) / "readonly.db"
        build_database(ROOT, db, rebuild=True)
        audit = AgentAuditTrail(db)
        audit.record(request_id="REQ-1", session_id="S-1", identity={"user_id": "U-EMP-001"},
                     question="问题", tool_name="policy", arguments={}, result="回答", status="completed")
        before = audit.count()
        audit.stats()
        audit.stats(days=7)
        self.assertEqual(audit.count(), before)


class AuditStatsApiTest(unittest.TestCase):
    """接口层：权限与既有审计日志接口一致，响应字段可直接被前端消费。"""

    def setUp(self):
        self.client = TestClient(app)

    def session(self, user_id):
        response = self.client.post("/enterprise/session", json={"user_id": user_id})
        self.assertEqual(response.status_code, 200)
        return response.json()["session_id"]

    def test_07_stats_requires_audit_role(self):
        employee = self.session("U-EMP-001")
        denied = self.client.get("/enterprise/audit-stats", params={"session_id": employee})
        self.assertEqual(denied.status_code, 403)
        self.assertIn("审计", denied.json()["detail"])

    def test_08_auditor_and_finance_manager_can_read_stats(self):
        for user_id in ("U-AUDITOR", "U-FIN-HEAD"):
            with self.subTest(user_id=user_id):
                sid = self.session(user_id)
                response = self.client.get("/enterprise/audit-stats", params={"session_id": sid})
                self.assertEqual(response.status_code, 200)
                stats = response.json()
                for key in ("total", "failure_rate", "guard_blocked_rate", "model_fallbacks",
                            "avg_latency_ms", "by_tool", "by_status", "by_day", "by_execution_mode",
                            "status_counts"):
                    self.assertIn(key, stats)
                self.assertIsInstance(stats["total"], int)
                self.assertGreaterEqual(stats["total"], 0)
                self.assertTrue(0.0 <= stats["failure_rate"] <= 1.0)
                self.assertTrue(0.0 <= stats["guard_blocked_rate"] <= 1.0)

    def test_09_stats_reflect_real_tool_calls(self):
        employee = self.session("U-EMP-001")
        auditor = self.session("U-AUDITOR")
        before = self.client.get("/enterprise/audit-stats", params={"session_id": auditor}).json()["total"]
        asked = self.client.post("/enterprise/assistant", json={
            "session_id": employee, "question": "帮我报销深圳出差2天，住宿450元"})
        self.assertEqual(asked.status_code, 200)
        after = self.client.get("/enterprise/audit-stats", params={"session_id": auditor}).json()
        self.assertGreater(after["total"], before)
        self.assertTrue(any(row["tool_name"] == "prepare_action" for row in after["by_tool"]))
        self.assertEqual(sum(row["count"] for row in after["by_status"]), after["total"])

    def test_10_days_window_parameter_accepted(self):
        auditor = self.session("U-AUDITOR")
        full = self.client.get("/enterprise/audit-stats", params={"session_id": auditor}).json()
        week = self.client.get("/enterprise/audit-stats",
                               params={"session_id": auditor, "days": 7}).json()
        self.assertIsNone(full["window_days"])
        self.assertEqual(week["window_days"], 7)
        self.assertLessEqual(week["total"], full["total"])

    def test_11_unknown_session_rejected(self):
        response = self.client.get("/enterprise/audit-stats", params={"session_id": "sess-not-exist"})
        self.assertIn(response.status_code, (403, 404))


if __name__ == "__main__":
    unittest.main()

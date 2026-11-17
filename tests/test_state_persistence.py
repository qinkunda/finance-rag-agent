"""P2 状态落库回归：确认门与智能体会话记忆改为 SQLite 存储后，跨实例/跨进程可共享。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"

from finance_platform.agent.agent import FinanceAgent
from finance_platform.database import build_database
from finance_platform.ingestion import ROOT
from finance_platform.orchestrator import UnifiedFinancePlatform


class StatePersistenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = Path(cls.tmp.name) / "state.db"
        build_database(ROOT, cls.db, rebuild=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _platform(self) -> UnifiedFinancePlatform:
        return UnifiedFinancePlatform(ROOT, self.db)

    def test_01_confirm_gate_shared_across_instances(self):
        a = self._platform()
        b = self._platform()
        response = a.handle("提交报销：去上海出差3天，酒店每晚450元", "employee", session_id="s-cross")
        self.assertTrue(response["human_confirmation_required"])
        created = b.handle("确认", "employee", session_id="s-cross")
        self.assertEqual(created["status"], "created")
        again = b.handle("确认", "employee", session_id="s-cross")
        self.assertEqual(again["status"], "no_pending_action")

    def test_02_confirm_role_mismatch_keeps_pending(self):
        a = self._platform()
        b = self._platform()
        a.handle("提交报销：去北京出差2天，酒店每晚300元", "employee", session_id="s-role")
        with self.assertRaises(PermissionError):
            b.handle("确认", "manager", session_id="s-role")
        created = b.handle("确认", "employee", session_id="s-role")
        self.assertEqual(created["status"], "created")

    def test_03_cancel_across_instances(self):
        a = self._platform()
        b = self._platform()
        a.handle("提交报销：去成都出差1天，酒店每晚200元", "employee", session_id="s-cancel")
        cancelled = b.handle("取消", "employee", session_id="s-cancel")
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(a.handle("确认", "employee", session_id="s-cancel")["status"], "no_pending_action")

    def test_04_agent_history_persisted_and_pruned(self):
        agent = FinanceAgent(ROOT, self.db, llm=None)
        other = FinanceAgent(ROOT, self.db, llm=None)
        agent._append_history("s-hist", [{"role": "user", "content": f"问题{i}"} for i in range(12)])
        loaded = other._load_history("s-hist")
        self.assertEqual(len(loaded), 8)
        self.assertEqual(loaded[0]["content"], "问题4")
        self.assertEqual(loaded[-1]["content"], "问题11")
        self.assertEqual(other._load_history("s-other"), [])


if __name__ == "__main__":
    unittest.main()

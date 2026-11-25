"""LangGraph 状态机回归：节点/条件边拓扑、SQLite 检查点落库、行为契约不变。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"

from finance_platform.agent import FinanceAgent
from finance_platform.agent.graph_flow import build_agent_graph
from finance_platform.database import build_database, connect
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.ingestion import ROOT
from test_agent import MockLLM, final, tool_call


class StateGraphTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "sg.db"
        build_database(ROOT, self.db, rebuild=True)
        self.repo = EnterpriseRepository(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_graph_topology_nodes_and_conditional_edges(self):
        agent = FinanceAgent(ROOT, self.db, llm=MockLLM([]))
        graph = build_agent_graph(agent)
        g = graph.get_graph()
        names = set(g.nodes)
        for node in ("prepare", "model_call", "tool_execute", "route_gate",
                     "guard", "reflection", "finalize"):
            self.assertIn(node, names)
        edges = {(e.source, e.target) for e in g.edges}
        self.assertIn(("prepare", "model_call"), edges)
        self.assertIn(("model_call", "tool_execute"), edges)   # 条件边
        self.assertIn(("model_call", "route_gate"), edges)     # 条件边
        self.assertIn(("tool_execute", "model_call"), edges)   # 循环回边
        self.assertIn(("guard", "reflection"), edges)          # 条件边
        self.assertIn(("reflection", "guard"), edges)
        self.assertIn(("route_gate", "guard"), edges)

    def test_checkpoint_persisted_to_sqlite(self):
        sid = self.repo.create_session("U-EMP-001")["session_id"]
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("已生成草稿，请核对确认。"),
        ])
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["status"], "completed")
        conn = sqlite3.connect(str(self.db))
        try:
            n = conn.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0]
        finally:
            conn.close()
        self.assertGreater(n, 0, "每个超级步应落检查点，支持断点恢复")

    def test_reflection_and_guard_contract_unchanged(self):
        sid = self.repo.create_session("U-EMP-001")["session_id"]
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("合计 1000 元。"),
            final("已生成草稿，请核对确认。"),
        ])
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["data"]["reflections"], 1)
        self.assertIn("reflection", [s["step"] for s in result["trace"]])
        self.assertIn("numeric_guard", [s["step"] for s in result["trace"]])


if __name__ == "__main__":
    unittest.main()

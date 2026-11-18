from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"

from finance_platform.agent import FinanceAgent
from finance_platform.audit_trail import AgentAuditTrail
from finance_platform.database import build_database, connect
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.ingestion import ROOT
from finance_platform.number_guard import validate_answer_numbers
from finance_platform.orchestrator import UnifiedFinancePlatform
from finance_platform.policy_search import PolicySearch
from test_agent import MockLLM, final, tool_call


class GuardAuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "guard-audit.db"
        build_database(ROOT, self.db, rebuild=True)
        self.repo = EnterpriseRepository(self.db)
        self.sessions = {}

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, user_id):
        if user_id not in self.sessions:
            self.sessions[user_id] = self.repo.create_session(user_id)["session_id"]
        return self.sessions[user_id]

    def test_numeric_guard_formats_chinese_numbers_and_rejects_unknown(self):
        evidence = ["住宿限额 500.00 元，预付款比例为百分之三十。"]
        self.assertTrue(validate_answer_numbers("[1] 住宿限额 500 元，预付款上限为百分之三十。", evidence).valid)
        validation = validate_answer_numbers("合计 999.00 元", evidence)
        self.assertFalse(validation.valid)
        self.assertEqual(validation.missing, ("999",))

    def test_agent_blocks_unverified_number_and_persists_tool_audit(self):
        # Reflection 闭环：首次终稿含未核验数字 → 回喂修正一次仍不合规 → 守卫拦截
        llm = MockLLM([
            tool_call("analyze_budget", {"metric": "execution"}),
            final("共有 999 个预算项目。"),
            final("修正后仍有 999 个预算项目。"),
        ])
        sid = self.session("U-ACCOUNTANT")
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("分析预算项目", sid)
        self.assertEqual(result["status"], "guard_blocked")
        self.assertIn("999", result["data"]["numeric_guard"]["missing"])
        self.assertEqual(result["data"]["reflections"], 1)
        self.assertIn("reflection", [step["step"] for step in result["trace"]])
        events = AgentAuditTrail(self.db).list_events()
        self.assertEqual({event["tool_name"] for event in events}, {"analyze_budget", "assistant_final"})
        self.assertTrue(all(event["question"] == "分析预算项目" for event in events))
        self.assertTrue(all(event["user_id"] == "U-ACCOUNTANT" for event in events))
        final_event = next(e for e in events if e["tool_name"] == "assistant_final")
        self.assertGreater(final_event["latency_ms"], 0, "终稿审计须记录端到端耗时")

    def test_prepare_expense_is_read_only_and_returns_structured_draft(self):
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("已生成深圳 2 天报销草稿，合计 910 元，请核对后确认。"),
        ])
        sid = self.session("U-EMP-001")
        with connect(self.db) as conn:
            before = conn.execute("SELECT COUNT(*) FROM expense_reports").fetchone()[0]
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["pending_action"]["type"], "expense_draft")
        self.assertEqual(result["pending_action"]["payload"]["city"], "深圳")
        self.assertTrue(result["human_confirmation_required"])
        with connect(self.db) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM expense_reports").fetchone()[0], before)
        self.assertIn("prepare_expense", {event["tool_name"] for event in AgentAuditTrail(self.db).list_events()})
        fallback_llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("合计 1000 元。"),
            final("修正后合计仍为 1000 元。"),
        ])
        guarded = FinanceAgent(ROOT, self.db, llm=fallback_llm).try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(guarded["status"], "guard_blocked")
        self.assertIn("910.00", guarded["answer"])
        self.assertNotIn("1000", guarded["answer"])

    def test_policy_guard_falls_back_to_real_clause_and_audits_rejected_answer(self):
        llm = MockLLM([
            tool_call("search_policy", {"query": "没有验收单可以付款吗"}),
            final("根据第 4.2 条，没有验收单也可以直接付款。"),
            final("修正：依据第 4.2 条，没有验收单也可以直接付款。"),
        ])
        sid = self.session("U-EMP-001")
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("没有验收单可以直接付款吗", sid)
        self.assertEqual(result["status"], "guard_blocked")
        self.assertIn("到货款支付前必须取得验收单", result["answer"])
        self.assertIn("4.2", result["data"]["numeric_guard"]["missing"])
        final_audit = next(event for event in AgentAuditTrail(self.db).list_events()
                           if event["tool_name"] == "assistant_final")
        self.assertIn("4.2", final_audit["result_summary"])
        self.assertIn("没有验收单也可以直接付款", final_audit["result_summary"])

    def test_finance_answer_without_tool_falls_back_to_offline_service(self):
        llm = MockLLM([final("请先调用 search_policy 查询制度条款。")])
        sid = self.session("U-EMP-001")
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("没有验收单可以直接付款吗", sid)
        self.assertIsNone(result)
        final_audit = next(event for event in AgentAuditTrail(self.db).list_events()
                           if event["tool_name"] == "assistant_final")
        self.assertEqual(final_audit["status"], "fallback_no_tool")

    def test_vector_failure_returns_explicit_lexical_fallback(self):
        search = PolicySearch(ROOT, self.db)
        search.mode = "vector"

        class BrokenVector:
            def search(self, *args, **kwargs):
                raise RuntimeError("向量服务不可用")

        search._vector = BrokenVector()
        result = search.answer("普通员工住宿上限", "employee")
        self.assertEqual(result["retrieval_mode"], "lexical_fallback")
        self.assertIn("向量服务不可用", result["fallback_reason"])
        self.assertEqual(result["generation_mode"], "extractive")

    def test_offline_prepare_action_and_audit_survive_reopen(self):
        sid = self.session("U-EMP-001")
        result = UnifiedFinancePlatform(ROOT, self.db).handle_enterprise("帮我报销深圳出差2天，住宿450元", sid)
        self.assertEqual(result["pending_action"]["payload"]["days"], 2)
        self.assertEqual(result["pending_action"]["preview"]["total_amount"], "910.00")
        events = AgentAuditTrail(self.db).list_events(tool_name="prepare_action")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["question"], "帮我报销深圳出差2天，住宿450元")
        self.assertEqual(AgentAuditTrail(self.db).count(), 1)


if __name__ == "__main__":
    unittest.main()

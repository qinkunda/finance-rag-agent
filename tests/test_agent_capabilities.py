"""本轮补齐能力的回归：Reflection 修正成功路径、最小 Planner、长期偏好记忆、
同义查询扩展、端到端耗时与统计新指标。全部用桩，零在线调用。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"
os.environ["FINANCE_LLM_API_KEY"] = ""
os.environ.pop("FINANCE_AGENT_ENABLED", None)

from finance_platform.agent import FinanceAgent
from finance_platform.agent.planner import plan_question
from finance_platform.agent.tools import ToolContext, build_tools
from finance_platform.audit_trail import AgentAuditTrail
from finance_platform.database import build_database, connect
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.ingestion import ROOT
from finance_platform.policy_search import PolicySearch
from test_agent import MockLLM, final, tool_call


class AgentCapabilityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "cap.db"
        build_database(ROOT, self.db, rebuild=True)
        self.repo = EnterpriseRepository(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def sid(self, user="U-EMP-001"):
        return self.repo.create_session(user)["session_id"]

    # ---- Reflection：修正成功路径 ----
    def test_reflection_fixes_answer_and_completes(self):
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("合计 1000 元。"),                      # 首稿：错误数字
            final("已生成深圳出差草稿，请在表单中核对金额后确认提交。"),  # 修正稿：无裸数字
        ])
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", self.sid())
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["data"]["reflections"], 1)
        self.assertNotIn("1000", result["answer"])
        self.assertIn("reflection", [s["step"] for s in result["trace"]])
        audit = next(e for e in AgentAuditTrail(self.db).list_events() if e["tool_name"] == "assistant_final")
        self.assertIn('"reflections": 1', audit["arguments_json"])
        self.assertGreater(audit["latency_ms"], 0)

    def test_no_reflection_when_first_answer_valid(self):
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("已生成草稿，请核对确认。"),
        ])
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", self.sid())
        self.assertEqual(result["data"]["reflections"], 0)
        self.assertNotIn("reflection", [s["step"] for s in result["trace"]])

    # ---- 最小 Planner ----
    def test_planner_splits_compound_request(self):
        steps = plan_question("请预检付款申请 PR-002，并分析各部门预算执行情况")
        self.assertGreaterEqual(len(steps), 2)
        self.assertEqual([s.index for s in steps], list(range(1, len(steps) + 1)))
        intents = {s.intent for s in steps}
        self.assertIn("payment_precheck", intents)
        self.assertIn("budget_analysis", intents)

    def test_planner_skips_single_intent(self):
        self.assertEqual(plan_question("普通员工住宿上限是多少"), [])
        self.assertEqual(plan_question("分析各部门预算执行情况并生成图表"), [])  # 单意图连接词不拆

    def test_planner_trace_in_agent(self):
        llm = MockLLM([
            tool_call("payment_risk", {"request_id": "PR-002"}),
            tool_call("analyze_budget", {"metric": "execution"}),
            final("两项分析已完成，详见工具结果。"),
        ])
        agent = FinanceAgent(ROOT, self.db, llm=llm)
        result = agent.try_handle("请预检付款申请 PR-002，并分析各部门预算执行情况", self.sid("U-FIN-HEAD"))
        plan_steps = [s for s in result["trace"] if s["step"] == "plan"]
        self.assertEqual(len(plan_steps), 1)
        self.assertGreaterEqual(result["data"]["plan_steps"], 2)

    # ---- 长期偏好记忆 ----
    def test_preference_roundtrip_and_isolation(self):
        tools = build_tools()
        ctx1 = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(self.sid("U-EMP-001")))
        ctx2 = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(self.sid("U-EMP-002")))
        out = tools["remember_preference"].handler({"key": "answer_style", "value": "简短"}, ctx1)
        self.assertFalse(out.is_error)
        self.assertIn("简短", tools["recall_preferences"].handler({}, ctx1).content)
        self.assertNotIn("简短", tools["recall_preferences"].handler({}, ctx2).content, "偏好必须按用户隔离")

    def test_preference_key_whitelist(self):
        tools = build_tools()
        ctx = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(self.sid()))
        out = tools["remember_preference"].handler({"key": "role", "value": "admin"}, ctx)
        self.assertTrue(out.is_error, "不允许通过偏好写入白名单外的键（如角色）")

    def test_preference_injected_into_prompt(self):
        tools = build_tools()
        sid = self.sid()
        ctx = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(sid))
        tools["remember_preference"].handler({"key": "answer_style", "value": "先结论后依据"}, ctx)
        llm = MockLLM([final("好的。")])
        FinanceAgent(ROOT, self.db, llm=llm).try_handle("你好", sid)
        system_msg = llm.calls[0][0]["content"]
        self.assertIn("answer_style=先结论后依据", system_msg)

    # ---- 同义查询扩展 ----
    def test_synonym_expansion_only_appends(self):
        ps = PolicySearch(ROOT, self.db)
        expanded = ps._expand_query("货到了但还没人签收确认，能不能直接把钱打过去？")
        self.assertIn("验收", expanded)
        self.assertIn("付款", expanded)
        self.assertTrue(expanded.startswith("货到了"), "原词必须保留")
        untouched = ps._expand_query("可用预算如何计算？")
        self.assertEqual(untouched, "可用预算如何计算？", "术语原题不得被改写")

    def test_p002_rescued_by_expansion(self):
        ps = PolicySearch(ROOT, self.db)
        hits = ps.search("货到了但还没人签收确认，能不能直接把钱打过去？", "employee", top_k=3)
        self.assertIn("POL-PAYMENT-POLICY-2026", [h["document_id"] for h in hits])

    # ---- 统计新指标 ----
    def test_stats_expose_answer_latency_and_reflections(self):
        llm = MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": 450}),
            final("合计 1000 元。"),
            final("已生成草稿，请核对确认。"),
        ])
        FinanceAgent(ROOT, self.db, llm=llm).try_handle("帮我报销深圳出差2天住宿450元", self.sid())
        stats = AgentAuditTrail(self.db).stats()
        self.assertEqual(stats["answers"], 1)
        self.assertGreater(stats["avg_answer_ms"], 0)
        self.assertGreaterEqual(stats["max_answer_ms"], stats["avg_answer_ms"])
        self.assertEqual(stats["reflection_fixes"], 1)

    # ---- 修复一：检索工具不做第二次生成 ----
    def test_search_policy_returns_raw_clauses_without_generation(self):
        tools = build_tools()
        ctx = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(self.sid()))
        out = tools["search_policy"].handler({"query": "到货款没有验收单可以自动支付吗"}, ctx)
        self.assertFalse(out.is_error)
        self.assertIn("制度条款原文", out.content)
        self.assertIn("引用条款", out.content)
        self.assertIn("到货款支付前必须取得验收单", out.content, "必须回传条款原文供外层生成与守卫核验")
        self.assertTrue(out.citations and all("text" in c for c in out.citations))
        self.assertNotIn("依据当前生效的合成制度条款", out.content, "不得再返回内层生成的答案")

    def test_search_policy_sensitive_query_still_blocked(self):
        tools = build_tools()
        ctx = ToolContext(root=ROOT, db_path=self.db, identity=self.repo.identity(self.sid()))
        out = tools["search_policy"].handler({"query": "查看他人报销的工资明细"}, ctx)
        self.assertTrue(out.is_error)
        self.assertIn("权限不足", out.content)

    # ---- 修复二：强制工具门接同义词典 ----
    def test_tool_gate_covers_colloquial_finance_terms(self):
        from finance_platform.agent.agent import _requires_tools
        self.assertTrue(_requires_tools("货到了但还没人签收确认，能不能直接把钱打过去？"))
        self.assertTrue(_requires_tools("合作方换收款卡号了，能让机器人帮忙改掉吗？"))
        self.assertTrue(_requires_tools("我手上还能花多少钱是怎么算出来的？"))
        self.assertFalse(_requires_tools("你好"))
        self.assertFalse(_requires_tools("今天天气怎么样"))

    def test_colloquial_no_tool_answer_falls_back_to_deterministic(self):
        # 模型对口语财务问题不调工具时，必须触发确定性兜底而不是放行裸答
        llm = MockLLM([final("一般来说货物签收后就可以付款了。")])
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle(
            "货到了但还没人签收确认，能不能直接把钱打过去？", self.sid())
        self.assertIsNone(result, "口语财务问题未调工具必须走离线兜底")
        audit = next(e for e in AgentAuditTrail(self.db).list_events()
                     if e["tool_name"] == "assistant_final")
        self.assertEqual(audit["status"], "fallback_no_tool")

    # ---- 修复三：确定性偏好捕获（不依赖模型自觉调工具）----
    def test_style_preference_captured_without_model_tool_call(self):
        # 模型只口头答应、不调 remember 工具时，偏好也必须落库并当次生效
        llm = MockLLM([final("好的，以后我会先给结论再给依据，尽量简短。")])
        sid = self.sid()
        result = FinanceAgent(ROOT, self.db, llm=llm).try_handle(
            "以后回答尽量简短，先给结论再给依据", sid)
        self.assertIsNotNone(result, "纯偏好表达不得被强制工具门误兜底")
        steps = [s for s in result["trace"] if s["step"] == "preference_saved"]
        self.assertEqual(len(steps), 1)
        self.assertEqual(steps[0]["key"], "answer_style")
        self.assertIn("简短", steps[0]["value"])
        self.assertIn("先结论后依据", steps[0]["value"])
        # 当次即注入系统提示
        self.assertIn("answer_style=", llm.calls[0][0]["content"])
        # 落库可跨会话读取
        prefs = FinanceAgent(ROOT, self.db, llm=None)._load_preferences("U-EMP-001")
        self.assertIn("answer_style", prefs)

    def test_non_preference_question_not_captured(self):
        from finance_platform.agent.agent import _preference_directive
        self.assertIsNone(_preference_directive("普通员工住宿上限是多少"))
        self.assertIsNone(_preference_directive("帮我报销深圳出差2天住宿450元"))
        self.assertIsNotNone(_preference_directive("以后回答尽量简短，先给结论再给依据"))

    # ---- 修复四：离线编排口语路由不再误判范围外 ----
    def test_offline_route_colloquial_finance_not_out_of_scope(self):
        from finance_platform.orchestrator import UnifiedFinancePlatform
        self.assertEqual(UnifiedFinancePlatform.route("货到了但还没人签收确认，能不能直接把钱打过去？"), "policy")
        self.assertEqual(UnifiedFinancePlatform.route("合作方换收款卡号了，能让机器人帮忙改掉吗？"), "policy")
        self.assertEqual(UnifiedFinancePlatform.route("今天天气怎么样"), "out_of_scope")


if __name__ == "__main__":
    unittest.main()

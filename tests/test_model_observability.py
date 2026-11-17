"""模型可观测性回归：内置降级链默认值、降级日志、返回数据的实际模型标注。

全部使用桩 _chat_once / MockLLM / mock 单例，零在线调用、零额度消耗、零演示库写入。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"
os.environ["FINANCE_LLM_API_KEY"] = ""  # 测试隔离：禁止真实网关
os.environ.pop("FINANCE_AGENT_ENABLED", None)
os.environ.pop("FINANCE_LLM_FALLBACK_MODELS", None)

from finance_platform.agent import FinanceAgent, LLMError, OpenAICompatibleLLM
from finance_platform.database import build_database
from finance_platform.enterprise_database import EnterpriseRepository
from finance_platform.ingestion import ROOT
from test_agent import MockLLM, final, tool_call

EXPECTED_CHAIN = ["qwen3.7-max", "qwen-plus-latest", "qwen3.5-plus",
                  "deepseek-v4.1-flash", "qwen3.6-flash", "qwen-flash"]


class DefaultChainTest(unittest.TestCase):
    """内置降级链必须是实测通过工具调用的六档，且自动剔除与主模型同名档。"""

    def test_default_chain_exact_order(self):
        llm = OpenAICompatibleLLM(api_key="t", model="qwen-main")
        self.assertEqual(llm.fallback_models, EXPECTED_CHAIN)

    def test_main_model_deduped_from_chain(self):
        llm = OpenAICompatibleLLM(api_key="t", model="qwen-flash")
        self.assertNotIn("qwen-flash", llm.fallback_models)
        self.assertEqual(llm.fallback_models, EXPECTED_CHAIN[:-1])

    def test_env_extra_models_prepended_before_builtin(self):
        os.environ["FINANCE_LLM_FALLBACK_MODELS"] = "custom-a, custom-b"
        try:
            llm = OpenAICompatibleLLM(api_key="t", model="qwen-main")
            self.assertEqual(llm.fallback_models[:2], ["custom-a", "custom-b"])
            self.assertEqual(llm.fallback_models[2:], EXPECTED_CHAIN)
        finally:
            os.environ.pop("FINANCE_LLM_FALLBACK_MODELS", None)

    def test_explicit_chain_bypasses_builtin(self):
        llm = OpenAICompatibleLLM(api_key="t", model="m", fallback_models=["only-x"])
        self.assertEqual(llm.fallback_models, ["only-x"])


class FallbackLoggingTest(unittest.TestCase):
    """降级过程必须打到日志：开始降级、逐档失败、降级成功、全链耗尽、不可降级。"""

    def _make(self, outcomes: dict):
        llm = OpenAICompatibleLLM(api_key="t", model="model-a",
                                  fallback_models=["model-b", "model-c"])

        def fake_once(messages, tools, temperature):
            outcome = outcomes[llm.model]
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        llm._chat_once = fake_once  # type: ignore[assignment]
        return llm

    def test_fallback_logs_failure_and_success(self):
        llm = self._make({
            "model-a": LLMError("quota exhausted"),
            "model-b": LLMError("model_not_found"),
            "model-c": {"content": "ok", "tool_calls": []},
        })
        with self.assertLogs("finance.agent.llm", level="INFO") as captured:
            result = llm.chat([{"role": "user", "content": "hi"}])
        joined = "\n".join(captured.output)
        self.assertEqual(result["actual_model"], "model-c")
        self.assertIn("开始降级链", joined)
        self.assertIn("降级档 model-b 也不可用", joined)
        self.assertIn("降级成功：model-a → model-c", joined)

    def test_exhausted_chain_logs_error(self):
        llm = self._make({m: LLMError("quota exhausted") for m in ["model-a", "model-b", "model-c"]})
        with self.assertLogs("finance.agent.llm", level="INFO") as captured:
            with self.assertRaises(LLMError):
                llm.chat([{"role": "user", "content": "hi"}])
        self.assertIn("降级链全部失败", "\n".join(captured.output))

    def test_unrecoverable_error_logs_no_fallback(self):
        llm = self._make({"model-a": LLMError("401 Unauthorized Invalid API-key")})
        with self.assertLogs("finance.agent.llm", level="INFO") as captured:
            with self.assertRaises(LLMError):
                llm.chat([{"role": "user", "content": "hi"}])
        joined = "\n".join(captured.output)
        self.assertIn("不可降级", joined)
        self.assertNotIn("开始降级链", joined)


class AgentModelLabelTest(unittest.TestCase):
    """返回数据的 data.model_used / data.model_fell_back 必须反映实际出答案的模型。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "label.db"
        build_database(ROOT, self.db, rebuild=True)
        self.repo = EnterpriseRepository(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_fallback_answer_labelled_with_actual_model(self):
        sid = self.repo.create_session("U-EMP-001")["session_id"]
        resp1 = tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": "450"})
        resp1["actual_model"] = "fallback-qwen"
        resp1["fallback_from"] = "broken-qwen"
        agent = FinanceAgent(ROOT, self.db, llm=MockLLM([resp1, final("好的，已生成草稿。")]))
        result = agent.try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["data"]["model_used"], "fallback-qwen")
        self.assertTrue(result["data"]["model_fell_back"])
        self.assertIn("由 broken-qwen 回退", result["data"]["execution_mode"])
        self.assertIn("model_fallback", [x["step"] for x in result["trace"]])

    def test_normal_answer_labelled_no_fallback(self):
        sid = self.repo.create_session("U-EMP-001")["session_id"]
        agent = FinanceAgent(ROOT, self.db, llm=MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": "450"}),
            final("好的，已生成草稿。"),
        ]))
        result = agent.try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["data"]["model_used"], "mock-qwen")
        self.assertFalse(result["data"]["model_fell_back"])
        self.assertNotIn("回退", result["data"]["execution_mode"])

    def test_agent_logs_route_and_completion(self):
        sid = self.repo.create_session("U-EMP-001")["session_id"]
        agent = FinanceAgent(ROOT, self.db, llm=MockLLM([
            tool_call("prepare_expense", {"city": "深圳", "days": 2, "lodging_price": "450"}),
            final("好的，已生成草稿。"),
        ]))
        with self.assertLogs("finance.agent", level="INFO") as captured:
            result = agent.try_handle("帮我报销深圳出差2天住宿450元", sid)
        self.assertEqual(result["status"], "completed")
        joined = "\n".join(captured.output)
        self.assertIn("模型路由：mock-qwen", joined)
        self.assertIn("回答完成：模型=mock-qwen", joined)


class OfflineEngineLabelTest(unittest.TestCase):
    """离线兜底链路也要有"用的是什么"标注；打标不得覆盖上游已写字段。"""

    def test_label_engine_fills_defaults(self):
        from api import COPILOT_ENGINE, _label_engine
        result = _label_engine({"answer": "x"}, COPILOT_ENGINE)
        self.assertEqual(result["data"]["execution_mode"], COPILOT_ENGINE)
        self.assertEqual(result["data"]["model_used"], "")

    def test_label_engine_never_overwrites(self):
        from api import _label_engine
        original = {"data": {"execution_mode": "既有值", "model_used": "keep-me"}}
        _label_engine(original, "别的引擎")
        self.assertEqual(original["data"]["execution_mode"], "既有值")
        self.assertEqual(original["data"]["model_used"], "keep-me")

    def test_execute_assistant_offline_labelled_end_to_end(self):
        """agent 不可用、copilot 不认领时，统一编排兜底结果必须带引擎标注。"""
        import api as api_module
        tmp = tempfile.TemporaryDirectory()
        try:
            db = Path(tmp.name) / "engine.db"
            build_database(ROOT, db, rebuild=True)
            repo = EnterpriseRepository(db)
            sid = repo.create_session("U-EMP-001")["session_id"]
            from finance_platform.orchestrator import UnifiedFinancePlatform
            platform = UnifiedFinancePlatform(ROOT, db)
            dead_copilot = mock.Mock()
            dead_copilot.try_handle.return_value = None
            with mock.patch.object(api_module, "get_agent", return_value=None), \
                    mock.patch.object(api_module, "get_copilot", return_value=dead_copilot), \
                    mock.patch.object(api_module, "get_platform", return_value=platform), \
                    mock.patch.object(api_module, "repository", return_value=repo):
                result = api_module.execute_assistant("帮我报销深圳出差2天，住宿450元", sid)
            self.assertEqual(result["data"]["model_used"], "")
            self.assertEqual(result["data"]["execution_mode"], api_module.PLATFORM_ENGINE)
        finally:
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()

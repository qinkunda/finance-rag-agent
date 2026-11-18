"""混合检索回归：RRF 融合、双路权限过滤、显式降级、模式校验。

向量路用桩（零 API）；词法路真实跑本地语料。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ.pop("FINANCE_RETRIEVAL_MODE", None)

from finance_platform.ingestion import ROOT
from finance_platform.policy_search import PolicySearch


def _chunk(chunk_id: str, document_id: str, text: str, access: str = "internal") -> dict:
    return {"chunk_id": chunk_id, "document_id": document_id, "title": document_id,
            "version": "1.0", "effective_date": "2026-01-01", "source_path": "synthetic",
            "access_level": access, "labels": [], "text": text, "vector_distance": 0.1}


class FakeVector:
    """可控向量路：返回预设命中；rrf 场景关闭精排干扰。"""

    def __init__(self, hits=None, error: Exception | None = None):
        self.hits = hits or []
        self.error = error
        self.calls: list[tuple] = []

    def search(self, question, permissions, top_k=3):
        self.calls.append((question, set(permissions), top_k))
        if self.error:
            raise self.error
        return [dict(h) for h in self.hits[:top_k]]

    def _rerank(self, question, hits):
        return hits


class HybridModeTest(unittest.TestCase):
    def setUp(self):
        os.environ["FINANCE_RETRIEVAL_MODE"] = "hybrid"
        self.search = PolicySearch(ROOT)

    def tearDown(self):
        os.environ.pop("FINANCE_RETRIEVAL_MODE", None)

    def test_default_mode_is_hybrid(self):
        os.environ.pop("FINANCE_RETRIEVAL_MODE", None)
        self.assertEqual(PolicySearch(ROOT).mode, "hybrid")

    def test_invalid_mode_rejected(self):
        os.environ["FINANCE_RETRIEVAL_MODE"] = "magic"
        try:
            with self.assertRaises(ValueError):
                PolicySearch(ROOT)
        finally:
            os.environ["FINANCE_RETRIEVAL_MODE"] = "hybrid"

    def test_rrf_merges_both_channels_and_dedups(self):
        # 词法路真实命中 + 向量路桩命中（含一条与词法重叠的 chunk）
        lexical_hits = self.search._lexical_search("可用预算如何计算", "employee", 5)
        self.assertTrue(lexical_hits, "词法路应有命中作为融合素材")
        overlap = lexical_hits[0]
        vector_only = _chunk("CHUNK-VEC-ONLY", overlap["document_id"], "向量独占的预算条款文本")
        fake = FakeVector(hits=[vector_only, dict(overlap)])
        self.search._vector = fake
        merged = self.search.search("可用预算如何计算", "employee", top_k=5)
        ids = [h["chunk_id"] for h in merged]
        self.assertEqual(len(ids), len(set(ids)), "融合结果不得重复 chunk")
        self.assertIn(overlap["chunk_id"], ids)
        self.assertIn("CHUNK-VEC-ONLY", ids)
        # 双路都命中的 chunk RRF 分应高于单路
        top = merged[0]
        self.assertIn("rrf_score", top)
        self.assertEqual(top["chunk_id"], overlap["chunk_id"])
        self.assertEqual(self.search.last_search_mode, "hybrid")

    def test_vector_permission_set_passed_through(self):
        fake = FakeVector(hits=[])
        self.search._vector = fake
        self.search.search("可用预算如何计算", "employee", top_k=3)
        from roles_config import get_user_permissions
        self.assertEqual(fake.calls[0][1], set(get_user_permissions("employee")))

    def test_vector_failure_degrades_explicitly(self):
        self.search._vector = FakeVector(error=RuntimeError("embedding 服务不可用"))
        hits = self.search.search("可用预算如何计算", "employee", top_k=3)
        self.assertEqual(self.search.last_search_mode, "lexical_fallback")
        self.assertIn("embedding 服务不可用", self.search.fallback_reason)
        self.assertTrue(hits, "降级后词法路仍须给出结果")

    def test_vector_only_hit_respects_effective_window(self):
        # 向量路返回一条属于未来生效文档的 chunk，必须被生效期过滤剔除
        future_doc = "POL-TRAVEL-2027-V3-0"
        vec_hit = _chunk("CHUNK-FUTURE", future_doc, "未来版本差旅条款")
        self.search._vector = FakeVector(hits=[vec_hit])
        merged = self.search.search("差旅住宿标准", "employee", top_k=10, as_of="2026-11-18")
        self.assertNotIn("CHUNK-FUTURE", [h["chunk_id"] for h in merged])

    def test_answer_hybrid_uses_generation_gate(self):
        # hybrid 命中后应走生成门（这里关掉生成开关，验证回落摘录且模式仍标 hybrid）
        os.environ["FINANCE_GENERATION_ENABLED"] = "false"
        try:
            self.search._vector = FakeVector(hits=[])
            answer = self.search.answer("可用预算如何计算", "employee")
            self.assertEqual(answer["retrieval_mode"], "hybrid")
            self.assertEqual(answer["generation_mode"], "extractive")
        finally:
            os.environ.pop("FINANCE_GENERATION_ENABLED", None)


class ContrastScriptTest(unittest.TestCase):
    """对照实验脚本：词法基线（含同义扩展）可离线复现，且不得劣于历史裸词法水平。"""

    def test_lexical_baseline_reproducible(self):
        from scripts.eval_paraphrase_contrast import evaluate_mode
        report = evaluate_mode("lexical")
        m = report["metrics"]
        self.assertEqual(m["gold_hit_at_3"], "9/9")
        # 同义扩展后口语召回提升（历史裸词法 4/9、5/9 是改进前基线，只允许变好）
        self.assertEqual(m["paraphrase_hit_at_1"], "7/9")
        self.assertEqual(m["paraphrase_hit_at_3"], "9/9")
        self.assertFalse(m["degraded"])
        os.environ.pop("FINANCE_RETRIEVAL_MODE", None)


if __name__ == "__main__":
    unittest.main()

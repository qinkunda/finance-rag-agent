"""金标准检索验收的硬约束：把 scripts/eval_gold_retrieval.py 的结论固化进回归。

只断言"不得退步"的红线：拒答、命中、权限、版本、血缘、守卫。
与历史 RAGAS 指标（旧实验链）无关，验收对象是当前生产检索链。
"""
from __future__ import annotations

import os
import unittest

os.environ["FINANCE_OFFLINE_DEMO"] = "true"
os.environ.pop("FINANCE_RETRIEVAL_MODE", None)

from scripts.eval_gold_retrieval import run_evaluation


class GoldEvalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_evaluation()

    def test_01_all_hard_checks_pass(self):
        self.assertEqual(self.report["failures"], [])
        self.assertTrue(self.report["passed"])

    def test_02_retrieval_hit_rate_perfect(self):
        self.assertEqual(self.report["metrics"]["hit_at_1"], "9/9")
        self.assertEqual(self.report["metrics"]["hit_at_3"], "9/9")

    def test_03_refusal_and_permissions(self):
        self.assertEqual(self.report["metrics"]["refusal_accuracy"], "1/1")
        self.assertEqual(self.report["metrics"]["permission_leakage"], "pass")
        self.assertEqual(self.report["metrics"]["permission_monotonic"], "pass")

    def test_04_version_and_lineage(self):
        self.assertEqual(self.report["metrics"]["version_checks"], "4/4")
        self.assertEqual(self.report["metrics"]["citation_traceability"], "27/27")

    def test_05_numeric_guard_injection(self):
        self.assertEqual(self.report["metrics"]["numeric_guard_injection"], "pass")
        self.assertIn("88888", self.report["numeric_guard_injection"]["missing"])


if __name__ == "__main__":
    unittest.main()

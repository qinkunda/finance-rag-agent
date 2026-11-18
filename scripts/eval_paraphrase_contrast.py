# -*- coding: utf-8 -*-
"""检索模式对照实验：金标准原题 vs 口语化改写 × lexical / hybrid。

结论口径（2026-11-18 实测，详见 README 第 13 节）：
- 术语问法下词法即满分，不能外推到真实用户；
- 口语化问法词法显著漏召回，混合（BM25＋向量 RRF＋本地精排）用于补齐；
- hybrid 需要 embedding API（问题编码）＋已建向量索引；不可用时显式降级 lexical_fallback。

用法：
    python scripts/eval_paraphrase_contrast.py            # lexical 基线（零 API）
    python scripts/eval_paraphrase_contrast.py --hybrid   # 加跑 hybrid（需 key＋索引）
    python scripts/eval_paraphrase_contrast.py --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("FINANCE_OFFLINE_DEMO", "true")

GOLD_PATH = ROOT / "data" / "labels" / "gold_policy_queries.json"
PARA_PATH = ROOT / "data" / "labels" / "paraphrase_queries.json"


def _hits(search, question: str, role: str, expected: str, k: int) -> bool:
    docs = [h["document_id"] for h in search.search(question, user_role=role, top_k=k)]
    return expected in docs


def evaluate_mode(mode: str) -> dict:
    os.environ["FINANCE_RETRIEVAL_MODE"] = mode
    from finance_platform.policy_search import PolicySearch

    search = PolicySearch(ROOT)
    gold = [q for q in json.loads(GOLD_PATH.read_text(encoding="utf-8")) if not q["should_refuse"]]
    para = json.loads(PARA_PATH.read_text(encoding="utf-8"))
    rows = []
    metrics = {"mode": mode, "effective_mode": None}
    counters = {"gold_at_1": 0, "gold_at_3": 0, "para_at_1": 0, "para_at_3": 0}
    for q in gold:
        a1 = _hits(search, q["question"], q["role"], q["expected_document"], 1)
        a3 = _hits(search, q["question"], q["role"], q["expected_document"], 3)
        counters["gold_at_1"] += a1
        counters["gold_at_3"] += a3
        rows.append({"query_id": q["query_id"], "set": "gold", "at_1": a1, "at_3": a3,
                     "effective_mode": search.last_search_mode})
    for q in para:
        b1 = _hits(search, q["question"], q["role"], q["expected_document"], 1)
        b3 = _hits(search, q["question"], q["role"], q["expected_document"], 3)
        counters["para_at_1"] += b1
        counters["para_at_3"] += b3
        rows.append({"query_id": q["query_id"], "set": "paraphrase", "at_1": b1, "at_3": b3,
                     "effective_mode": search.last_search_mode,
                     "fallback_reason": search.fallback_reason})
    n_gold, n_para = len(gold), len(para)
    metrics.update({
        "gold_hit_at_1": f"{counters['gold_at_1']}/{n_gold}",
        "gold_hit_at_3": f"{counters['gold_at_3']}/{n_gold}",
        "paraphrase_hit_at_1": f"{counters['para_at_1']}/{n_para}",
        "paraphrase_hit_at_3": f"{counters['para_at_3']}/{n_para}",
        "degraded": any(r["effective_mode"] != mode for r in rows),
    })
    return {"metrics": metrics, "rows": rows}


def main() -> int:
    parser = argparse.ArgumentParser(description="金标准 vs 口语化 × 检索模式对照")
    parser.add_argument("--hybrid", action="store_true", help="加跑 hybrid（需 embedding key 与向量索引）")
    parser.add_argument("--json", type=str, default="", help="结果另存 JSON 路径")
    args = parser.parse_args()

    reports = [evaluate_mode("lexical")]
    if args.hybrid:
        reports.append(evaluate_mode("hybrid"))

    print("检索模式对照实验（gold=术语原题 9 题，paraphrase=口语改写 9 题）\n")
    header = f"{'模式':10} {'gold@1':8} {'gold@3':8} {'口语@1':8} {'口语@3':8} 降级"
    print(header)
    for report in reports:
        m = report["metrics"]
        print(f"{m['mode']:10} {m['gold_hit_at_1']:8} {m['gold_hit_at_3']:8} "
              f"{m['paraphrase_hit_at_1']:8} {m['paraphrase_hit_at_3']:8} "
              f"{'是' if m['degraded'] else '否'}")
    if args.json:
        Path(args.json).write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n已写入 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

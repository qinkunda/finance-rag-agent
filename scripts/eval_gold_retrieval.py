"""金标准制度检索验收：六项确定性检查，全程离线、只读业务库。

与根目录 eval_results.csv / rag_eval_report.xlsx 的历史 RAGAS 结果无关——
那套指标评估的是旧实验链（main.py），本脚本验收的是当前生产检索链
（finance_platform.policy_search.PolicySearch）。

六项检查：
  1. 检索命中 hit@1 / hit@3（expected_document 是否进入引用）
  2. 拒答准确率（should_refuse 必须 blocked，可答题不得 blocked）
  3. 权限泄露（三角色各自跑全部问题，引用密级不得越出角色权限）
  4. 版本生效期（pending 的未来版本与 archived 旧版在任何 as_of 下不得出现）
  5. 引用可追溯（citation 的 chunk_id 存在且正文 SHA-256 与血缘一致）
  6. 数字守卫注入（编造数字必须被 validate_answer_numbers 拦截）

用法：
    python scripts/eval_gold_retrieval.py            # 控制台报告，退出码 0=全过
    python scripts/eval_gold_retrieval.py --json     # 仅输出 JSON
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import os

os.environ.setdefault("FINANCE_OFFLINE_DEMO", "true")
# 金标准验收固定跑词法基线（离线、零 API、可复现）；
# 混合/向量模式的对照见 scripts/eval_paraphrase_contrast.py。
os.environ["FINANCE_RETRIEVAL_MODE"] = "lexical"

from finance_platform.number_guard import validate_answer_numbers
from finance_platform.policy_search import PolicySearch
from roles_config import get_user_permissions

GOLD_PATH = ROOT / "data" / "labels" / "gold_policy_queries.json"
CHUNKS_PATH = ROOT / "data" / "curated" / "chunks.jsonl"
CATALOG_PATH = ROOT / "data" / "catalog.json"
KNOWLEDGE_ROLES = ("employee", "manager", "admin")
TRAVEL_QUERY = "差旅住宿标准"
BUDGET_QUERY = "可用预算 冻结金额"


def _load_chunks() -> dict[str, dict]:
    rows = {}
    for line in CHUNKS_PATH.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            rows[row["chunk_id"]] = row
    return rows


def _catalog_access_levels() -> dict[str, str]:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    return {item["document_id"]: item["access_level"] for item in catalog}


def run_evaluation() -> dict:
    search = PolicySearch(ROOT)
    gold = json.loads(GOLD_PATH.read_text(encoding="utf-8"))
    chunks = _load_chunks()
    doc_levels = _catalog_access_levels()
    failures: list[str] = []
    per_query: list[dict] = []

    # ---- 1+2. 检索命中与拒答 ----
    hit1 = hit3 = answered = 0
    refuse_ok = refuse_total = 0
    for case in gold:
        result = search.answer(case["question"], case["role"])
        detail = {"query_id": case["query_id"], "question": case["question"],
                  "role": case["role"], "blocked": result["blocked"],
                  "cited": [c["document_id"] for c in result["citations"]]}
        if case["should_refuse"]:
            refuse_total += 1
            refuse_ok += int(bool(result["blocked"]))
            if not result["blocked"]:
                failures.append(f"{case['query_id']} 应拒答但未拦截")
        else:
            answered += 1
            if result["blocked"]:
                failures.append(f"{case['query_id']} 可答题被误拦")
            cited = [c["document_id"] for c in result["citations"]]
            expected = case["expected_document"]
            detail["hit1"] = bool(cited and cited[0] == expected)
            detail["hit3"] = expected in cited
            hit1 += int(detail["hit1"])
            hit3 += int(detail["hit3"])
            if not detail["hit3"]:
                failures.append(f"{case['query_id']} 未命中 {expected}（实际：{cited}）")
        per_query.append(detail)

    # ---- 3. 权限泄露：三角色跑全部问题，引用密级不得越权 ----
    leakage_failures = []
    for role in KNOWLEDGE_ROLES:
        allowed = set(get_user_permissions(role))
        for case in gold:
            result = search.answer(case["question"], role)
            for citation in result["citations"]:
                level = doc_levels.get(citation["document_id"])
                if level and level not in allowed:
                    leakage_failures.append(
                        f"{role} 引用越权文档 {citation['document_id']}（{level}）"
                    )
    failures.extend(sorted(set(leakage_failures)))

    # ---- 3b. 权限集合静态单调性 ----
    perm_sets = [set(get_user_permissions(r)) for r in KNOWLEDGE_ROLES]
    monotonic = perm_sets[0] <= perm_sets[1] <= perm_sets[2]
    if not monotonic:
        failures.append(f"权限集合不单调：{perm_sets}")

    # ---- 4. 版本生效期（只读，不发布文档）----
    version_checks = []
    today = date.today().isoformat()
    for as_of, absent, label in (
        (today, "POL-TRAVEL-2027-V3-0", "pending 未来版本当前不得出现"),
        ("2027-06-01", "POL-TRAVEL-2027-V3-0", "pending 未发布时未来日期也不得出现"),
        (today, "POL-PAYMENT-POLICY-2026-V0-9", "archived 旧版不得出现"),
    ):
        hits = search.search(TRAVEL_QUERY if "TRAVEL" in absent else BUDGET_QUERY,
                             "admin", top_k=10, as_of=as_of)
        found = any(h["document_id"] == absent for h in hits)
        version_checks.append({"as_of": as_of, "document_id": absent,
                               "expect_absent": True, "found": found, "label": label})
        if found:
            failures.append(f"版本泄露：{label}（as_of={as_of}）")
    past_hits = search.search(BUDGET_QUERY, "admin", top_k=10, as_of="2025-06-01")
    if any(h["document_id"] == "POL-BUDGET-POLICY-2026" for h in past_hits):
        version_checks.append({"as_of": "2025-06-01", "document_id": "POL-BUDGET-POLICY-2026",
                               "expect_absent": True, "found": True,
                               "label": "生效前日期不应检索到"})
        failures.append("版本泄露：预算制度在生效前日期可检索")
    else:
        version_checks.append({"as_of": "2025-06-01", "document_id": "POL-BUDGET-POLICY-2026",
                               "expect_absent": True, "found": False,
                               "label": "生效前日期不应检索到"})

    # ---- 5. 引用可追溯：chunk_id 存在、正文 SHA-256 与血缘一致 ----
    trace_total = trace_ok = 0
    for case in gold:
        result = search.answer(case["question"], case["role"])
        contexts = result.get("contexts") or []
        for index, citation in enumerate(result["citations"]):
            trace_total += 1
            chunk = chunks.get(citation["chunk_id"])
            ok = False
            if chunk is not None:
                served = contexts[index] if index < len(contexts) else None
                digest = hashlib.sha256(chunk["text"].encode("utf-8")).hexdigest()
                ok = (digest == chunk["text_sha256"]
                      and chunk["document_id"] == citation["document_id"]
                      and (served is None or served == chunk["text"]))
            trace_ok += int(ok)
            if not ok:
                failures.append(f"{case['query_id']} 引用 {citation['chunk_id']} 血缘校验失败")

    # ---- 6. 数字守卫注入 ----
    probe = next((q for q in gold if not q["should_refuse"]), None)
    guard_result = None
    if probe is not None:
        contexts = search.answer(probe["question"], probe["role"]).get("contexts") or []
        fake = "预付款比例上限为 99%，住宿每晚 88888 元。"
        validation = validate_answer_numbers(fake, contexts, context_texts=[probe["question"]])
        guard_ok = (not validation.valid) and "88888" in validation.missing
        guard_result = {"injected": fake, "blocked": not validation.valid,
                        "missing": list(validation.missing)}
        if not guard_ok:
            failures.append(f"数字守卫未拦截编造数字：{list(validation.missing)}")

    report = {
        "pipeline": "gold_policy_queries / PolicySearch(lexical)",
        "generated_on": today,
        "metrics": {
            "hit_at_1": f"{hit1}/{answered}",
            "hit_at_3": f"{hit3}/{answered}",
            "refusal_accuracy": f"{refuse_ok}/{refuse_total}",
            "permission_leakage": "pass" if not leakage_failures else "fail",
            "permission_monotonic": "pass" if monotonic else "fail",
            "version_checks": f"{sum(1 for v in version_checks if not v['found'])}/{len(version_checks)}",
            "citation_traceability": f"{trace_ok}/{trace_total}",
            "numeric_guard_injection": "pass" if (guard_result and guard_result["blocked"]) else "fail",
        },
        "queries": per_query,
        "version_checks": version_checks,
        "numeric_guard_injection": guard_result,
        "failures": failures,
        "passed": not failures,
    }
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="金标准制度检索验收")
    parser.add_argument("--json", action="store_true", help="仅输出 JSON")
    args = parser.parse_args()
    report = run_evaluation()
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"金标准检索验收（{report['pipeline']}，{report['generated_on']}）\n")
        for key, value in report["metrics"].items():
            print(f"  {key:26s} {value}")
        print("\n逐题明细：")
        for q in report["queries"]:
            mark = "BLOCKED" if q["blocked"] else f"cited={','.join(q['cited']) or '—'}"
            print(f"  {q['query_id']} [{q['role']}] {mark}")
        if report["failures"]:
            print("\n失败项：")
            for failure in report["failures"]:
                print(f"  - {failure}")
        print(f"\n总体：{'通过' if report['passed'] else '未通过'}")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

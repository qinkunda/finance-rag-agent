"""最小 Planner：把复合请求确定性拆解为有序子任务（不调用模型、零额外延迟）。

设计取舍：财务场景不采用"LLM 自由规划多步写操作"——写操作必须走人工确认门。
Planner 只识别可枚举的只读/预填意图组合（如"预检 PR-002 并分析预算"），
产出步骤清单注入系统提示，引导模型按序调用工具；单意图请求不规划、零开销。
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_JOIN = re.compile(r"并且|同时|然后|接着|之后|再|以及|并生成|并分析|并检查|并对比|，并|,并")


@dataclass
class PlanStep:
    index: int
    intent: str
    tool_hint: str


_INTENT_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    ("payment_precheck", "payment_risk / prepare_payment", ("付款", "PR-", "pr-")),
    ("expense_draft", "prepare_expense", ("报销", "出差")),
    ("budget_analysis", "analyze_budget", ("预算",)),
    ("reconciliation", "recon_report", ("对账",)),
    ("scenario_stats", "scenario_stats", ("场景统计", "事项数量")),
    ("policy_query", "search_policy", ("制度", "上限", "标准", "限额", "比例", "规则")),
]


def plan_question(question: str) -> list[PlanStep]:
    """仅当出现连接词且命中 ≥2 个不同意图时产出多步计划；否则返回空。"""
    if not _JOIN.search(question):
        return []
    matched: list[tuple[str, str]] = []
    for intent, hint, terms in _INTENT_RULES:
        if any(term in question for term in terms) and intent not in [m[0] for m in matched]:
            matched.append((intent, hint))
    if len(matched) < 2:
        return []
    return [PlanStep(i, intent, hint) for i, (intent, hint) in enumerate(matched, 1)]


def plan_prompt(steps: list[PlanStep]) -> str:
    lines = [f"{s.index}. {s.intent}（建议工具：{s.tool_hint}）" for s in steps]
    return ("\n\n本次请求已被规划器拆解为以下有序子任务，请按顺序逐个调用工具完成，"
            "全部完成后再给出汇总结论；任何写操作仍只能生成预填草稿：\n" + "\n".join(lines))

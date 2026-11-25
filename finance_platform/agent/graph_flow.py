"""LangGraph StateGraph 编排层：把受控 Agent 的执行流程显式化为状态机。

节点与条件边（与 README/简历口径一一对应）：
    START → prepare → model_call ⇄ tool_execute（循环，≤6 轮）
    model_call --无工具调用--> route_gate
    route_gate --财务问题未调工具--> no_tool_fallback → END（返回 None 交离线兜底）
    route_gate --放行--> guard
    guard --未通过且有工具证据--> reflection → guard（≤1 次）
    guard --通过/耗尽--> finalize → END

设计约束：
- State 只放可序列化数据；llm/emit/ctx 等运行时对象经 config.configurable 注入，不进 Checkpoint；
- SqliteSaver 按 request_id 作 thread_id 落检查点，每个超级步后可恢复（断点续传）；
- 行为契约与旧循环完全一致：trace 字段、审计口径、事件顺序、返回结构不变，由全量测试守护。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.checkpoint.sqlite import SqliteSaver

from ..number_guard import validate_answer_numbers
from .planner import plan_prompt, plan_question
from .tools import ToolContext

logger = logging.getLogger("finance.agent")

MAX_TOOL_ROUNDS = 6
MAX_REFLECTION_RETRIES = 1


class AgentState(TypedDict, total=False):
    # 输入
    question: str
    session_id: str
    request_id: str
    identity: dict
    # 路由与上下文
    model_name: str
    execution_mode: str
    messages: list
    prior: list
    plan_steps: list
    trace_pref: dict | None
    # 循环产物
    round_index: int
    final: str
    tools_used: list
    evidence: list
    citations: list
    viz: dict | None
    pending_action: dict | None
    # 守卫与反思
    guard_valid: bool
    guard_missing: list
    guard_checked: list
    reflections: int
    original_final: str
    # 出口
    exit_no_tool: bool
    status: str
    trace: list
    _pending_calls: list
    _result: dict


def build_agent_graph(agent, checkpointer=None):
    """构造并编译状态机。agent 提供 llm/tools/audit/db 等依赖；节点闭包引用。"""

    def _rt(config) -> dict:
        return config["configurable"]["__rt"]

    # ---------- 节点 ----------

    def prepare(state: AgentState, config) -> dict:
        rt = _rt(config)
        emit, llm = rt["emit"], rt["llm"]
        question, session_id = state["question"], state["session_id"]
        request_id = state["request_id"]
        identity = state["identity"]
        model_name = state["model_name"]
        ctx: ToolContext = rt["ctx"]

        emit("model_started", message=f"正在使用 {model_name} 分析问题", model=model_name)
        chain = getattr(llm, "fallback_models", None) or []
        logger.info("[%s] 模型路由：%s｜降级链：%s", request_id, model_name,
                    " → ".join(chain) if chain else "（无）")
        prior = agent._load_history(session_id)
        # 确定性偏好捕获
        from .agent import _preference_directive, _SYSTEM_PROMPT
        directive = _preference_directive(question)
        trace_pref = None
        if directive:
            key, value = directive
            out = agent.tools["remember_preference"].handler({"key": key, "value": value}, ctx)
            trace_pref = {"step": "preference_saved", "key": key, "value": value, "ok": not out.is_error}
            logger.info("[%s] 偏好捕获：%s=%s", request_id, key, value)
            emit("preference_saved", message=f"已记住偏好：{value}", key=key, value=value)
        prefs = agent._load_preferences(identity["user_id"])
        roles = "、".join(identity.get("roles") or ["employee"])
        system_prompt = _SYSTEM_PROMPT.format(roles=roles, level=identity.get("level") or "员工")
        if prefs:
            system_prompt += "\n\n用户长期偏好（须遵守，除非与本次明确要求冲突）：" + "；".join(
                f"{k}={v}" for k, v in prefs.items())
        plan_steps = plan_question(question)
        trace: list[dict] = [{"step": "model_route", "model": model_name, "request_id": request_id}]
        if trace_pref:
            trace.append(trace_pref)
        if plan_steps:
            system_prompt += plan_prompt(plan_steps)
            trace.append({"step": "plan", "steps": [{"index": s.index, "intent": s.intent} for s in plan_steps]})
            emit("plan_created", message=f"已拆解为 {len(plan_steps)} 个子任务", steps=len(plan_steps))
            logger.info("[%s] 规划：%s", request_id, " → ".join(s.intent for s in plan_steps))
        messages = [{"role": "system", "content": system_prompt}, *prior,
                    {"role": "user", "content": question}]
        return {"messages": messages, "prior": prior, "trace": trace,
                "plan_steps": [{"index": s.index, "intent": s.intent} for s in plan_steps],
                "trace_pref": trace_pref, "round_index": 0, "final": "",
                "tools_used": [], "evidence": [], "citations": [],
                "viz": None, "pending_action": None, "reflections": 0,
                "exit_no_tool": False}

    def model_call(state: AgentState, config) -> dict:
        rt = _rt(config)
        llm, emit = rt["llm"], rt["emit"]
        messages = list(state["messages"])
        model_name = state["model_name"]
        execution_mode = state["execution_mode"]
        trace = list(state["trace"])
        resp = llm.chat(messages=messages, tools=[t.schema for t in agent.tools.values()])
        if resp.get("actual_model"):
            fallback_from = resp.get("fallback_from") or model_name
            model_name = resp["actual_model"]
            execution_mode = f"LLM 工具调用（{model_name}，由 {fallback_from} 回退）"
            trace.append({"step": "model_fallback", "from": fallback_from, "to": model_name})
            emit("fallback", message=f"主模型不可用，已回退到 {model_name}",
                 from_model=fallback_from, model=model_name)
        tool_calls = resp.get("tool_calls") or []
        if not tool_calls:
            final = (resp.get("content") or "").strip() or "（模型未返回内容）"
            return {"final": final, "model_name": model_name,
                    "execution_mode": execution_mode, "trace": trace,
                    "_pending_calls": []}
        messages.append({"role": "assistant", "content": resp.get("content"), "tool_calls": tool_calls})
        return {"messages": messages, "model_name": model_name,
                "execution_mode": execution_mode, "trace": trace,
                "_pending_calls": tool_calls}

    def tool_execute(state: AgentState, config) -> dict:
        rt = _rt(config)
        emit, ctx = rt["emit"], rt["ctx"]
        request_id = state["request_id"]
        identity = state["identity"]
        question, session_id = state["question"], state["session_id"]
        model_name, execution_mode = state["model_name"], state["execution_mode"]
        messages = list(state["messages"])
        trace = list(state["trace"])
        evidence = list(state["evidence"])
        citations = list(state["citations"])
        tools_used = list(state["tools_used"])
        viz = state.get("viz")
        pending_action = state.get("pending_action")
        round_index = state["round_index"]
        for call in state.get("_pending_calls") or []:
            name = call.get("function", {}).get("name", "")
            raw_arguments = call.get("function", {}).get("arguments") or "{}"
            started = time.monotonic()
            status = "success"
            emit("tool_started", message=f"正在执行受控工具：{name}", tool=name, round=round_index + 1)
            try:
                args = json.loads(raw_arguments)
                if not isinstance(args, dict):
                    raise ValueError("工具参数必须是 JSON 对象")
            except (json.JSONDecodeError, ValueError) as exc:
                args = {}
                result_text = f"工具参数格式错误：{exc}"
                status = "error"
            tool = agent.tools.get(name)
            if tool is None and status == "success":
                result_text = f"工具不存在：{name}"
                status = "error"
            elif tool is not None and status == "success":
                try:
                    outcome = tool.handler(args, ctx)
                    result_text = outcome.content
                    status = "error" if outcome.is_error else "success"
                    if outcome.viz is not None:
                        evidence.append(outcome.viz)
                        if viz is None:
                            viz = outcome.viz
                    evidence.append(result_text)
                    if outcome.pending_action:
                        evidence.append(outcome.pending_action)
                        pending_action = outcome.pending_action
                    if outcome.citations:
                        citations.extend(outcome.citations)
                    tools_used.append(name)
                except PermissionError as exc:
                    result_text = f"权限不足：{exc}"
                    status = "permission_denied"
                except Exception as exc:
                    result_text = f"工具执行失败：{exc}"
                    status = "error"
            evidence.append(result_text)
            audit_id = agent.audit.record(
                request_id=request_id, session_id=session_id, identity=identity, question=question,
                tool_name=name or "unknown_tool", arguments=args if args else raw_arguments,
                result=result_text, status=status, model_name=model_name,
                execution_mode=execution_mode, started_at=started,
            )
            trace.append({"step": "tool_call", "tool": name, "status": status, "audit_id": audit_id})
            emit("tool_completed", message=f"工具执行完成：{status}", tool=name,
                 status=status, audit_id=audit_id)
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "name": name, "content": result_text})
        updates = {"messages": messages, "trace": trace, "evidence": evidence,
                   "citations": citations, "tools_used": tools_used, "viz": viz,
                   "pending_action": pending_action, "round_index": round_index + 1,
                   "_pending_calls": []}
        if round_index + 1 >= MAX_TOOL_ROUNDS:
            updates["final"] = "已调用多个工具但仍未形成结论，请把问题拆小或补充条件后再试。"
        return updates

    def route_gate(state: AgentState, config) -> dict:
        from .agent import _requires_tools
        rt = _rt(config)
        emit = rt["emit"]
        if not state["tools_used"] and _requires_tools(state["question"]) and not state.get("trace_pref"):
            agent.audit.record(
                request_id=state["request_id"], session_id=state["session_id"],
                identity=state["identity"], question=state["question"],
                tool_name="assistant_final", arguments={"tools_used": []},
                result={"status": "fallback_no_tool", "model_answer": state["final"]},
                status="fallback_no_tool", model_name=state["model_name"],
                execution_mode=state["execution_mode"],
            )
            emit("fallback", message="模型未调用必要工具，已切换确定性业务服务")
            return {"exit_no_tool": True}
        return {"exit_no_tool": False, "original_final": state["final"]}

    def guard(state: AgentState, config) -> dict:
        context_texts = [state["question"]] + [m.get("content") or "" for m in state["prior"]]
        validation = validate_answer_numbers(state["final"], state["evidence"],
                                             context_texts=context_texts)
        return {"guard_valid": validation.valid,
                "guard_missing": list(validation.missing),
                "guard_checked": list(validation.checked)}

    def reflection(state: AgentState, config) -> dict:
        rt = _rt(config)
        llm, emit = rt["llm"], rt["emit"]
        reflections = state["reflections"] + 1
        missing = state["guard_missing"]
        trace = list(state["trace"])
        messages = list(state["messages"])
        final = state["final"]
        emit("reflection_started", message="终稿数字未通过校验，正在自我修正", attempt=reflections)
        trace.append({"step": "reflection", "attempt": reflections, "missing": list(missing)})
        logger.info("[%s] 反思修正第 %d 次：缺失数字 %s", state["request_id"], reflections,
                    "、".join(missing))
        messages.append({"role": "assistant", "content": final})
        messages.append({"role": "user", "content": (
            "你的回答中这些数字无法在工具结果中核验：" + "、".join(missing)
            + "。请重写回答：只使用工具结果中出现过的精确数字，或删去无法核验的数字改为定性描述；"
              "不要引入任何新数字。")})
        resp = llm.chat(messages=messages, tools=None)
        revised = (resp.get("content") or "").strip()
        if revised:
            final = revised
        return {"reflections": reflections, "final": final, "messages": messages, "trace": trace}

    def finalize(state: AgentState, config) -> dict:
        rt = _rt(config)
        emit = rt["emit"]
        from .agent import _safe_draft_answer, _safe_policy_answer, _build_report
        trace = list(state["trace"])
        final = state["final"]
        valid = state["guard_valid"]
        missing = state["guard_missing"]
        checked = state["guard_checked"]
        pending_action = state.get("pending_action")
        citations = state["citations"]
        status = "completed" if valid else "guard_blocked"
        if not valid:
            if pending_action:
                final = ("数字校验守卫已拦截模型回答中的未核验数字；以下改为工具直接生成的安全说明：\n"
                         + _safe_draft_answer(pending_action))
            elif citations:
                final = ("数字校验守卫已拦截模型回答中的未核验数字；以下改为检索条款原文：\n"
                         + _safe_policy_answer(citations))
            else:
                final = ("数字校验守卫已拦截这次回答：模型给出了无法由工具结果核验的数字 "
                         + "、".join(missing)
                         + "。这些数字未作为事实返回。请重新提问或缩小分析范围。")
            trace.append({"step": "numeric_guard", "status": "blocked", "missing": list(missing),
                          "deterministic_draft_fallback": bool(pending_action),
                          "deterministic_policy_fallback": bool(citations)})
            emit("guard_blocked", message="终稿数字校验未通过，已拦截", missing=list(missing))
        else:
            trace.append({"step": "numeric_guard", "status": "passed", "checked": list(checked)})
        started_total = rt["started_total"]
        agent.audit.record(
            request_id=state["request_id"], session_id=state["session_id"],
            identity=state["identity"], question=state["question"],
            tool_name="assistant_final",
            arguments={"tools_used": state["tools_used"], "reflections": state["reflections"]},
            result={"status": status, "numeric_guard": valid, "missing": list(missing),
                    "rejected_answer": state.get("original_final") if not valid else None},
            status=status, model_name=state["model_name"],
            execution_mode=state["execution_mode"], started_at=started_total,
        )
        agent._append_history(state["session_id"], [
            {"role": "user", "content": state["question"]},
            {"role": "assistant", "content": final},
        ])
        elapsed_ms = round((time.monotonic() - started_total) * 1000)
        data: dict[str, Any] = {
            "copilot": True, "execution_mode": state["execution_mode"], "question": state["question"],
            "audit_request_id": state["request_id"], "model_used": state["model_name"],
            "model_fell_back": any(step["step"] == "model_fallback" for step in trace),
            "total_latency_ms": elapsed_ms, "reflections": state["reflections"],
            "plan_steps": len(state.get("plan_steps") or []),
            "numeric_guard": {"valid": valid, "missing": list(missing), "checked": list(checked)},
        }
        viz = state.get("viz")
        if viz:
            viz = dict(viz)
            detail = viz.get("detail") or {"columns": [], "rows": []}
            if viz.get("chart", {}).get("svg") and not viz.get("report_html"):
                viz["report_html"] = _build_report(
                    title=viz["chart"].get("title", "智能体分析报告"), question=state["question"],
                    identity=state["identity"], tools_used=state["tools_used"], summary=final[:400],
                    chart_svg=viz["chart"]["svg"], detail=detail)
            data.update(viz)
        unique_citations = list({item["chunk_id"]: item for item in citations}.values())
        logger.info("[%s] 回答完成：模型=%s 状态=%s 工具=%s 反思=%d 端到端=%dms", state["request_id"],
                    state["model_name"], status, ",".join(state["tools_used"]) or "（无）",
                    state["reflections"], elapsed_ms)
        emit("model_completed", message="回答已完成校验", status=status, model=state["model_name"],
             latency_ms=elapsed_ms)
        result = {
            "answer": final, "status": status, "scenario": "agent_tool_calling", "data": data,
            "citations": unique_citations, "trace": trace, "session_id": state["session_id"],
            "human_confirmation_required": pending_action is not None,
            "pending_action": pending_action, "platform_mode": "online",
        }
        return {"status": status, "final": final, "trace": trace, "_result": result}

    # ---------- 条件边 ----------

    def after_model(state: AgentState) -> str:
        if state.get("_pending_calls"):
            return "tool_execute"
        return "route_gate"

    def after_tools(state: AgentState) -> str:
        if state["round_index"] >= MAX_TOOL_ROUNDS:
            return "route_gate"  # 轮次耗尽：以兜底文案进守卫（与旧 for-else 一致）
        return "model_call"

    def after_gate(state: AgentState) -> str:
        return END if state.get("exit_no_tool") else "guard"

    def after_guard(state: AgentState) -> str:
        if (not state["guard_valid"] and state["reflections"] < MAX_REFLECTION_RETRIES
                and state["tools_used"]):
            return "reflection"
        return "finalize"

    builder = StateGraph(AgentState)
    builder.add_node("prepare", prepare)
    builder.add_node("model_call", model_call)
    builder.add_node("tool_execute", tool_execute)
    builder.add_node("route_gate", route_gate)
    builder.add_node("guard", guard)
    builder.add_node("reflection", reflection)
    builder.add_node("finalize", finalize)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "model_call")
    builder.add_conditional_edges("model_call", after_model, ["tool_execute", "route_gate"])
    builder.add_conditional_edges("tool_execute", after_tools, ["model_call", "route_gate"])
    builder.add_conditional_edges("route_gate", after_gate, ["guard", END])
    builder.add_conditional_edges("guard", after_guard, ["reflection", "finalize"])
    builder.add_edge("reflection", "guard")
    builder.add_edge("finalize", END)
    return builder.compile(checkpointer=checkpointer)


def make_checkpointer(db_path) -> SqliteSaver:
    """检查点与业务库同文件不同表（langgraph 自建 checkpoints 表），跨进程可恢复。"""
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    return SqliteSaver(conn)

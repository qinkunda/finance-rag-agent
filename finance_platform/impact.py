"""多跳影响分析：回答"一笔变更会波及哪些在途资金"。

与 `graph.py` 的分工：
- `graph.py`：关系可视化（把已有外键关系画出来，只改变呈现方式，不产生新信息）；
- 本模块：影响推导（沿关系链推导波及范围、跳数、在途金额，产出关系库难以直接给出的新信息）。

设计原则：
1. 只基于 SQLite 明确关系与业务状态推导，不做概率推测、不预测未来；
2. 金额一律 Decimal 字符串，不参与浮点运算；
3. 每条受影响节点都给出完整路径（为什么它被影响），可审计；
4. 权限与 graph.query 同一口径，fail-closed。
"""
from __future__ import annotations

from collections import deque
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .database import connect
from .enterprise_database import OPEN_STATUSES, EnterpriseRepository
from .graph import FinanceGraphService
from .ingestion import ROOT

# 视为"在途/未结清"的状态：这些才是真正会受变更波及的资金
IN_FLIGHT_ITEM_STATUSES = OPEN_STATUSES | {"needs_supplement"}
# 视为"已停用"的主数据状态：下游在途付款会被阻断
BLOCKING_VENDOR_STATUSES = {"frozen", "inactive", "suspended"}
BLOCKING_CONTRACT_STATUSES = {"frozen", "suspended", "terminated", "cancelled"}
# 不穿透的枢纽节点：
# - budget：预算项目是多对多汇聚点，穿过去会把整个项目的事项都算进来；
# - user：经申请人/处理人会扩散到其提交的所有无关单据。
# 二者保留为叶子节点（提示"同属该预算项目/同一经手人"），不作为传播路径。
HUB_NODE_TYPES = {"budget", "user"}


def _money(*values: Any) -> Decimal:
    total = Decimal("0")
    for value in values:
        if value in (None, ""):
            continue
        try:
            total += Decimal(str(value))
        except (InvalidOperation, ValueError):
            continue
    return total


class ImpactAnalyzer:
    """沿业务关系链推导影响面；纯读，不写库。"""

    def __init__(self, root: Path = ROOT, db_path: Path | None = None):
        self.root = root
        self.graph = FinanceGraphService(root, db_path)
        self.db_path = self.graph.db_path
        self.repository: EnterpriseRepository = self.graph.repository

    # ---------- 内部：图与状态 ----------

    def _load(self) -> tuple[dict[str, dict], list[dict], dict[str, list[tuple[str, str]]]]:
        graph = self.graph.build()
        nodes = {node["id"]: node for node in graph["nodes"]}
        adjacency: dict[str, list[tuple[str, str]]] = {}
        for edge in graph["edges"]:
            adjacency.setdefault(edge["source"], []).append((edge["target"], edge["type"]))
            adjacency.setdefault(edge["target"], []).append((edge["source"], edge["type"]))
        return nodes, graph["edges"], adjacency

    def _business_state(self) -> dict[str, dict[str, Any]]:
        """读出影响判定需要的业务状态：在途事项、可提交付款、预算预留、主数据状态。"""
        with connect(self.db_path) as conn:
            # 事项在图谱中的节点 id 是 item_id（如 WI-PR-001），因此按 item_id 建索引
            items = {
                row["item_id"]: dict(row) for row in conn.execute(
                    "SELECT * FROM work_items WHERE scenario IN ('payment','expense','reconciliation')")
            }
            reservations = [dict(row) for row in conn.execute("SELECT * FROM budget_reservations")]
            vendors = {row["vendor_id"]: dict(row) for row in conn.execute("SELECT * FROM vendors")}
            contracts = {row["contract_id"]: dict(row) for row in conn.execute("SELECT * FROM contracts")}
            pending_requests = {
                row["request_id"]: dict(row) for row in conn.execute(
                    "SELECT * FROM payment_requests WHERE request_id NOT IN "
                    "(SELECT record_id FROM work_items WHERE scenario='payment')")
            }
        return {"items": items, "reservations": reservations, "vendors": vendors,
                "contracts": contracts, "pending_requests": pending_requests}

    @staticmethod
    def _shortest_paths(start: str, adjacency: dict[str, list[tuple[str, str]]],
                        max_depth: int, node_types: dict[str, str],
                        hub_types: set[str]) -> dict[str, list[dict[str, str]]]:
        """BFS 记录到每个可达节点的最短路径（含每一跳的关系类型），用于解释"为什么被影响"。

        枢纽节点（如预算项目）本身纳入结果但不再向下扩展，避免影响面被放大到
        "同项目下所有无关事项"。
        """
        paths: dict[str, list[dict[str, str]]] = {start: []}
        queue: deque[tuple[str, int]] = deque([(start, 0)])
        while queue:
            current, level = queue.popleft()
            if level >= max_depth:
                continue
            if current != start and node_types.get(current) in hub_types:
                continue
            for neighbor, edge_type in adjacency.get(current, []):
                if neighbor in paths:
                    continue
                paths[neighbor] = paths[current] + [{"from": current, "relation": edge_type, "to": neighbor}]
                queue.append((neighbor, level + 1))
        return paths

    # ---------- 主流程 ----------

    def analyze(self, session_id: str, record_id: str, depth: int = 4) -> dict[str, Any]:
        identity = self.repository.identity(session_id)
        depth = min(max(int(depth), 1), 6)
        nodes, _, adjacency = self._load()

        center = self._resolve_center(record_id, nodes)
        self._assert_permission(identity, center)

        paths = self._shortest_paths(center["id"], adjacency, depth,
                                     {node_id: node["type"] for node_id, node in nodes.items()},
                                     HUB_NODE_TYPES)
        state = self._business_state()
        affected = self._classify(paths, nodes, state, center)
        summary = self._summarize(affected, state, center, depth)
        return {
            "center": {"id": center["id"], "type": center["type"], "label": center["label"]},
            "depth": depth,
            "summary": summary,
            "affected": affected,
            "narrative": self._narrative(center, summary, affected),
            "source": "sqlite_deterministic_relations",
        }

    def _resolve_center(self, record_id: str, nodes: dict[str, dict]) -> dict:
        if record_id in nodes:
            return nodes[record_id]
        matches = [node for node_id, node in nodes.items() if record_id in node_id]
        if not matches:
            raise KeyError("图谱中未找到该记录")
        return matches[0]

    def _assert_permission(self, identity: dict, center: dict) -> None:
        """与 graph.query 同口径：事项按可见范围，其他记录按角色。"""
        finance_roles = {"auditor", "finance_reviewer", "finance_bp", "finance_manager",
                         "treasury", "accountant"}
        if center["type"] == "work_item":
            with connect(self.db_path) as conn:
                item = conn.execute("SELECT * FROM work_items WHERE item_id=?", (center["id"],)).fetchone()
            if item and not self.repository.can_view(identity, dict(item)):
                raise PermissionError("无权查看该事项的影响分析")
            return
        if center["type"] == "payment_request":
            with connect(self.db_path) as conn:
                request = conn.execute("SELECT requester FROM payment_requests WHERE request_id=?",
                                       (center["id"],)).fetchone()
            if request and request["requester"] != identity["user_id"] and not set(identity["roles"]) & finance_roles:
                raise PermissionError("无权查看该付款申请的影响分析")
            return
        if not set(identity["roles"]) & finance_roles:
            raise PermissionError("普通员工请按本人单据做影响分析")

    def _classify(self, paths: dict[str, list[dict[str, str]]], nodes: dict[str, dict],
                  state: dict[str, Any], center: dict) -> list[dict[str, Any]]:
        affected: list[dict[str, Any]] = []
        for node_id, path in paths.items():
            if node_id == center["id"]:
                continue
            node = nodes.get(node_id)
            if not node:
                continue
            hops = len(path)
            entry: dict[str, Any] = {
                "id": node_id, "type": node["type"], "label": node.get("label", node_id),
                "hops": hops,
                "impact": "直接影响" if hops == 1 else ("间接影响" if hops == 2 else "关联"),
                "path": path,
            }
            # 事项类节点补状态、金额与是否在途
            if node["type"] == "work_item":
                item = state["items"].get(node_id)
                if item:
                    entry.update({
                        "status": item["status"],
                        "amount": str(item["amount"]),
                        "in_flight": item["status"] in IN_FLIGHT_ITEM_STATUSES,
                        "scenario": item["scenario"],
                        "current_assignee": item["current_assignee"],
                        "requires_finance_manager": bool(item["requires_finance_manager"]),
                    })
            elif node["type"] == "payment_request":
                pending = state["pending_requests"].get(node_id)
                entry.update({
                    "status": "未进入流程" if pending else "已进入流程",
                    "amount": str((pending or {}).get("amount") or node["properties"].get("amount")),
                    "in_flight": bool(pending),
                })
            elif node["type"] == "contract":
                contract = state["contracts"].get(node_id)
                if contract:
                    entry.update({"status": contract["status"], "amount": str(contract["total_amount"]),
                                  "blocked_source": contract["status"] in BLOCKING_CONTRACT_STATUSES})
            elif node["type"] == "vendor":
                vendor = state["vendors"].get(node_id)
                if vendor:
                    entry.update({"status": vendor["status"], "risk_level": vendor["risk_level"],
                                  "blocked_source": vendor["status"] in BLOCKING_VENDOR_STATUSES})
            elif node["type"] == "budget":
                entry["amount"] = None
            affected.append(entry)
        # 先按在途优先，再按跳数，最后按类型
        affected.sort(key=lambda x: (not x.get("in_flight"), x["hops"], x["type"], x["id"]))
        return affected

    def _summarize(self, affected: list[dict[str, Any]], state: dict[str, Any],
                   center: dict, depth: int) -> dict[str, Any]:
        in_flight = [x for x in affected if x.get("in_flight") and x["type"] == "work_item"]
        pending = [x for x in affected if x.get("in_flight") and x["type"] == "payment_request"]
        at_risk = _money(*[x.get("amount") for x in in_flight + pending])
        # 阻断判定：中心或其上游主数据处于停用/冻结状态时，下游在途付款会被拦
        blocked_reason = ""
        blocked = 0
        if center["type"] == "vendor":
            vendor = state["vendors"].get(center["id"])
            if vendor and vendor["status"] in BLOCKING_VENDOR_STATUSES:
                blocked = len(in_flight) + len(pending)
                blocked_reason = f"供应商状态为 {vendor['status']}，下游在途付款将无法通过预检"
        if center["type"] == "contract":
            contract = state["contracts"].get(center["id"])
            if contract and contract["status"] in BLOCKING_CONTRACT_STATUSES:
                blocked = len(in_flight) + len(pending)
                blocked_reason = f"合同状态为 {contract['status']}，下游在途付款将无法继续"
        by_type: dict[str, int] = {}
        for entry in affected:
            by_type[entry["type"]] = by_type.get(entry["type"], 0) + 1
        return {
            "affected_total": len(affected),
            "in_flight_items": len(in_flight),
            "pending_requests": len(pending),
            "at_risk_amount": str(_money(at_risk)),
            "max_hops": max((x["hops"] for x in affected), default=0),
            "depth": depth,
            "by_type": by_type,
            "blocked_count": blocked,
            "blocked_reason": blocked_reason,
        }

    @staticmethod
    def _narrative(center: dict, summary: dict[str, Any], affected: list[dict[str, Any]]) -> str:
        if not summary["affected_total"]:
            return f"{center['label']} 在 {summary['depth']} 跳内没有关联记录，变更影响面为空。"
        parts = [f"以 {center['label']}（{center['type']}）为中心，"
                 f"{summary['depth']} 跳内共关联 {summary['affected_total']} 个节点"]
        if summary["in_flight_items"] or summary["pending_requests"]:
            parts.append(f"其中在途/待发起 {summary['in_flight_items'] + summary['pending_requests']} 项，"
                         f"涉及金额 {summary['at_risk_amount']}")
        else:
            parts.append("当前没有在途资金受影响")
        if summary["blocked_reason"]:
            parts.append(f"⚠ {summary['blocked_reason']}（{summary['blocked_count']} 项）")
        return "；".join(parts) + "。"
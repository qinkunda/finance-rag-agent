from __future__ import annotations

import json
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .database import connect

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_audit_events (
    audit_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    user_name TEXT NOT NULL,
    question TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    result_summary TEXT NOT NULL,
    status TEXT NOT NULL,
    model_name TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_audit_created ON agent_audit_events(created_at);
CREATE INDEX IF NOT EXISTS idx_agent_audit_request ON agent_audit_events(request_id);
CREATE INDEX IF NOT EXISTS idx_agent_audit_session ON agent_audit_events(session_id);
"""

_SENSITIVE_KEYS = {"api_key", "apikey", "token", "secret", "password", "authorization"}


def _safe_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): "[REDACTED]" if str(key).lower() in _SENSITIVE_KEYS else _safe_value(item)
                for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _json(value: Any) -> str:
    return json.dumps(_safe_value(value), ensure_ascii=False, default=str)


class AgentAuditTrail:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        with connect(self.db_path) as conn:
            conn.executescript(_SCHEMA)

    def record(self, *, request_id: str, session_id: str, identity: dict[str, Any], question: str,
               tool_name: str, arguments: Any, result: Any, status: str, model_name: str = "",
               execution_mode: str = "rules", started_at: float | None = None) -> str:
        audit_id = "AUD-" + uuid.uuid4().hex[:16].upper()
        latency_ms = round((time.monotonic() - started_at) * 1000) if started_at is not None else 0
        result_text = result if isinstance(result, str) else _json(result)
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO agent_audit_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (audit_id, request_id, session_id, identity.get("user_id", ""),
                 identity.get("display_name", identity.get("user_id", "")), question[:1000], tool_name,
                 _json(arguments), result_text[:4000], status, model_name, execution_mode, latency_ms,
                 datetime.now(timezone.utc).isoformat()),
            )
        return audit_id

    def list_events(self, *, limit: int = 50, session_id: str | None = None,
                    tool_name: str | None = None) -> list[dict[str, Any]]:
        clauses, params = [], []
        if session_id:
            clauses.append("session_id=?")
            params.append(session_id)
        if tool_name:
            clauses.append("tool_name=?")
            params.append(tool_name)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(min(max(int(limit), 1), 200))
        with connect(self.db_path) as conn:
            return [dict(row) for row in conn.execute(
                f"SELECT * FROM agent_audit_events{where} ORDER BY created_at DESC,audit_id DESC LIMIT ?", params
            )]

    def count(self) -> int:
        with connect(self.db_path) as conn:
            return conn.execute("SELECT COUNT(*) FROM agent_audit_events").fetchone()[0]

    def stats(self, *, days: int | None = None) -> dict[str, Any]:
        """聚合已有审计事件，只读；不写库、不调用模型。

        统计口径全部来自 agent_audit_events 的既有字段，不做推断：
        - 失败：status='error'；拦截：status='guard_blocked'；权限拦截：status='permission_denied'
        - 模型降级：execution_mode='fallback'（网关不可用）或 execution_mode 含“回退”（主模型降级）
        """
        clauses: list[str] = []
        params: list[Any] = []
        if days is not None:
            days = min(max(int(days), 1), 365)
            since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
            clauses.append("created_at>=?")
            params.append(since)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        with connect(self.db_path) as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM agent_audit_events{where}", params).fetchone()[0]
            if not total:
                return {"total": 0, "window_days": days, "failure_rate": 0.0, "guard_blocked_rate": 0.0,
                        "permission_denied_rate": 0.0, "avg_latency_ms": 0, "max_latency_ms": 0,
                        "distinct_users": 0, "distinct_sessions": 0, "by_status": [], "by_tool": [],
                        "by_day": [], "by_execution_mode": [], "model_fallbacks": 0,
                        "answers": 0, "avg_answer_ms": 0, "max_answer_ms": 0, "reflection_fixes": 0,
                        "status_counts": {"error": 0, "guard_blocked": 0, "permission_denied": 0}}

            status_rows = conn.execute(
                f"SELECT status,COUNT(*) AS n FROM agent_audit_events{where} GROUP BY status ORDER BY n DESC", params
            ).fetchall()
            tool_rows = conn.execute(
                f"""SELECT tool_name,COUNT(*) AS n,
                           SUM(CASE WHEN status='error' THEN 1 ELSE 0 END) AS errors,
                           SUM(CASE WHEN status='guard_blocked' THEN 1 ELSE 0 END) AS blocked,
                           AVG(latency_ms) AS avg_latency,MAX(latency_ms) AS max_latency
                    FROM agent_audit_events{where}
                    GROUP BY tool_name ORDER BY n DESC,tool_name""", params
            ).fetchall()
            day_rows = conn.execute(
                f"""SELECT substr(created_at,1,10) AS day,COUNT(*) AS n
                    FROM agent_audit_events{where} GROUP BY day ORDER BY day DESC LIMIT 14""", params
            ).fetchall()
            mode_rows = conn.execute(
                f"SELECT execution_mode,COUNT(*) AS n FROM agent_audit_events{where} "
                f"GROUP BY execution_mode ORDER BY n DESC", params
            ).fetchall()
            summary = conn.execute(
                f"""SELECT COUNT(DISTINCT user_id) AS users,COUNT(DISTINCT session_id) AS sessions,
                           AVG(latency_ms) AS avg_latency,MAX(latency_ms) AS max_latency
                    FROM agent_audit_events{where}""", params
            ).fetchone()
            fallbacks = conn.execute(
                f"""SELECT COUNT(*) FROM agent_audit_events{where}
                    {"AND" if where else "WHERE"} (execution_mode='fallback' OR execution_mode LIKE '%回退%')""",
                params
            ).fetchone()[0]
            # 端到端回答耗时：assistant_final 的 latency_ms 现在记全链路（模型＋工具＋守卫＋反思）
            answer_where = where + (" AND" if where else " WHERE") + " tool_name='assistant_final' AND latency_ms>0"
            answer_row = conn.execute(
                f"""SELECT COUNT(*) AS n,AVG(latency_ms) AS avg_ms,MAX(latency_ms) AS max_ms
                    FROM agent_audit_events{answer_where}""", params
            ).fetchone()
            reflection_row = conn.execute(
                f"""SELECT COUNT(*) AS n FROM agent_audit_events{answer_where}
                    AND (arguments_json LIKE '%"reflections": 1%' OR arguments_json LIKE '%"reflections":1%')""",
                params
            ).fetchone()

        status_counts = {row["status"]: row["n"] for row in status_rows}
        errors = status_counts.get("error", 0)
        blocked = status_counts.get("guard_blocked", 0)
        denied = status_counts.get("permission_denied", 0)
        return {
            "total": total,
            "window_days": days,
            "failure_rate": round(errors / total, 4),
            "guard_blocked_rate": round(blocked / total, 4),
            "permission_denied_rate": round(denied / total, 4),
            "avg_latency_ms": round(summary["avg_latency"] or 0),
            "max_latency_ms": summary["max_latency"] or 0,
            "distinct_users": summary["users"],
            "distinct_sessions": summary["sessions"],
            "model_fallbacks": fallbacks,
            "answers": answer_row["n"],
            "avg_answer_ms": round(answer_row["avg_ms"] or 0),
            "max_answer_ms": answer_row["max_ms"] or 0,
            "reflection_fixes": reflection_row["n"],
            "status_counts": {"error": errors, "guard_blocked": blocked, "permission_denied": denied},
            "by_status": [{"status": row["status"], "count": row["n"],
                           "ratio": round(row["n"] / total, 4)} for row in status_rows],
            "by_tool": [{"tool_name": row["tool_name"], "count": row["n"], "errors": row["errors"],
                         "guard_blocked": row["blocked"], "avg_latency_ms": round(row["avg_latency"] or 0),
                         "max_latency_ms": row["max_latency"],
                         "failure_rate": round((row["errors"] or 0) / row["n"], 4)} for row in tool_rows],
            "by_day": [{"day": row["day"], "count": row["n"]} for row in day_rows],
            "by_execution_mode": [{"execution_mode": row["execution_mode"] or "离线规则",
                                   "count": row["n"]} for row in mode_rows],
        }

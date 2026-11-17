"""旧导入名称兼容层（LEGACY 入口）。

平台实现已收敛为 `finance_platform/orchestrator.py` 的单一统一编排，
不存在多个独立 Agent 入口，因此本模块不提供任何业务逻辑，只保留两个别名，
避免历史代码 `from finance_platform.multi_agent import Supervisor` 直接报错。

新代码请使用：
    from finance_platform.orchestrator import UnifiedFinancePlatform

智能体（LLM 工具调用链路）请使用：
    from finance_platform.agent import FinanceAgent

本模块不做任何 I/O、不建数据库连接、不注册工具，可安全导入。
"""
from .orchestrator import UnifiedFinancePlatform

#: 旧名称兼容类；行为与 UnifiedFinancePlatform 完全一致，仅为兼容历史 import 而保留。
class Supervisor(UnifiedFinancePlatform):
    """已废弃别名。新代码请直接使用 UnifiedFinancePlatform。"""
    pass


__all__ = ["UnifiedFinancePlatform", "Supervisor"]

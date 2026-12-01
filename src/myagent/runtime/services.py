"""Runtime wiring: one container object that owns every service instance.

Assembled once at startup (see ``myagent.server.app`` / ``myagent.cli``) and
passed around by reference — no globals, so tests can build isolated containers
with fake models and temp directories.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..core.agents.spec import AgentRegistry
from ..core.llm.embeddings import Embedder
from ..core.llm.router import ModelRouter
from ..core.memory import MemoryService, MemoryStore
from ..core.tools.base import ToolRegistry
from ..security.auth import Authenticator
from ..security.permissions import Principal

# 工作区目录名白名单（全库核对六 高-1）：目录名直接来自外部输入——直调工具
# （POST /tools/{name}/invoke 无 session_id）用 "subject-<subject>"，而 subject
# 来自 JWT sub（外部 IdP 签发、平台不校验字符）或 API key 配置。含路径分隔符/
# ".." 的名字可路径别名越权（'x/..' 经 resolve 后恰为沙箱根，read_file 直读
# 他人会话）；含引号/元字符的名字会被字符串替换进监狱引导脚本的 sh -c 双引号
# 里——在 pivot_root 与 capability 降权之前的宿主侧执行任意命令。因此目录名
# 只允许安全字符，不合规的一律落到内容哈希目录（不报错，保持可用性）。
_WORKSPACE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _safe_workspace_name(name: str) -> str:
    if _WORKSPACE_NAME.match(name) and ".." not in name:
        return name
    return "w-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:24]


@dataclass
class AppServices:
    settings: Settings
    router: ModelRouter
    registry: ToolRegistry
    agents: AgentRegistry
    authenticator: Authenticator
    embedder: Embedder | None = None
    memory: MemoryService | None = None
    knowledge: Any | None = None  # KnowledgeService (rag module)
    cache: Any | None = None  # SemanticCache
    guardrail: Any | None = None
    metrics: Any | None = None
    tracer: Any | None = None
    mcp: Any | None = None  # MCPManager
    extra: dict[str, Any] = field(default_factory=dict)

    # ───────────────────────── derived helpers ─────────────────────────
    def workspace_for(self, session_id: str) -> Path:
        """Per-session sandbox directory under the configured sandbox root."""
        root = self.settings.sandbox_dir
        workspace = (root / _safe_workspace_name(session_id)).resolve()
        if root.resolve() not in workspace.parents and workspace != root.resolve():
            workspace = root / "default"
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def principal_for(self, subject: str, roles: list[str] | None = None) -> Principal:
        return Principal.from_roles(subject, roles or ["editor"])

    async def aclose(self) -> None:
        for closer in (
            getattr(self.router, "aclose", None),
            getattr(self.knowledge, "aclose", None),
            getattr(self.mcp, "disconnect_all", None),
            getattr(self.embedder, "aclose", None),
            getattr(self.cache, "aclose", None),
        ):
            if callable(closer):
                result = closer()
                if asyncio.iscoroutine(result):
                    await result
        closer = getattr(self.memory, "aclose", None)
        if callable(closer):
            result = closer()
            if asyncio.iscoroutine(result):
                await result


def build_memory(services_setting: Settings, embedder: Embedder, llm: Any, extract_llm: Any | None = None) -> MemoryService:
    """Wire the memory service from settings (SQLite under data_dir)."""
    cfg = services_setting.memory
    store = MemoryStore(Path(services_setting.data_dir) / "memory.db")
    return MemoryService(
        store,
        embedder,
        llm,
        extract_tier_llm=extract_llm,
        recall_top_k=cfg.recall_top_k,
        recall_threshold=cfg.recall_threshold,
        merge_threshold=cfg.merge_threshold,
        auto_extract=cfg.auto_extract,
        extract_min_importance=cfg.extract_min_importance,
    )


__all__ = ["AppServices", "build_memory"]

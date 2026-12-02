"""Runtime wiring: one container object that owns every service instance.

Assembled once at startup (see ``myagent.server.app`` / ``myagent.cli``) and
passed around by reference — no globals, so tests can build isolated containers
with fake models and temp directories.
"""

from __future__ import annotations

import asyncio
import hashlib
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

# 工作区目录名的路径安全规整（全库核对六 高-1，质量复查改版）：目录名直接来自
# 外部输入——直调工具（POST /tools/{name}/invoke 无 session_id）用 "subject-<subject>"，
# 而 subject 来自 JWT sub（外部 IdP 签发、平台不校验字符）。真正危险的是**路径
# 别名**：'x/..' 经 resolve 后恰为沙箱根（read_file 直读他人会话）、'x/../session_Y'
# 指向他会话目录、前导 '/' 让 pathlib 丢弃根。因此按"路径段"校验：空段、'.'、'..'
# 段、NUL、控制字符、超长（>200 字节）才落哈希目录，其余原样保留——邮箱式
# （alice@example.com）、租户式（tenant/user）等常见 subject 维持升级前的目录布局，
# 已有的直调工作区文件不会因升级而"消失"。
# 注：初版用的是字符白名单，但把合法 subject 一并哈希掉了（兼容回归）；shell 注入面
# 则已在沙箱 bootstrap 侧根除——宿主路径经环境变量传入、不做源码文本替换。
_WORKSPACE_NAME_MAX_BYTES = 200


def _safe_workspace_name(name: str) -> str:
    raw = name.encode("utf-8", "surrogatepass")
    if not name or len(raw) > _WORKSPACE_NAME_MAX_BYTES or any(ch < " " or ch == "\x7f" for ch in name):
        return "w-" + hashlib.sha256(raw).hexdigest()[:24]
    if any(segment in ("", ".", "..") for segment in name.split("/")):
        return "w-" + hashlib.sha256(raw).hexdigest()[:24]
    return name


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

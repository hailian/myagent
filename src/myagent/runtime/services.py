"""Runtime wiring: one container object that owns every service instance.

Assembled once at startup (see ``myagent.server.app`` / ``myagent.cli``) and
passed around by reference — no globals, so tests can build isolated containers
with fake models and temp directories.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Settings
from ..core.agents.spec import AgentRegistry
from ..core.context_engineering import ContextBuilder, LLMSummarizer
from ..core.llm.embeddings import Embedder
from ..core.llm.router import ModelRouter
from ..core.memory import MemoryService, MemoryStore
from ..core.tools.base import ToolRegistry
from ..security.auth import Authenticator
from ..security.permissions import Principal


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
        workspace = (root / session_id).resolve()
        if root.resolve() not in workspace.parents and workspace != root.resolve():
            workspace = root / "default"
        workspace.mkdir(parents=True, exist_ok=True)
        return workspace

    def principal_for(self, subject: str, roles: list[str] | None = None) -> Principal:
        return Principal.from_roles(subject, roles or ["editor"])

    def context_builder(self) -> ContextBuilder:
        cfg = self.settings.context
        summarizer = None
        if self.settings.memory.summarize and self.router is not None:
            summarizer = LLMSummarizer(self.router.llm())
        return ContextBuilder(
            max_input_tokens=cfg.max_input_tokens,
            keep_last=cfg.keep_last,
            tool_result_max_tokens=cfg.tool_result_max_tokens,
            summary_trigger_ratio=cfg.summary_trigger_ratio,
            summarizer=summarizer,
        )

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

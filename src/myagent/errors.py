"""Error hierarchy with stable, machine-readable codes.

Every error that can reach an API client derives from :class:`AppError`; the
global exception handler turns it into ``{"error": {code, message, details}}``.
A few plain exceptions at the bottom are internal control-flow signals (they
never reach a client as errors).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .core.types import ToolCall


class AppError(Exception):
    code = "app_error"
    status_code = 500
    retryable = False

    def __init__(
        self,
        message: str = "",
        *,
        details: Any = None,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message or self.__class__.__name__)
        self.message = message or self.__class__.__name__
        self.details = details
        if status_code is not None:
            self.status_code = status_code

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "retryable": self.retryable,
        }


class NotFoundError(AppError):
    code = "not_found"
    status_code = 404


class AuthenticationError(AppError):
    code = "unauthenticated"
    status_code = 401


class PermissionDeniedError(AppError):
    code = "permission_denied"
    status_code = 403


class InvalidInputError(AppError):
    code = "invalid_input"
    status_code = 422


class ConflictError(AppError):
    code = "conflict"
    status_code = 409


class RateLimitedError(AppError):
    code = "rate_limited"
    status_code = 429
    retryable = True


class BudgetExceededError(AppError):
    code = "budget_exceeded"
    status_code = 402


# ───────────────────────────── LLM ─────────────────────────────
class LLMError(AppError):
    code = "llm_error"
    status_code = 502

    def __init__(
        self,
        message: str = "",
        *,
        provider: str | None = None,
        model: str | None = None,
        retryable: bool | None = None,
        details: Any = None,
    ) -> None:
        super().__init__(message, details=details)
        self.provider = provider
        self.model = model
        if retryable is not None:
            self.retryable = retryable


class LLMTimeoutError(LLMError):
    code = "llm_timeout"
    retryable = True


class LLMRateLimitError(LLMError):
    code = "llm_rate_limited"
    retryable = True


class LLMBudgetExceededError(LLMError):
    """Raised when a run exhausts its token/cost/step budget."""

    code = "llm_budget_exceeded"
    retryable = False
    status_code = 402


class LLMContextLengthError(LLMError):
    """The request exceeded the model's context window; the caller should
    compress harder and retry."""

    code = "llm_context_length_exceeded"
    retryable = True


class LLMUnsupportedParamError(LLMError):
    """The endpoint rejected a request parameter it does not implement."""

    code = "llm_unsupported_param"
    retryable = False


class LLMParseError(LLMError):
    """The model returned something we could not turn into a usable structure."""

    code = "llm_parse_error"
    retryable = True


# ───────────────────────────── Tools ─────────────────────────────
class ToolError(AppError):
    code = "tool_error"
    status_code = 500


class ToolNotFoundError(ToolError):
    code = "tool_not_found"
    status_code = 404


class ToolPermissionDeniedError(ToolError):
    code = "tool_permission_denied"
    status_code = 403


class ToolTimeoutError(ToolError):
    code = "tool_timeout"
    retryable = True


class SandboxIsolationError(ToolError):
    """production 下沙箱隔离不可用且未显式接受降级——启动即拒绝（全库核对七 高-1）。"""

    code = "sandbox_isolation_unavailable"
    status_code = 503


# ───────────────────────────── Agent / workflow ─────────────────────────────
class PlanError(AppError):
    code = "plan_error"
    status_code = 502
    retryable = True


class WorkflowError(AppError):
    code = "workflow_error"
    status_code = 422


class MemoryStoreError(AppError):
    code = "memory_error"


class RetrievalError(AppError):
    code = "retrieval_error"


class InvalidDocumentError(RetrievalError):
    """用户上传的文档无法处理（类型不支持 / 文件损坏 / 无可提取文本 / 解压超限）。

    全库核对七 中-10：第四轮把损坏 DOCX 的裸异常换成 RetrievalError，但它没有声明
    status_code（继承 500）——用户选错文件被记成服务端故障，污染 5xx 告警，客户端也无从
    据状态码提示用户。输入类错误一律 422；缺可选依赖等服务端配置问题仍是 RetrievalError。
    """

    code = "invalid_document"
    status_code = 422


class EmbeddingError(AppError):
    """本地嵌入模型加载/推理失败（如离线环境缺模型权重）。"""

    code = "embedding_error"
    status_code = 503
    retryable = True


class EvalError(AppError):
    code = "eval_error"


# ───────────────────────────── Internal control-flow signals ─────────────────────────────
class RunCancelled(Exception):
    """Cooperative cancellation of a run (client disconnect or explicit cancel)."""


class ApprovalRequired(Exception):
    """A high-risk tool call needs human approval before it can execute."""

    def __init__(self, tool_call: ToolCall, reason: str = "") -> None:
        super().__init__(f"approval required for tool '{tool_call.name}'")
        self.tool_call = tool_call
        self.reason = reason


class GraphInterrupted(Exception):
    """Execution of a workflow graph was suspended (e.g. for approval)."""

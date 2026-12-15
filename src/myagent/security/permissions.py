"""RBAC: roles expand into permissions; checks support ``*`` and prefix wildcards.

Permission strings are ``resource:action[:scope]`` (``session:read``,
``tool:invoke:write``, ``kb:write``). The token ``*`` grants everything and a
trailing ``*`` grants the prefix (``session:*`` ⇒ all session actions).
"""

from __future__ import annotations

import re
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from ..errors import PermissionDeniedError

# 租户标识：短 slug（存储层行过滤的键；kb 名同规，供 auth 与 rag 共用）
TENANT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    # admin 的 "*" 通配一切（agent:run 显式列出只为可读性）
    "admin": frozenset({"*", "agent:run"}),
    "editor": frozenset(
        {
            "agent:run",
            "agent:write",
            # 注意：editor 不持有 session:*——会话是属主私有的，跨属主访问
            # 只留给 admin（can_access_session，审计 P1-4）。editor 仍可创建
            # 并管理自己的会话（各端点按属主校验，无需显式权限）。
            "kb:read",
            "kb:write",
            "memory:*",
            "tool:invoke:safe",
            "tool:invoke:read",
            "tool:invoke:write",
            "tool:invoke:dangerous",
            # 只读 SQL（全库核对三 低-16）：sql_query 声明该权限而 editor 原先没有——
            # 默认角色下 data_analyst 场景的 SQL 腿必被 hide_unauthorized 隐藏/拒绝
            "sql:readonly",
            "mcp:use",
            "eval:run",
            "audit:read",
            "feedback:write",
            "approval:decide",
        }
    ),
    "viewer": frozenset(
        {
            "agent:run",
            "kb:read",
            "tool:invoke:safe",
            "tool:invoke:read",
            "feedback:write",
        }
    ),
}

# Permissions implied by each tool risk level.
RISK_PERMISSIONS: dict[str, str] = {
    "safe": "tool:invoke:safe",
    "read": "tool:invoke:read",
    "write": "tool:invoke:write",
    "dangerous": "tool:invoke:dangerous",
}


class Principal(BaseModel):
    """The authenticated caller: identity + effective grants."""

    subject: str = "anonymous"
    roles: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset()  # explicit grants beyond the roles
    key_name: str | None = None
    auth_method: str = "none"  # none | api_key | jwt
    # 检索层租户（多租户隔离）：只来自已认证身份（API Key 配置 / JWT tenant claim），
    # 绝不从请求体或工具参数读取；None = 未配置租户 → 归默认租户（零配置部署不变）
    tenant: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")
    issued_at: float = Field(default_factory=time.time)
    expires_at: float | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_admin(self) -> bool:
        return "*" in self.effective_permissions

    @property
    def effective_permissions(self) -> frozenset[str]:
        granted: set[str] = set(self.permissions)
        for role in self.roles:
            granted |= ROLE_PERMISSIONS.get(role, frozenset())
        return frozenset(granted)

    @classmethod
    def from_roles(cls, subject: str, roles: list[str] | None = None, **kwargs: Any) -> Principal:
        return cls(subject=subject, roles=frozenset(roles or []), **kwargs)

    @classmethod
    def admin(cls, subject: str = "system") -> Principal:
        return cls(subject=subject, roles=frozenset({"admin"}))

    def public(self) -> dict[str, Any]:
        return {
            "subject": self.subject,
            "roles": sorted(self.roles),
            "permissions": sorted(self.permissions),
            "auth_method": self.auth_method,
            "tenant": self.tenant,
        }


@dataclass(frozen=True)
class KbScope:
    """检索作用域：租户边界 + 可见知识库集合（存储层过滤的唯一依据）。

    ``tenant=""`` 为默认租户（零配置部署的全部数据）；``all_tenants`` 仅 admin
    （``*`` 通配，与会话属主规则同口径）；``kbs`` 为平台注入的代理绑定——模型
    只能在其中收窄，不能借此扩权。
    """

    tenant: str = ""
    all_tenants: bool = False
    kbs: tuple[str, ...] = ()


def kb_scope(principal: Principal | None, *, kbs: Sequence[str] | None = None) -> KbScope:
    """检索作用域唯一解析点：租户只取自已认证 principal，绝不取自调用方输入。

    ``principal=None``（进程内可信调用）→ 默认租户——租户数据不可达，但维持
    "服务层不重复认证" 的既有契约。admin → 跨租户（all_tenants）。
    """
    binding = tuple(kbs or ())
    if principal is None:
        return KbScope(tenant="", kbs=binding)
    if principal.is_admin:
        return KbScope(tenant=principal.tenant or "", all_tenants=True, kbs=binding)
    return KbScope(tenant=principal.tenant or "", kbs=binding)


def kb_acl_allows(principal: Principal | None, *, owner: str | None, granted: Sequence[str] = ()) -> bool:
    """知识库级 ACL 唯一判定点（租户隔离之上的属主 + 授权名单）。

    判定顺序：admin 恒可见（跨租户检索作用域同口径）；属主可见；授权名单命中。
    ``owner=None``（无属主记录，老数据/未启用 ACL 的 KB）→ 回退租户共享语义
    （黄金法则：零配置行为不变，ACL 是收窄不是扩权）。
    """
    if principal is None:
        return True  # 进程内可信调用：维持服务层不重复认证契约
    if principal.is_admin:
        return True
    if owner is None:
        return True  # 无属主记录 = 未启用 ACL → 租户共享语义（零配置兼容）
    if principal.subject == owner:
        return True
    return principal.subject in set(granted)


def has_permission(principal: Principal | None, required: str | None) -> bool:
    if not required:
        return True
    if principal is None:
        return False
    if required in principal.effective_permissions:
        return True
    return any(grant.endswith("*") and required.startswith(grant[:-1]) for grant in principal.effective_permissions)


def require(principal: Principal | None, *required: str, resource: str | None = None) -> None:
    """Raise :class:`PermissionDeniedError` unless every permission is granted."""
    missing = [perm for perm in required if not has_permission(principal, perm)]
    if missing:
        subject = principal.subject if principal else "anonymous"
        raise PermissionDeniedError(
            f"subject '{subject}' lacks required permission: {', '.join(missing)}",
            details={"missing": missing, "resource": resource, "subject": subject},
        )


def can_access_session(principal: Principal | None, owner_subject: str) -> bool:
    """Sessions are private to their owner; only admin crosses owner boundaries
    via the ``*`` wildcard（审计 P1-4：原实现放行了持有 ``session:*`` 的 editor，
    使 editor 可读/删他人会话并审批他人 run）。"""
    if principal is None:
        return False
    return principal.subject == owner_subject or principal.is_admin

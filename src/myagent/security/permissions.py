"""RBAC: roles expand into permissions; checks support ``*`` and prefix wildcards.

Permission strings are ``resource:action[:scope]`` (``session:read``,
``tool:invoke:write``, ``kb:write``). The token ``*`` grants everything and a
trailing ``*`` grants the prefix (``session:*`` ⇒ all session actions).
"""

from __future__ import annotations

import time
from typing import Any

from pydantic import BaseModel, Field

from ..errors import PermissionDeniedError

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
        }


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

"""Authentication: static API keys (``X-API-Key``) and optional HS/RS JWTs."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import jwt

from ..config import AuthSettings
from ..errors import AuthenticationError
from .permissions import ROLE_PERMISSIONS, TENANT_RE, Principal


class Authenticator:
    def __init__(self, settings: AuthSettings) -> None:
        self.settings = settings

    @property
    def enabled(self) -> bool:
        return self.settings.enabled

    def _by_key(self, token: str) -> Principal | None:
        # Compare digests so timing does not leak the matching prefix, and so the
        # configured secrets never sit in a comparison loop in plain form.
        token_digest = hashlib.sha256(token.encode()).digest()
        for name, spec in self.settings.api_keys.items():
            if hmac.compare_digest(token_digest, hashlib.sha256(spec.key.encode()).digest()):
                return Principal(
                    subject=spec.subject,
                    roles=frozenset(spec.roles),
                    permissions=frozenset(spec.permissions),
                    key_name=name,
                    auth_method="api_key",
                    tenant=spec.tenant,
                )
        return None

    def _by_jwt(self, token: str) -> Principal | None:
        if not self.settings.jwt_secret:
            return None
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                self.settings.jwt_secret,
                algorithms=[self.settings.jwt_algorithm],
                options={"require": ["exp", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthenticationError(f"invalid bearer token: {exc.__class__.__name__}") from exc
        roles_value = claims.get("roles") or []
        perms_value = claims.get("permissions") or []
        # claims 类型加固（全库核对六 低项）：roles/permissions 非字符串集合时原先
        # frozenset(...) 抛裸 TypeError → 500；字符串角色收敛为单元素列表。
        if isinstance(roles_value, str):
            roles_value = [roles_value]
        if isinstance(perms_value, str):
            perms_value = [perms_value]
        try:
            role_names = frozenset(str(item) for item in roles_value)
            perm_names = frozenset(str(item) for item in perms_value)
        except TypeError as exc:
            raise AuthenticationError("invalid bearer token: roles/permissions must be collections of strings") from exc
        subject = str(claims["sub"])
        if len(subject) > 128:
            # sessions.subject 列 String(128)（全库核对七 低项）：超长 sub 的 token 在
            # SQLite 上畅通、PG 上建会话即 500——认证期拒绝而不是把它放进来炸存储
            raise AuthenticationError("bearer token subject exceeds 128 characters")
        # 租户 claim（多租户检索隔离）：可选；非字符串或不合法 slug 拒绝令牌——
        # 租户是存储层过滤的键，放进来的脏值比拒绝整个请求危险
        tenant_value = claims.get("tenant")
        if tenant_value is not None:
            if not isinstance(tenant_value, str):
                raise AuthenticationError("invalid bearer token: tenant claim must be a string")
            tenant_value = tenant_value.strip()
            if tenant_value and not TENANT_RE.fullmatch(tenant_value):
                raise AuthenticationError("invalid bearer token: tenant claim must match [A-Za-z0-9_.-]{1,64}")
        known_roles = [role for role in role_names if role in ROLE_PERMISSIONS]
        return Principal(
            subject=subject,
            roles=frozenset(known_roles),
            permissions=perm_names,
            auth_method="jwt",
            expires_at=claims.get("exp"),
            tenant=tenant_value or None,
        )

    def authenticate(self, headers: Any) -> Principal:
        """Resolve the caller from request headers (a case-insensitive mapping)."""

        def header(name: str) -> str:
            try:
                return str(headers.get(name) or "").strip()
            except AttributeError:  # pragma: no cover - callers always pass Starlette headers
                return ""

        if not self.settings.enabled:
            # Auth disabled (local development): act as a privileged editor, not admin.
            return Principal(subject="anonymous", roles=frozenset({"editor"}), auth_method="none")
        api_key = header("x-api-key")
        if api_key:
            principal = self._by_key(api_key)
            if principal is None:
                raise AuthenticationError("unknown API key")
            return principal
        bearer = header("authorization")
        if bearer.lower().startswith("bearer "):
            principal = self._by_jwt(bearer[7:].strip())
            if principal is None:
                raise AuthenticationError("bearer tokens are not accepted (JWT auth is not configured)")
            return principal
        raise AuthenticationError("missing credentials: send 'X-API-Key' or 'Authorization: Bearer <jwt>'")

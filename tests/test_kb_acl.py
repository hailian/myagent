"""知识库级 ACL（list.md 面试缺口 #8）：属主 + 授权名单（租户隔离之上的收窄）。

判定口径（security.permissions.kb_acl_allows）：admin 恒可见 → 属主可见 →
授权名单命中 → owner=None（未启用 ACL 的 KB）回退租户共享。零配置兼容：
acl=None 时行为与旧版逐字节一致。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from myagent.rag.kb_acl import KbAclStore
from myagent.rag.service import KnowledgeService
from myagent.rag.store import VectorStore
from myagent.security.permissions import Principal, kb_acl_allows
from tests.fake_embedder import FakeEmbedder

# ───────────────────────── kb_acl_allows 纯函数 ─────────────────────────


def test_kb_acl_allows_admin_always_visible():
    assert kb_acl_allows(Principal.admin(), owner="alice", granted=[]) is True


def test_kb_acl_allows_owner():
    alice = Principal.from_roles("alice", ["editor"])
    assert kb_acl_allows(alice, owner="alice", granted=[]) is True
    bob = Principal.from_roles("bob", ["editor"])
    assert kb_acl_allows(bob, owner="alice", granted=[]) is False


def test_kb_acl_allows_granted_list():
    bob = Principal.from_roles("bob", ["editor"])
    assert kb_acl_allows(bob, owner="alice", granted=["bob", "carol"]) is True
    dave = Principal.from_roles("dave", ["editor"])
    assert kb_acl_allows(dave, owner="alice", granted=["bob"]) is False


def test_kb_acl_allows_no_owner_falls_back_to_tenant_shared():
    """owner=None（未启用 ACL 的 KB）→ 回退租户共享语义，不因启用 ACL 而误拦。"""
    bob = Principal.from_roles("bob", ["editor"])
    assert kb_acl_allows(bob, owner=None, granted=[]) is True


def test_kb_acl_allows_unauthenticated_trusted():
    """进程内可信调用（principal=None）维持服务层不重复认证契约。"""
    assert kb_acl_allows(None, owner="alice", granted=[]) is True


# ───────────────────────── KbAclStore ─────────────────────────


def test_register_owner_idempotent(tmp_path: Path):
    """首次入库者成为属主；第二次入库不换主（INSERT OR IGNORE）。"""
    store = KbAclStore(tmp_path / "acl.db")
    store.register_owner("kb1", "t1", "alice")
    store.register_owner("kb1", "t1", "bob")  # 第二次入库不得改写属主
    acl = store.get("kb1", "t1")
    assert acl == {"owner": "alice", "granted": []}


def test_grant_revoke_roundtrip(tmp_path: Path):
    store = KbAclStore(tmp_path / "acl.db")
    store.register_owner("kb1", "t1", "alice")
    store.grant("kb1", "t1", "bob")
    store.grant("kb1", "t1", "carol")
    acl = store.get("kb1", "t1")
    assert acl == {"owner": "alice", "granted": ["bob", "carol"]}
    store.revoke("kb1", "t1", "bob")
    acl = store.get("kb1", "t1")
    assert acl == {"owner": "alice", "granted": ["carol"]}


def test_grant_before_owner_record_creates_empty(tmp_path: Path):
    """对无记录 KB 授权：登记空 ACL（属主仍 None——写入侧由 register_owner 收口）。"""
    store = KbAclStore(tmp_path / "acl.db")
    acl = store.grant("kb_new", "t1", "bob")
    assert acl == {"owner": None, "granted": ["bob"]}


def test_acl_isolated_by_tenant(tmp_path: Path):
    """ACL 键是 (kb, tenant)：同 KB 名分属两租户各自独立。"""
    store = KbAclStore(tmp_path / "acl.db")
    store.register_owner("kb1", "t1", "alice")
    store.register_owner("kb1", "t2", "bob")
    assert store.get("kb1", "t1") == {"owner": "alice", "granted": []}
    assert store.get("kb1", "t2") == {"owner": "bob", "granted": []}


# ───────────────────────── 服务层端到端 ─────────────────────────


def _svc(tmp_path: Path, acl=None) -> KnowledgeService:
    return KnowledgeService(VectorStore(tmp_path / f"kb-{id(acl)}.db"), FakeEmbedder(64), acl=acl)


async def test_acl_enabled_owner_and_granted_can_search(tmp_path: Path):
    """启用 ACL：属主可检索自己的 KB；授权名单成员可检索；非属主非名单被拒。"""
    acl = KbAclStore(tmp_path / "acl.db")
    svc = _svc(tmp_path, acl)
    alice = Principal.from_roles("alice", ["editor"])
    bob = Principal.from_roles("bob", ["editor"])
    carol = Principal.from_roles("carol", ["editor"])

    # alice 入库 → 成为属主
    await svc.ingest_text("退货政策：7 天无理由。", title="退货", kb="policy", principal=alice)
    assert acl.get("policy", "")["owner"] == "alice"

    # alice 检索（属主）
    hits = await svc.search("退货", principal=alice)
    assert hits and any("7 天" in h.text for h in hits)

    # bob 被拒（fail-closed：显式 kb 抛权限错误，不是"检索为空"）
    from myagent.errors import PermissionDeniedError

    with pytest.raises(PermissionDeniedError):
        await svc.search("退货", kb="policy", principal=bob)

    # 授权 bob 后可检索
    acl.grant("policy", "", "bob")
    hits = await svc.search("退货", kb="policy", principal=bob)
    assert hits and any("7 天" in h.text for h in hits)

    # carol 仍被拒
    with pytest.raises(PermissionDeniedError):
        await svc.search("退货", kb="policy", principal=carol)


async def test_acl_enabled_merged_view_excludes_invisible_kb(tmp_path: Path):
    """kb=None 的合并视图按 ACL 收敛：不可见 KB 的内容不泄露（fail-closed）。"""
    acl = KbAclStore(tmp_path / "acl.db")
    svc = _svc(tmp_path, acl)
    alice = Principal.from_roles("alice", ["editor"])
    bob = Principal.from_roles("bob", ["editor"])
    await svc.ingest_text("机密：内部薪酬表。", title="薪酬", kb="hr_secret", principal=alice)
    await svc.ingest_text("公开：办公指南。", title="指南", kb="public", principal=alice)
    acl.grant("public", "", "bob")  # bob 只被授权 public

    # bob 的合并视图只有 public（hr_secret 不在候选，机密内容不泄露）
    hits = await svc.search("指南", principal=bob)
    assert hits and any("指南" in h.text for h in hits)
    assert all("薪酬" not in h.text for h in hits)

    # bob 显式查 hr_secret 被拒（fail-closed：抛权限错误而非空结果）
    from myagent.errors import PermissionDeniedError

    with pytest.raises(PermissionDeniedError):
        await svc.search("薪酬", kb="hr_secret", principal=bob)

    # alice（属主）两库都可见
    hits = await svc.search("薪酬", principal=alice)
    assert hits and any("薪酬" in h.text for h in hits)


async def test_acl_enabled_bound_kbs_are_still_filtered(tmp_path: Path):
    """回归：代理绑定只能收窄候选，不能绕过 ACL——同一用户显式 kb 被拒，
    经绑定的 kb=None 路径也不得命中无权 KB 的内容。"""
    from myagent.errors import PermissionDeniedError

    acl = KbAclStore(tmp_path / "acl.db")
    svc = _svc(tmp_path, acl)
    alice = Principal.from_roles("alice", ["editor"])
    bob = Principal.from_roles("bob", ["editor"])
    await svc.ingest_text("机密：内部薪酬表。", title="薪酬", kb="hr_secret", principal=alice)

    # 显式 kb：无权限被拒（既有行为）
    with pytest.raises(PermissionDeniedError):
        await svc.search("薪酬", kb="hr_secret", principal=bob)

    # 绑定路径：旧实现直接返回绑定列表不过 ACL → 机密内容泄露
    hits = await svc.search("薪酬", kbs=["hr_secret"], principal=bob)
    assert not hits or all("薪酬" not in h.text for h in hits)


async def test_acl_disabled_keeps_tenant_shared_semantics(tmp_path: Path):
    """acl=None（默认）：租户内共享语义不变——bob 可检索 alice 建的 KB。"""
    svc = _svc(tmp_path, acl=None)
    alice = Principal.from_roles("alice", ["editor"])
    bob = Principal.from_roles("bob", ["editor"])
    await svc.ingest_text("退货政策：7 天无理由。", title="退货", kb="policy", principal=alice)
    hits = await svc.search("退货", kb="policy", principal=bob)
    assert hits and any("7 天" in h.text for h in hits)


async def test_admin_sees_all_kbs_with_acl_enabled(tmp_path: Path):
    """admin 跨 KB 可见（all_tenants 同口径）。"""
    acl = KbAclStore(tmp_path / "acl.db")
    svc = _svc(tmp_path, acl)
    alice = Principal.from_roles("alice", ["editor"])
    admin = Principal.admin("sys")
    await svc.ingest_text("机密内容。", title="密", kb="secret_kb", principal=alice)
    hits = await svc.search("机密", kb="secret_kb", principal=admin)
    assert hits and any("机密" in h.text for h in hits)

"""知识库级 ACL 存储（list.md 面试缺口 #8）：属主 + 授权名单。

独立于向量库（SQLite/Qdrant 双后端共用同一份元数据）：按 (tenant, kb) 存
owner（首次入库者，幂等）与 granted（按 subject 的逗号分隔名单）。判定走
``security.permissions.kb_acl_allows``——ACL 只在 tenant 隔离之上收窄，绝不扩权。

零配置兼容：未启用（未传 store）时所有 KB 回退租户共享语义，行为与旧版一致。
"""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any


class KbAclStore:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._lock = threading.Lock()
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS kb_acls (
                kb TEXT NOT NULL,
                tenant TEXT NOT NULL DEFAULT '',
                owner TEXT NOT NULL DEFAULT '',
                granted TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (kb, tenant)
            );
            """
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def register_owner(self, kb: str, tenant: str, subject: str) -> None:
        """首次入库者成为属主——INSERT OR IGNORE：已属主的 KB 不被第二次写入改写。"""
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO kb_acls (kb, tenant, owner) VALUES (?, ?, ?)",
                (kb, tenant, subject),
            )
            self._conn.commit()

    def get(self, kb: str, tenant: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT owner, granted FROM kb_acls WHERE kb = ? AND tenant = ?", (kb, tenant)).fetchone()
        if row is None:
            return None
        owner, granted = row
        return {"owner": owner or None, "granted": [s for s in granted.split(",") if s]}

    def grant(self, kb: str, tenant: str, subject: str) -> dict[str, Any]:
        """授权（属主或 admin 操作）：幂等加名单，返回最新 ACL。

        无记录时创建空 ACL 行（属主仍 None——属主由入库侧 register_owner 收口）。
        """
        with self._lock:
            current = self._conn.execute(
                "SELECT owner, granted FROM kb_acls WHERE kb = ? AND tenant = ?", (kb, tenant)
            ).fetchone()
            if current is None:
                self._conn.execute("INSERT INTO kb_acls (kb, tenant, owner, granted) VALUES (?, ?, '', ?)", (kb, tenant, subject))
                self._conn.commit()
                return {"owner": None, "granted": [subject]}
            owner, granted = current
            names = {s for s in granted.split(",") if s}
            names.add(subject)
            self._conn.execute(
                "UPDATE kb_acls SET granted = ? WHERE kb = ? AND tenant = ?",
                (",".join(sorted(names)), kb, tenant),
            )
            self._conn.commit()
        return {"owner": owner or None, "granted": sorted(names)}

    def revoke(self, kb: str, tenant: str, subject: str) -> dict[str, Any]:
        """撤销授权（属主或 admin）。"""
        with self._lock:
            current = self._conn.execute(
                "SELECT owner, granted FROM kb_acls WHERE kb = ? AND tenant = ?", (kb, tenant)
            ).fetchone()
            if current is None:
                return {"owner": None, "granted": []}
            owner, granted = current
            names = {s for s in granted.split(",") if s} - {subject}
            self._conn.execute(
                "UPDATE kb_acls SET granted = ? WHERE kb = ? AND tenant = ?",
                (",".join(sorted(names)), kb, tenant),
            )
            self._conn.commit()
        return {"owner": owner or None, "granted": sorted(names)}

    def visible_kbs(
        self,
        kbs: list[str],
        tenant: str,
        *,
        subject: str,
        is_admin: bool,
        owner_of: dict[str, str],
    ) -> list[str]:
        """按 ACL 过滤候选 KB 列表（可见性判定单点）。admin 全可见；属主/授权命中可见；
        无 ACL 记录（enable 前老数据）回退租户共享——全部可见。"""
        if is_admin:
            return list(kbs)
        out = []
        for kb in kbs:
            acl = self.get(kb, tenant)
            if acl is None:
                out.append(kb)  # 未启用 ACL 的 KB：租户共享语义（零配置兼容）
                continue
            if acl["owner"] == subject or subject in acl["granted"]:
                out.append(kb)
        return out

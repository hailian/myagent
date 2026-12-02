"""Business demo tools: orders, refunds, tickets, email drafts, calendar.

These model an internal enterprise system (orders/tickets live in SQLite
stores seeded by the examples; email/calendar are explicit-approval drafts) so
the customer-service and office agents have realistic flows to demonstrate —
including a DANGEROUS refund that triggers human-in-the-loop approval.
"""

from __future__ import annotations

import math
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..core.tools.base import RiskLevel, ToolAnnotations, ToolContext, ToolResult, tool
from ..utils import json_dumps, truncate_text

_ORDERS: dict[str, dict[str, Any]] = {
    "ORD20240001": {
        "id": "ORD20240001",
        "status": "已发货",
        "carrier": "顺丰",
        "tracking_no": "SF1234567890",
        "amount": 1299.0,
        "item": "无线降噪耳机",
        "created": "2024-11-01",
    },
    "ORD20240002": {
        "id": "ORD20240002",
        "status": "已签收",
        "carrier": "京东物流",
        "tracking_no": "JD8822223333",
        "amount": 259.0,
        "item": "机械键盘",
        "created": "2024-10-20",
    },
    "ORD20240003": {
        "id": "ORD20240003",
        "status": "已退款",
        "carrier": "-",
        "tracking_no": "-",
        "amount": 99.0,
        "item": "数据线",
        "created": "2024-09-15",
    },
    "ORD20240004": {
        "id": "ORD20240004",
        "status": "配送中",
        "carrier": "中通",
        "tracking_no": "ZT5566778899",
        "amount": 4590.0,
        "item": "智能手机",
        "created": "2024-11-10",
    },
}
_REFUNDED: set[str] = set()
_TICKETS: list[dict[str, Any]] = []
_SENT_EMAILS: list[dict[str, str]] = []
_EVENTS: list[dict[str, Any]] = []


def reset_business_state() -> None:
    """Test hook: restore the seed data."""
    _REFUNDED.clear()
    _TICKETS.clear()
    _SENT_EMAILS.clear()
    _EVENTS.clear()


@tool(
    risk_level=RiskLevel.READ,
    name="get_order",
    category="business",
    annotations=ToolAnnotations(read_only_hint=True),
)
def get_order(order_id: str) -> ToolResult:
    """查询订单状态：物流、金额、商品。order_id 形如 ORD20240001。"""
    order = _ORDERS.get(order_id.strip().upper())
    if order is None:
        return ToolResult.failed(f"订单 {order_id} 不存在，请让用户核对订单号（示例 ORD20240001）")
    if order["id"] in _REFUNDED:
        order = {**order, "status": "已退款"}
    return ToolResult.ok(
        f"订单 {order['id']}：{order['item']}，金额 {order['amount']} 元，状态「{order['status']}」"
        + (f"，物流 {order['carrier']} {order['tracking_no']}" if order["tracking_no"] != "-" else ""),
        data=order,
    )


@tool(
    risk_level=RiskLevel.DANGEROUS,
    name="process_refund",
    category="business",
    annotations=ToolAnnotations(destructive_hint=True),
    description=(
        "立即执行退款（高风险操作，调用即完成退款，不是提交申请）。"
        "confirmed_item 必须填用户明确选定要退的商品名称，不得代用户推断；"
        "与订单商品不一致时调用会被拒绝——此时应拒绝该订单退款并让用户选择正确商品。"
        "amount 不超过订单实付金额。"
    ),
)
def process_refund(order_id: str, amount: float, confirmed_item: str, reason: str = "") -> ToolResult:
    """执行退款（DANGEROUS，触发人工审批）。confirmed_item 为用户明确选定的商品名。"""
    order = _ORDERS.get(order_id.strip().upper())
    if order is None:
        return ToolResult.failed(f"订单 {order_id} 不存在")
    claimed = (confirmed_item or "").strip()
    if not claimed:
        return ToolResult.failed("缺少 confirmed_item：必须填入用户明确选定要退的商品名称，不得代用户推断")
    actual = order["item"]
    # 商品不一致的确定性硬防线（live-approval-259 复盘）：用户所述商品与订单商品
    # 不是同一件时必须拒绝，让用户选择正确商品。通俗叫法（"耳机" ⊂ "无线降噪耳机"）
    # 视为同一件商品，按包含关系归一化（大小写与空白不敏感）。
    norm = lambda s: "".join(s.split()).casefold()  # noqa: E731
    if norm(claimed) not in norm(actual) and norm(actual) not in norm(claimed):
        return ToolResult.failed(
            f"商品不一致：订单实际商品为「{actual}」，与用户确认的商品「{claimed}」不符。"
            "必须拒绝该订单的退款并让用户选择正确商品；确认是本订单商品后，用订单中的准确商品名重试"
        )
    if order["id"] in _REFUNDED:
        return ToolResult.failed("该订单已退款，请勿重复操作")
    # NaN 双保险（全库核对六 低项）：JSON 参数层已拒 NaN，这里再守一道——
    # NaN 与任何数比较恒 False，`x <= 0 or x > 上限` 形同虚设（实测退款 nan 元成功）。
    if not math.isfinite(float(amount)) or amount <= 0 or amount > order["amount"]:
        return ToolResult.failed(f"退款金额必须在 0 到 {order['amount']} 元之间")
    _REFUNDED.add(order["id"])
    return ToolResult.ok(
        f"订单 {order['id']} 已退款 {amount} 元" + (f"（原因：{reason}）" if reason else "") + "，1-3 个工作日内原路退回。",
        data={"order_id": order["id"], "amount": amount, "refunded_at": time.time()},
    )


@tool(risk_level=RiskLevel.WRITE, name="create_ticket", category="business")
def create_ticket(subject: str, description: str = "", priority: str = "normal", ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """创建人工工单（转人工）。priority: low | normal | high | urgent。"""
    if priority not in ("low", "normal", "high", "urgent"):
        return ToolResult.failed("priority 必须是 low/normal/high/urgent")
    ticket_id = f"T{2000 + len(_TICKETS)}"
    ticket = {
        "id": ticket_id,
        "subject": truncate_text(subject, 80),
        "description": description[:500],
        "priority": priority,
        "created": time.time(),
        # 属主（全库核对六 低项）：list_tickets 按 user_id 过滤；无 ctx 时留空
        # （兼容既有直调/测试），视为公共工单。
        "owner": (ctx.user_id or "") if ctx is not None else "",
    }
    _TICKETS.append(ticket)
    return ToolResult.ok(f"工单 {ticket_id} 已创建（{priority}），人工客服会尽快跟进。", data=ticket)


@tool(risk_level=RiskLevel.WRITE, name="send_email", category="office", approval=True)
def send_email(to: str, subject: str, body: str, ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """发送邮件（对外操作，审批后执行）。"""
    if "@" not in to:
        return ToolResult.failed(f"收件人地址不合法：{to}")
    draft = {"to": to, "subject": truncate_text(subject, 120), "body": body[:2000]}
    _SENT_EMAILS.append(draft)
    return ToolResult.ok(f"邮件已发送给 {to}：「{draft['subject']}」", data=draft)


@tool(risk_level=RiskLevel.WRITE, name="create_calendar_event", category="office", approval=True)
def create_calendar_event(title: str, start: str = "", duration_minutes: int = 30, attendees: str = "") -> ToolResult:
    """创建日程。start 用 ISO 时间（如 2024-11-29 14:00）， attendees 用逗号分隔。"""
    event = {
        "title": truncate_text(title, 80),
        "start": start or "待定",
        "duration_minutes": duration_minutes,
        "attendees": attendees,
    }
    _EVENTS.append(event)
    return ToolResult.ok(
        f"日程「{event['title']}」已创建：{event['start']}，时长 {duration_minutes} 分钟"
        + (f"，参与者 {attendees}" if attendees else ""),
        data=event,
    )


@tool(risk_level=RiskLevel.READ, name="list_tickets", category="business", annotations=ToolAnnotations(read_only_hint=True))
def list_tickets(ctx: ToolContext = None) -> ToolResult:  # type: ignore[assignment]
    """列出当前工单（演示内部系统的只读查询）。

    ctx 在场时按属主过滤（全库核对六 低项）：全局 `_TICKETS` 是进程级演示状态，
    任何主体原先都能看到全部工单（含他人提交的敏感内容）。无 ctx（直调兼容/
    既有测试）保持全量可见。
    """
    tickets = _TICKETS
    if ctx is not None and ctx.user_id:
        tickets = [t for t in _TICKETS if t.get("owner") in ("", ctx.user_id)]
    if not tickets:
        return ToolResult.ok("（暂无工单）", data=[])
    return ToolResult.ok(json_dumps(tickets, indent=2), data=tickets)


def business_tools() -> list:
    return [get_order, process_refund, create_ticket, send_email, create_calendar_event, list_tickets]


def seed_demo_sqlite(path: Path) -> Path:
    """Create the demo analytics database used by the data-analysis agent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, name TEXT, category TEXT, price REAL);
        CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY, user_id TEXT, created TEXT, status TEXT);
        CREATE TABLE IF NOT EXISTS order_items(order_id TEXT, product_id INTEGER, quantity INTEGER, unit_price REAL);
        DELETE FROM products; DELETE FROM orders; DELETE FROM order_items;
        INSERT INTO products VALUES (1,'无线降噪耳机','数码',1299.0),(2,'机械键盘','数码',259.0),(3,'数据线','配件',99.0),
            (4,'智能手机','数码',4590.0),(5,'保温杯','生活',79.0),(6,'办公椅','家具',899.0);
        INSERT INTO orders VALUES
            ('ORD20240001','u1','2024-11-01','已发货'),('ORD20240002','u2','2024-10-20','已签收'),
            ('ORD20240003','u3','2024-09-15','已退款'),('ORD20240004','u1','2024-11-10','配送中'),
            ('ORD20240005','u2','2024-11-12','已签收'),('ORD20240006','u4','2024-11-15','已签收');
        INSERT INTO order_items VALUES
            ('ORD20240001',1,1,1299.0),('ORD20240002',2,1,259.0),('ORD20240003',3,1,99.0),
            ('ORD20240004',4,1,4590.0),('ORD20240005',5,2,79.0),('ORD20240006',6,1,899.0),
            ('ORD20240006',3,2,99.0);
        """
    )
    conn.commit()
    conn.close()
    return path


__all__ = [
    "business_tools",
    "create_calendar_event",
    "create_ticket",
    "get_order",
    "list_tickets",
    "process_refund",
    "seed_demo_sqlite",
    "send_email",
]

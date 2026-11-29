"""业务工具直测：订单/退款/工单/邮件/日程/演示库（此前仅靠 API 链路间接覆盖）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from myagent.tools import business
from tests.test_tools import _ctx  # 复用 registry 测试的 ctx 构造（业务工具不依赖 services）

EXPECTED_TOOLS = {"get_order", "process_refund", "create_ticket", "send_email", "create_calendar_event", "list_tickets"}


@pytest.fixture(autouse=True)
def _clean_business_state():
    """每个用例前后都还原模块级演示状态，避免用例间串扰。"""
    business.reset_business_state()
    yield
    business.reset_business_state()


def test_business_tools_registry_names():
    assert {t.name for t in business.business_tools()} == EXPECTED_TOOLS


async def test_get_order_hits_and_misses(settings):
    ctx = _ctx(settings)
    hit = await business.get_order.run({"order_id": " ord20240001 "}, ctx)  # 大小写与空白归一
    assert hit.success and "无线降噪耳机" in hit.output and "顺丰" in hit.output and hit.data["status"] == "已发货"
    # 无物流的纯退款单不拼接物流段
    refunded_seed = await business.get_order.run({"order_id": "ORD20240003"}, ctx)
    assert "物流" not in refunded_seed.output and refunded_seed.data["status"] == "已退款"
    miss = await business.get_order.run({"order_id": "ORD-404"}, ctx)
    assert miss.success is False and "ORD-404" in miss.output and "不存在" in miss.output


async def test_refund_lifecycle_and_guards(settings):
    ctx = _ctx(settings)
    ok = await business.process_refund.run({"order_id": "ORD20240002", "amount": 259.0, "reason": "质量问题"}, ctx)
    assert ok.success and "259.0" in ok.output and "质量问题" in ok.output and ok.data["order_id"] == "ORD20240002"
    # 退款后查询显示已退款
    order = await business.get_order.run({"order_id": "ORD20240002"}, ctx)
    assert order.data["status"] == "已退款"
    for arguments, message in (
        ({"order_id": "ORD-404", "amount": 1.0}, "不存在"),
        ({"order_id": "ORD20240002", "amount": 1.0}, "已退款"),  # 重复退款
        ({"order_id": "ORD20240001", "amount": 0}, "0 到"),  # 非法金额
        ({"order_id": "ORD20240001", "amount": 99999.0}, "0 到"),  # 超过实付
    ):
        result = await business.process_refund.run(arguments, ctx)
        assert result.success is False and message in result.output, arguments


async def test_ticket_create_list_and_validation(settings):
    ctx = _ctx(settings)
    empty = await business.list_tickets.run({}, ctx)
    assert empty.success and "暂无工单" in empty.output and empty.data == []
    bad = await business.create_ticket.run({"subject": "s", "priority": "asap"}, ctx)
    assert bad.success is False and "low/normal/high/urgent" in bad.output
    created = await business.create_ticket.run({"subject": "x" * 100, "description": "d" * 600, "priority": "high"}, ctx)
    assert created.success and created.data["id"] == "T2000"
    # truncate_text 保留首尾并插入省略标记（输出比 max_chars 略长是预期）
    assert "...[truncated" in created.data["subject"] and len(created.data["description"]) == 500  # 截断生效
    listed = await business.list_tickets.run({}, ctx)
    assert listed.data and listed.data[0]["priority"] == "high"


async def test_send_email_validates_address(settings):
    ctx = _ctx(settings)
    bad = await business.send_email.run({"to": "not-an-email", "subject": "s", "body": "b"}, ctx)
    assert bad.success is False and "收件人地址不合法" in bad.output
    ok = await business.send_email.run({"to": "a@b.com", "subject": "x" * 200, "body": "正文"}, ctx)
    assert ok.success and ok.data["to"] == "a@b.com" and "...[truncated" in ok.data["subject"]


async def test_create_calendar_event(settings):
    ctx = _ctx(settings)
    ok = await business.create_calendar_event.run(
        {"title": "评审会", "start": "2026-12-01 14:00", "duration_minutes": 60, "attendees": "a@b.com,c@d.com"}, ctx
    )
    assert ok.success and "60 分钟" in ok.output and "a@b.com" in ok.output and ok.data["start"] == "2026-12-01 14:00"
    minimal = await business.create_calendar_event.run({"title": "待定日程"}, ctx)
    assert minimal.data["start"] == "待定" and minimal.data["duration_minutes"] == 30


def test_reset_business_state_restores_seed(settings):
    business._TICKETS.append({"id": "T9999"})  # noqa: SLF001 - 直测 reset 钩子
    business.reset_business_state()
    assert business._TICKETS == [] and not business._REFUNDED  # noqa: SLF001


def test_seed_demo_sqlite_roundtrip(tmp_path: Path):
    path = business.seed_demo_sqlite(tmp_path / "nested" / "demo.db")
    conn = sqlite3.connect(path)
    counts = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in ("products", "orders", "order_items")
    }
    conn.close()
    assert counts == {"products": 6, "orders": 6, "order_items": 7}  # 幂等重播种由 DELETE 保证
    business.seed_demo_sqlite(path)  # 再播种不报错（IF NOT EXISTS + DELETE）

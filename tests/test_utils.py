"""utils 直测：JSON 提取/修复、参数解析、截断、token 估算兜底、杂项助手。

弱模型 JSON 兜底链路（extract_json → _scan_balanced → _repair_json）此前仅经
循环测试间接覆盖，这里把边界（围栏、前后缀 prose、尾逗号、Python 字面量、
未闭合）逐个钉住。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from myagent import utils


@pytest.fixture
def heuristic_only(monkeypatch: pytest.MonkeyPatch):
    """强制走启发式 token 估算，使断言不依赖 tiktoken 是否可联网加载。"""
    monkeypatch.setattr(utils, "_TIKTOKEN_ENCODING", None)
    monkeypatch.setattr(utils, "_TIKTOKEN_TRIED", True)


# ───────────────────────── extract_json ─────────────────────────
def test_extract_json_direct_fenced_and_prose():
    assert utils.extract_json('{"a": 1}') == {"a": 1}
    assert utils.extract_json("```json\n{\"a\": [1, 2]}\n```") == {"a": [1, 2]}
    assert utils.extract_json('决策：{"action": "handoff", "expert": "kb_qa"}，请处理') == {"action": "handoff", "expert": "kb_qa"}
    assert utils.extract_json("前置说明 [1, 2, 3] 后置说明") == [1, 2, 3]
    assert utils.extract_json('第一个 {"x": 1} 与第二个 {"y": 2} 只取首个') == {"x": 1}


def test_extract_json_repairs_common_llm_mistakes():
    assert utils.extract_json('{"a": 1,}') == {"a": 1}  # 尾逗号
    assert utils.extract_json('{"ok": True, "x": None}') == {"ok": True, "x": None}  # Python 字面量
    assert utils.extract_json('{"s": "line\nbreak"}') == {"s": "line\nbreak"}  # 字符串内裸控制字符
    assert utils.extract_json('{"say": "he said \\"hi\\" aloud"}') == {"say": 'he said "hi" aloud'}  # 转义引号
    # 首次解析失败才进入平衡扫描：转义引号出现在扫描路径上（in_string + escaped 分支）
    assert utils.extract_json('{"s": "a\\"b",}') == {"s": 'a"b'}
    assert utils.extract_json('前缀 {"k": "v"} 结尾 {ok "x" end}') == {"k": "v"}  # 扫描中正确跳过字符串再闭合
    # 嵌套 + 修复组合：prose 包裹的残缺尾逗号对象
    assert utils.extract_json('结果 {"a": {"b": 1},}') == {"a": {"b": 1}}


def test_extract_json_gives_up_cleanly():
    assert utils.extract_json("") is None
    assert utils.extract_json("没有任何结构化内容") is None
    assert utils.extract_json('{"a": {"b": 1') is None  # 未闭合（截断输出）
    assert utils.extract_json('{"a": "unclosed') is None  # 字符串未闭合
    assert utils.extract_json("前缀 {not json} 后缀") is None  # 平衡但不可解析：修复后仍放弃


# ───────────────────────── 参数与安全解析 ─────────────────────────
def test_parse_tool_arguments():
    assert utils.parse_tool_arguments(None) == {}
    assert utils.parse_tool_arguments("") == {}
    raw = {"a": 1}
    assert utils.parse_tool_arguments(raw) is raw
    assert utils.parse_tool_arguments('{"a": 1}') == {"a": 1}
    assert utils.parse_tool_arguments('前缀 {"a": 1} 后缀') == {"a": 1}  # 修复链路兜底
    assert utils.parse_tool_arguments("not json") is None
    assert utils.parse_tool_arguments('"just a string"') is None  # 合法 JSON 但不是对象


def test_safe_json_loads_never_raises():
    assert utils.safe_json_loads(None) == {}
    assert utils.safe_json_loads("") == {}
    assert utils.safe_json_loads('{"a": 1}') == {"a": 1}
    assert utils.safe_json_loads("[1, 2]") == {}  # 非 dict 视为失败
    assert utils.safe_json_loads("{garbage}") == {}


def test_json_dumps_unicode_and_default_str():
    assert "名称" in utils.json_dumps({"名称": "值"})
    assert "2026-" in utils.json_dumps({"at": datetime(2026, 1, 2, 3, 4)})  # default=str 不抛 TypeError
    assert '\n  "a": 1' in utils.json_dumps({"a": 1}, indent=2)


# ───────────────────────── 截断 ─────────────────────────
def test_truncate_text_short_passthrough_and_disabled():
    assert utils.truncate_text("短文本", 100) == "短文本"
    assert utils.truncate_text("任意文本", 0) == "任意文本"  # max_chars<=0 不截断
    long = "x" * 200
    clipped = utils.truncate_text(long, 50)
    assert "...[truncated" in clipped and clipped.startswith("x") and clipped.endswith("x")  # 首尾保留


def test_truncate_by_tokens(heuristic_only):
    assert utils.truncate_by_tokens("短", 100) == "短"
    # 启发式下 CJK 每字 1 token，300 字远超 10 → 触发收紧循环与文本截断
    clipped = utils.truncate_by_tokens("中" * 300, 10)
    assert len(clipped) < 300 and "...[truncated" in clipped


# ───────────────────────── token 估算 ─────────────────────────
def test_heuristic_token_counts(heuristic_only):
    assert utils.estimate_tokens("") == 0
    # CJK 每字约 1 token；英文按词×1.3；其余按 4 字符 1 token
    assert utils._heuristic_tokens("你好hello") == 4  # noqa: SLF001 - 2 CJK + ceil(1.3) + 0
    assert utils._heuristic_tokens("") == 1  # max(1, …) 下限
    count = utils.estimate_tokens("这是一段中文，用来验证启发式计数。")
    assert count >= 10  # 粗量级断言：启发式偏保守（偏高）


def test_estimate_tokens_prefers_tiktoken(monkeypatch: pytest.MonkeyPatch):
    class _FakeEncoding:
        def encode(self, text: str, disallowed_special=()):
            return [0] * (len(text) // 2)

    monkeypatch.setattr(utils, "_TIKTOKEN_ENCODING", _FakeEncoding())
    monkeypatch.setattr(utils, "_TIKTOKEN_TRIED", True)  # 短路惰性加载，直接用注入的编码
    assert utils.estimate_tokens("abcd") == 2  # 走注入的精确编码


# ───────────────────────── 杂项 ─────────────────────────
def test_clamp_and_ids():
    assert utils.clamp(5.0, 0.0, 3.0) == 3.0
    assert utils.clamp(-1.0, 0.0, 3.0) == 0.0
    assert utils.clamp(1.5, 0.0, 3.0) == 1.5
    assert utils.new_id("run").startswith("run_")
    assert utils.new_id() != utils.new_id()
    assert isinstance(utils.now(), float)


async def test_run_sync_offloads_and_returns():
    def blocking(n: int) -> int:
        return n * 21

    assert await utils.run_sync(blocking, 2) == 42
    assert await utils.run_sync(lambda: "ok") == "ok"


def test_get_tiktoken_encoding_caches_fallback(monkeypatch: pytest.MonkeyPatch):
    """加载失败后永久回退启发式，不反复尝试下载。"""
    monkeypatch.setattr(utils, "_TIKTOKEN_ENCODING", None)
    monkeypatch.setattr(utils, "_TIKTOKEN_TRIED", False)

    def boom(name: str):
        raise RuntimeError("offline")

    import sys

    monkeypatch.setitem(sys.modules, "tiktoken", type("T", (), {"get_encoding": staticmethod(boom)}))
    assert utils._get_tiktoken_encoding() is None  # noqa: SLF001
    assert utils._TIKTOKEN_TRIED is True  # noqa: SLF001
    # 再次调用不再尝试（tried 标记短路）
    assert utils._get_tiktoken_encoding() is None  # noqa: SLF001


def test_resolve_asset_prefers_local_then_packaged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CWD 相对优先（可写/可热加载），包内副本兜底，双缺时原样返回让上层报错。"""
    local = tmp_path / "datasets" / "smoke.json"
    local.parent.mkdir()
    local.write_text("{}", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert utils.resolve_asset("datasets/smoke.json") == Path("datasets/smoke.json")  # 原样返回（相对）且存在

    packaged_root = tmp_path / "site-packages" / "myagent" / "assets"
    packaged = packaged_root / "datasets" / "other.json"
    packaged.parent.mkdir(parents=True)
    packaged.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(utils, "_BUNDLED_ASSETS_DIR", packaged_root)
    assert utils.resolve_asset("datasets/other.json") == packaged
    assert utils.resolve_asset("datasets/gone.json") == Path("datasets/gone.json")

    absolute = tmp_path / "elsewhere" / "x.json"  # 绝对路径不参与包内兜底
    assert utils.resolve_asset(absolute) == absolute

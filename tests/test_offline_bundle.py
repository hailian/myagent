"""离线交付包脚本结构验证（list.md 面试缺口 #16）。

offline-bundle.sh 在本机不可用 docker 构建时做静态结构断言：脚本存在、
bash 语法通过、含 docker save/tar 打包/权重收集/排查指引关键步骤——
实际 docker build/打包流程在 CI（有 docker 环境）验证。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "offline-bundle.sh"


def test_script_exists_and_executable():
    """脚本存在且带执行权限。"""
    assert SCRIPT.is_file(), "缺 scripts/offline-bundle.sh"
    assert SCRIPT.stat().st_mode & 0o111, "缺执行权限"


def test_bash_syntax_valid():
    """bash -n 语法检查通过。"""
    result = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert result.returncode == 0, f"语法错误:\n{result.stderr}"


def test_script_contains_key_steps():
    """关键步骤齐全：镜像构建/导出、权重收集、compose/env/排查指引、打包。"""
    content = SCRIPT.read_text(encoding="utf-8")
    assert "docker build" in content, "缺镜像构建"
    assert "docker save" in content, "缺镜像导出"
    assert "tar -czf" in content, "缺打包"
    assert "docker-compose.yml" in content, "缺 compose 清单"
    assert ".env.offline" in content, "缺离线默认配置"
    assert "README-offline.md" in content, "缺客户环境排查指引"
    # 权重目录约定与 embeddings.py/ocr_ppocrv6.py 的 data/models 一致
    assert "data/models" in content
    for weight in ("fastembed", "ppocrv6", "reranker"):
        assert weight in content, f"权重收集缺 {weight}"


def test_script_supports_extras_arg():
    """EXTRAS 环境变量可覆盖（OCR 场景打包 reranker/OCR 权重）。"""
    content = SCRIPT.read_text(encoding="utf-8")
    assert "EXTRAS" in content and "INSTALL_EXTRAS" in content


def test_readme_offline_content_covers_three_pitfalls():
    """排查指引覆盖客户环境三大坑（网络/GPU/存储）——脚本内嵌模板验证。"""
    content = SCRIPT.read_text(encoding="utf-8")
    assert "网络不通" in content
    assert "GPU" in content
    assert "PostgreSQL" in content or "postgres" in content
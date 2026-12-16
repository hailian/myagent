"""Helm chart 结构验证（list.md 面试缺口 #15）：Chart.yaml/values/模板完整性。

helm CLI 在本机不可用时用结构断言代替渲染验证：Chart.yaml 合法且版本匹配，
values.yaml 合法且包含必需键（env 透传、persistence、probes），所有模板文件
存在且含关键资源定义。helm 可用时额外跑 helm lint。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

CHART_DIR = Path(__file__).resolve().parents[1] / "deploy" / "helm" / "myagent"


def test_chart_yaml_valid():
    """Chart.yaml 合法且含必需字段。"""
    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["name"] == "myagent"
    assert chart["version"]
    assert chart["appVersion"]


def test_values_yaml_valid():
    """values.yaml 合法且含必需键——一套配置适配 SaaS 与私有化。"""
    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    # env 透传：任何 MYAGENT_* 键直接映射 Deployment env（12-factor）
    assert isinstance(values["env"], dict) and "MYAGENT_LOG_LEVEL" in values["env"]
    assert values["persistence"]["enabled"] is True
    assert values["probes"]["liveness"]["httpGet"]["path"] == "/health"
    assert values["service"]["port"] == 8000


def test_all_templates_present():
    """模板齐全：deployment/service/pvc/hpa/helpers 全在。"""
    templates = CHART_DIR / "templates"
    for name in ("deployment.yaml", "service.yaml", "pvc.yaml", "hpa.yaml", "_helpers.tpl"):
        assert (templates / name).is_file(), f"缺模板 {name}"


def test_templates_define_resources():
    """模板文件含关键资源定义与值引用（结构级渲染验证）。"""
    deployment = (CHART_DIR / "templates" / "deployment.yaml").read_text(encoding="utf-8")
    assert "kind: Deployment" in deployment
    assert "MYAGENT_" in deployment or "env:" in deployment  # env 透传路径存在
    service = (CHART_DIR / "templates" / "service.yaml").read_text(encoding="utf-8")
    assert "kind: Service" in service
    pvc = (CHART_DIR / "templates" / "pvc.yaml").read_text(encoding="utf-8")
    assert "kind: PersistentVolumeClaim" in pvc
    hpa = (CHART_DIR / "templates" / "hpa.yaml").read_text(encoding="utf-8")
    assert "kind: HorizontalPodAutoscaler" in hpa


def test_deployment_does_not_reference_missing_secret():
    """chart 不创建 -pg-credentials Secret：连接串走 postgresql.externalUrl 注入，
    避免 postgresql.enabled=true 时 Pod 卡在 CreateContainerConfigError。"""
    deployment = (CHART_DIR / "templates" / "deployment.yaml").read_text(encoding="utf-8")
    assert "secretRef" not in deployment
    assert "MYAGENT_DATABASE_URL" in deployment
    assert "postgresql.externalUrl" in deployment


def test_templates_render_structurally():
    """占位渲染后仍是合法 YAML（模板指令闭合、无悬空块）。"""
    import re

    def render_stub(text: str) -> str:
        text = re.sub(r'\{\{-?\s*include\s+"[^"]+"\s*\.\s*\|?\s*nindent\s+\d+\s*-?\}\}', '"LABELS"', text)
        text = re.sub(r'\{\{-?\s*(range|if|with|end|else)\b[^}]*\}\}', '', text)
        text = re.sub(r'\{\{[^}]*\}\}', 'null', text)
        return text

    for path in sorted((CHART_DIR / "templates").glob("*.yaml")):
        docs = list(yaml.safe_load_all(render_stub(path.read_text(encoding="utf-8"))))
        assert docs, f"{path.name} 渲染为空"


def test_helm_lint_when_available():
    """helm CLI 可用时跑 helm lint（CI 环境验证）；不可用时跳过。"""
    helm = shutil.which("helm")
    if helm is None:
        pytest.skip("helm CLI 不可用（本机部署验证用结构断言覆盖）")
    result = subprocess.run(
        [helm, "lint", str(CHART_DIR)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, f"helm lint 失败:\n{result.stdout}\n{result.stderr}"

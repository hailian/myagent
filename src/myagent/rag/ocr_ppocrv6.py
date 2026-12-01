"""PP-OCRv6 (small) OCR on onnxruntime — the scanned-PDF fallback for RAG ingestion.

Uses the *official* ``PaddlePaddle/PP-OCRv6_small_{det,rec}_onnx`` weights
(pure CPU, no paddle runtime). Chosen deliberately for this deployment:
the machine's CPU lacks AVX, so both paddle and torch inference are orders
of magnitude too slow (or crash outright); onnxruntime runs the same model
family in seconds per page.

Pipeline per page: render (caller) → det (DB map → horizontal boxes) →
row grouping/sorting → line crops → rec (CTC decode) → page text.

The det postprocess is intentionally a simple horizontal-box variant
(binimize → contours → expand) instead of full rotated-rect Clipper unclip:
scanned business documents are near-horizontal, and this keeps the module
dependency-free (no shapely/clipper).
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import threading
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import yaml

logger = logging.getLogger(__name__)

# Official PP-OCRv6 small models (PaddlePaddle org on HuggingFace). The mirror
# env var (HF_ENDPOINT) defaults to hf-mirror.com, which is reachable where
# huggingface.co is not.
_HF_BASE = "https://hf-mirror.com/PaddlePaddle/PP-OCRv6_small_{kind}_onnx/resolve/main/inference.onnx"
_PREPROC_URL = "https://hf-mirror.com/PaddlePaddle/PP-OCRv6_small_rec_safetensors/resolve/main/preprocessor_config.json"
_REC_YML_URL = "https://hf-mirror.com/PaddlePaddle/PP-OCRv6_small_rec_onnx/resolve/main/inference.yml"

_DET_LIMIT_SIDE = 736  # official preprocessor: limit_type=min
_DET_LIMIT_SIDE_MAX = 1280  # 密集小字页的自适应上限（同样 /32 对齐）
_DET_SCALE_MAX = 2.0  # 自适应放大档的上限，防病态放大
_DET_MEAN = np.array([0.406, 0.456, 0.485], dtype=np.float32)  # BGR order (official)
_DET_STD = np.array([0.225, 0.224, 0.229], dtype=np.float32)
_DET_THRESH = 0.3
_REC_HEIGHT = 48
_REC_MAX_WIDTH = 3200
_UNCLIP_MARGIN_RATIO = 0.2  # 检测框外扩比例（相对框高，全库核对二 低-32：固定 4px 对大字号首字符截断——'Invoice'→'nvoice'）
_UNCLIP_MARGIN_MIN = 4  # px 外扩下限（小字号的官方近似）
_UNCLIP_MARGIN_MAX = 10  # px 外扩上限（防止大框过度外扩引入相邻行串扰）
_DESKEW_MIN_ANGLE = 0.3  # 小于此角度不旋转（双三次插值引入的模糊大于收益）
_DESKEW_MAX_ANGLE = 15.0  # 大于此视为非扫描件（照片/海报），不做激进校正


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, target: Path) -> None:
    import httpx2  # HTTP 栈与 openai/mcp SDK 同款（httpx 不再是一等依赖）

    logger.info("downloading %s -> %s", url, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 原子落盘（全库核对一 中-17）：先写 .part 再 rename——断连留下的半截文件
    # 不会再因"存在且非空"被永久当作有效模型
    partial = target.with_suffix(target.suffix + ".part")
    try:
        with httpx2.Client(timeout=300, follow_redirects=True) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            with partial.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 256):
                    handle.write(chunk)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


class PPocrv6OCR:
    """Lazy, thread-safe PP-OCRv6-small ONNX pipeline."""

    def __init__(
        self,
        model_dir: Path | str,
        *,
        dpi: int = 200,
        max_pages: int = 50,
        det_thresh: float = _DET_THRESH,
        deskew: bool = True,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.dpi = dpi
        self.max_pages = max_pages
        self.det_thresh = det_thresh
        self.deskew = deskew
        # RLock 而非 Lock（全库核对六 中-2）：_ensure_loaded 持锁期间调用
        # _ensure_file，其"文件缺失 → 下载"分支（低-27 的并发首下载互斥）会再次
        # 取同一把锁——不可重入的 threading.Lock 在"权重缺失需按需下载"的主路径
        # 上自我等待，工作线程永久挂起且锁永不释放（实测 det/rec/preprocessor
        # 三种缺失形态全部挂死）。可重入锁保持互斥语义（跨线程）而嵌套取放安全。
        self._lock = threading.RLock()
        self._det: Any | None = None
        self._rec: Any | None = None
        self._table: list[str] | None = None

    # ───────────────────────── model loading ─────────────────────────
    @staticmethod
    def _record_fingerprint(sidecar: Path, path: Path) -> None:
        """TOFU 固定指纹（全库核对一 中-17 + 四 低-27）：首次落地即记录哈希。"""
        try:
            sidecar.write_text(_sha256_of(path), encoding="utf-8")
        except OSError:
            logger.warning("无法写入模型哈希旁车文件 %s（完整性校验将跳过）", sidecar)

    def _ensure_file(self, name: str, url: str | None = None) -> Path:
        path = self.model_dir / name
        sidecar = self.model_dir / (name + ".sha256")
        if not path.exists() or path.stat().st_size == 0:
            source = url or (_HF_BASE.format(kind="det" if "det" in name else "rec"))
            # 并发首下载互斥（全库核对四 低-27）：两进程同时走 _download 会在同一
            # .part 路径交错写——首份文件可能损坏且首次加载即用。进程内锁挡住本
            # 进程；跨进程余下的交错窗口由下载后哈希旁车 + 下次加载大声失败兜底。
            with self._lock:
                if not path.exists() or path.stat().st_size == 0:
                    _download(source, path)
                    self._record_fingerprint(sidecar, path)
        elif not sidecar.exists():
            # 本地预置权重（AGENTS「已知坑」的主形态）同样 TOFU 固定：首次加载即
            # 记录指纹，此后文件被替换/损坏会在下次加载大声失败（原先旁车只在
            # 下载路径写入——主部署路径的完整性从不校验）。
            self._record_fingerprint(sidecar, path)
        if sidecar.exists():
            expected = sidecar.read_text(encoding="utf-8").strip()
            actual = _sha256_of(path)
            if actual != expected:
                raise RuntimeError(
                    f"模型文件 {path.name} 的 sha256 与首次下载记录不一致"
                    f"（expected {expected[:12]}…, actual {actual[:12]}…）——文件可能损坏或被替换；"
                    f"请删除 {path} 与 {sidecar.name} 后重试"
                )
        return path

    def _load_table(self) -> list[str]:
        if self._table is None:
            config_path = self._ensure_file("preprocessor_config.json", _PREPROC_URL)
            import json

            config = json.loads(config_path.read_text(encoding="utf-8"))
            table = config.get("character_list")
            if not table:
                # 回退：paddleocr 导出的 inference.yml 内嵌 PostProcess.character_dict
                yml_path = self._ensure_file("rec_inference.yml", _REC_YML_URL)
                yml = yaml.safe_load(yml_path.read_text(encoding="utf-8"))
                post = yml.get("PostProcess") or {}
                table = post.get("character_dict") or []
            if not table:
                raise ValueError("无法从模型仓库获取识别字典（character_list/character_dict 均为空）")
            self._table = list(table)
        return self._table

    def _ensure_loaded(self) -> tuple[Any, Any, list[str]]:
        import onnxruntime as ort

        with self._lock:
            if self._det is None:
                try:
                    det_path = self._ensure_file("det.onnx")
                    rec_path = self._ensure_file("rec.onnx")
                    options = ort.SessionOptions()
                    options.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)
                    self._det = ort.InferenceSession(str(det_path), options, providers=["CPUExecutionProvider"])
                    self._rec = ort.InferenceSession(str(rec_path), options, providers=["CPUExecutionProvider"])
                    self._table = self._load_table()
                except BaseException:
                    # 半初始化坏态不可残留（全库核对六 低项）：_det 已置而 _rec/_table
                    # 为 None 时，下次调用因 `self._det is None` 不成立而跳过加载，
                    # recognize_image 直接 AttributeError('NoneType' has no run)，
                    # 直到重启。整体回滚让下一次调用真正重试（如换回有效权重）。
                    self._det = None
                    self._rec = None
                    self._table = None
                    raise
        return self._det, self._rec, self._table  # type: ignore[return-value]

    # ───────────────────────── preprocessing ─────────────────────────
    @staticmethod
    def _ink_ratio(image_bgr: np.ndarray, *, thumb_side: int = 240) -> float:
        """缩略图上的前景（墨迹）占比——页面文字密度的廉价代理。

        Otsu 自动适应正/负片（白底黑字或黑底白字都取文字为前景）。
        """
        h, w = image_bgr.shape[:2]
        scale = thumb_side / max(1, min(h, w))
        thumb = cv2.resize(image_bgr, (max(1, int(w * scale)), max(1, int(h * scale)))) if scale < 1.0 else image_bgr
        gray = cv2.cvtColor(thumb, cv2.COLOR_BGR2GRAY)
        binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
        return float(np.count_nonzero(binary)) / binary.size

    @classmethod
    def _det_limit_side_for(cls, image_bgr: np.ndarray) -> int:
        """按文字密度自适应 det 短边：稀疏页保持 736（快），密集小字页放大到 1280。

        固定 736 时 200 DPI 的 A4 被缩到 ~0.44x，合同条款类小字号会低于 DB
        检出的有效分辨率而漏检；稀疏大字页放大只是浪费算力。用缩略图墨迹
        占比线性插值档位，向上取整到 /32。
        """
        ratio = cls._ink_ratio(image_bgr)
        lo, hi = 0.02, 0.14  # 经验区间：普通文档页 ~0.03-0.10
        t = min(1.0, max(0.0, (ratio - lo) / (hi - lo)))
        side = _DET_LIMIT_SIDE + t * (_DET_LIMIT_SIDE_MAX - _DET_LIMIT_SIDE)
        return ((int(side) + 31) // 32) * 32

    @staticmethod
    def _det_prep(image_bgr: np.ndarray, limit_side: int = _DET_LIMIT_SIDE) -> tuple[np.ndarray, float]:
        """Resize so the short side ≈ limit_side (keep ratio), pad to /32; returns (tensor, scale).

        基础档（≤736）遵循官方 limit_type=min 语义：只缩小不放大；自适应档
        允许温和放大（≤_DET_SCALE_MAX），让密集小字回到可检出尺寸。
        """
        h, w = image_bgr.shape[:2]
        scale = limit_side / max(1, min(h, w))
        scale = min(1.0 if limit_side <= _DET_LIMIT_SIDE else _DET_SCALE_MAX, scale)
        resized = cv2.resize(image_bgr, (int(w * scale), int(h * scale))) if scale != 1.0 else image_bgr.copy()
        rh, rw = resized.shape[:2]
        ph = ((rh + 31) // 32) * 32
        pw = ((rw + 31) // 32) * 32
        padded = np.zeros((ph, pw, 3), dtype=np.float32)
        padded[:rh, :rw] = resized.astype(np.float32)
        x = (padded / 255.0 - _DET_MEAN) / _DET_STD
        tensor = x.transpose(2, 0, 1)[np.newaxis]  # [1,3,H,W]
        return tensor, scale

    @staticmethod
    def _estimate_skew(image_bgr: np.ndarray) -> float:
        """墨迹主轴方向估计页面倾斜角（度）。

        用二阶中心矩求墨迹像素分布的主轴角 θ = ½·atan2(2μ11, μ20−μ02)：
        文字行是强各向异性分布，主轴即行方向。约定固定（图像坐标系 y 向
        下），返回值可直接作为 warpAffine 的校正角；不像 minAreaRect 的角
        度语义跨 OpenCV 版本漂移（<4.5 为 (−90,0]，之后为 [0,90)）。退化
        输入（空白/纯色块/竖排）返回 0 或超出 ±15 被跳过。
        """
        gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
        binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)[1]
        ys, xs = np.nonzero(binary)
        if len(xs) < 100:
            return 0.0
        if len(xs) > 60000:  # 降采样保性能（角度估计不需要全量点）
            step = len(xs) // 60000 + 1
            xs, ys = xs[::step], ys[::step]
        mx, my = xs.mean(), ys.mean()
        u20 = float(((xs - mx) ** 2).mean())
        u02 = float(((ys - my) ** 2).mean())
        u11 = float(((xs - mx) * (ys - my)).mean())
        if u20 + u02 < 1e-6:
            return 0.0
        angle = math.degrees(0.5 * math.atan2(2.0 * u11, u20 - u02))
        # 主轴方向有 180° 对称，且整页文本的主轴可能落在竖直附近（行距张量
        # 占优）——按 90° 归一到 (-45, 45]，既保留倾斜量也不误伤竖排/近竖排页
        return angle - 90.0 * round(angle / 90.0)

    @classmethod
    def deskew_image(cls, image_bgr: np.ndarray) -> tuple[np.ndarray, float]:
        """倾斜校正：|角度|∈[0.3°, 15°] 时旋回水平，白底填充避免暗角干扰 det。

        返回 (校正后图像, 实际应用的角度)；角度过小（收益不抵插值模糊）或
        过大（疑似非扫描件）时原样返回。
        """
        angle = cls._estimate_skew(image_bgr)
        if abs(angle) < _DESKEW_MIN_ANGLE or abs(angle) > _DESKEW_MAX_ANGLE:
            return image_bgr, 0.0
        h, w = image_bgr.shape[:2]
        matrix = cv2.getRotationMatrix2D((w / 2, h / 2), angle, 1.0)
        corrected = cv2.warpAffine(
            image_bgr,
            matrix,
            (w, h),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )
        return corrected, angle

    @staticmethod
    def _det_boxes(prob_map: np.ndarray, thresh: float, scale: float) -> list[tuple[int, int, int, int]]:
        """DB map → horizontal boxes in original-image pixels, sorted top-left."""
        prob = prob_map[0, 0]
        binary = (prob > thresh).astype(np.uint8) * 255
        binary = cv2.dilate(binary, np.ones((2, 2), dtype=np.uint8))
        contours, _ = cv2.findContours(binary, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        boxes: list[tuple[int, int, int, int]] = []
        for contour in contours:
            x, y, bw, bh = cv2.boundingRect(contour)
            if bw < 3 or bh < 3:
                continue
            # expand a little (text strokes sit inside the prob region) and map back
            # 外扩随框高自适应：小字号保持官方近似 4px，大字号按比例放大并封顶
            pad = max(_UNCLIP_MARGIN_MIN, min(int(bh * _UNCLIP_MARGIN_RATIO), _UNCLIP_MARGIN_MAX))
            x0 = max(0, int((x - pad) / scale))
            y0 = max(0, int((y - pad) / scale))
            x1 = int((x + bw + pad) / scale)
            y1 = int((y + bh + pad) / scale)
            boxes.append((x0, y0, x1, y1))
        return sorted(boxes, key=lambda box: (box[1], box[0]))

    @staticmethod
    def _group_rows(boxes: list[tuple[int, int, int, int]]) -> list[list[tuple[int, int, int, int]]]:
        """Group boxes into reading-order rows (vertical overlap based)."""
        rows: list[list[tuple[int, int, int, int]]] = []
        for box in sorted(boxes, key=lambda b: b[1]):
            cy = (box[1] + box[3]) / 2
            height = max(1, box[3] - box[1])
            for row in rows:
                last = row[-1]
                last_cy = (last[1] + last[3]) / 2
                last_h = max(1, last[3] - last[1])
                if abs(cy - last_cy) < 0.7 * min(height, last_h):
                    row.append(box)
                    break
            else:
                rows.append([box])
        for row in rows:
            row.sort(key=lambda b: b[0])
        return rows

    @staticmethod
    def _rec_prep(line_bgr: np.ndarray) -> np.ndarray | None:
        if line_bgr.size == 0 or line_bgr.shape[0] < 4:
            return None
        h, w = line_bgr.shape[:2]
        new_w = max(32, min(int(w * _REC_HEIGHT / h), _REC_MAX_WIDTH))
        resized = cv2.resize(line_bgr, (new_w, _REC_HEIGHT))
        x = resized.astype(np.float32) / 255.0
        x = (x - 0.5) / 0.5
        return x.transpose(2, 0, 1)[np.newaxis]

    @staticmethod
    def _ctc_decode(logits: np.ndarray, table: list[str]) -> str:
        """Collapse CTC path: argmax per timestep, drop repeats and blank(0)."""
        ids = logits.reshape(-1, logits.shape[-1]).argmax(axis=-1)  # per timestep
        decoded: list[str] = []
        prev = -1
        limit = len(table)
        for idx in ids:
            if idx != prev and 0 < int(idx) < limit:
                # 越界防护（全库核对四 低-26）：rec.onnx 与字典不配套（两条字典
                # 来源：preprocessor_config.json / inference.yml）时 argmax 可命中
                # len(table)——裸 IndexError 会让整个 PDF 入库崩溃，跳过该时间步。
                decoded.append(table[int(idx)])
            prev = int(idx)
        return "".join(decoded)

    # ───────────────────────── public API ─────────────────────────
    @staticmethod
    def _pad_rec_batch(tensors: list[np.ndarray]) -> tuple[np.ndarray, list[int]]:
        """Batch line tensors: pad widths to the longest, remember real widths.

        CTC 解码按真实宽度截断时间步，pad 区域的预测会被丢弃。
        """
        max_w = max(t.shape[-1] for t in tensors)
        batch = np.zeros((len(tensors), 3, _REC_HEIGHT, max_w), dtype=np.float32)
        widths = []
        for i, tensor in enumerate(tensors):
            width = tensor.shape[-1]
            widths.append(width)
            batch[i, :, :, :width] = tensor[0]
        return batch, widths

    def recognize_image(self, image_bgr: np.ndarray) -> str:
        """Full det+rec on one BGR image; returns reading-order text.

        识别阶段整页一次性批量推理（pad 对齐宽度后单次 run），替代逐行
        调用——20 行的页面从 ~15s 降到 ~1s。倾斜页先 deskew（可关），
        det 短边按页面文字密度在 736-1280 间自适应。
        """
        det, rec, table = self._ensure_loaded()
        working, skew = self.deskew_image(image_bgr) if self.deskew else (image_bgr, 0.0)
        if skew:
            logger.info("deskew applied: %.2f°", skew)
        tensor, scale = self._det_prep(working, self._det_limit_side_for(working))
        prob_map = det.run(None, {det.get_inputs()[0].name: tensor})[0]
        boxes = self._det_boxes(prob_map, self.det_thresh, scale)
        if not boxes:
            return ""
        rows = self._group_rows(boxes)
        # 按阅读序准备全部行张量并批量推理
        order: list[tuple[int, int]] = []  # (row_idx, col_idx) 按阅读顺序
        tensors: list[np.ndarray] = []
        for row_idx, row in enumerate(rows):
            for col_idx, (x0, y0, x1, y1) in enumerate(row):
                rec_input = self._rec_prep(working[y0:y1, x0:x1])
                if rec_input is None:
                    continue
                order.append((row_idx, col_idx))
                tensors.append(rec_input)
        if not tensors:
            return ""
        batch, widths = self._pad_rec_batch(tensors)
        logits_batch = rec.run(None, {rec.get_inputs()[0].name: batch})[0]  # [B, T, C]
        row_texts: dict[int, dict[int, str]] = {i: {} for i in range(len(rows))}
        for slot, (row_idx, col_idx) in enumerate(order):
            valid_steps = max(1, int(widths[slot] * logits_batch.shape[1] / batch.shape[-1]))
            text = self._ctc_decode(logits_batch[slot : slot + 1, :valid_steps, :], table)
            if text.strip():
                row_texts[row_idx][col_idx] = text.strip()
        lines: list[str] = []
        for row_idx in range(len(rows)):
            row_text = [row_texts[row_idx][c] for c in sorted(row_texts[row_idx])]
            if row_text:
                lines.append(" ".join(row_text))
        return "\n".join(lines)

    def recognize_pdf(self, pdf_path: Path | str) -> tuple[str, list[tuple[int, int, int]]]:
        """OCR every page of a (scanned) PDF; returns (text, [(start,end,page)])."""
        try:
            import pymupdf as fitz  # PyMuPDF ≥2 的正式模块名（fitz 别名已弃用告警）
        except ImportError:  # 旧版仅提供 fitz 入口
            import fitz

        document = fitz.open(str(pdf_path))
        try:
            parts: list[str] = []
            page_map: list[tuple[int, int, int]] = []
            offset = 0
            for number, page in enumerate(document, 1):
                if number > self.max_pages:
                    logger.warning("OCR stopped at max_pages=%d (document has more)", self.max_pages)
                    break
                pixmap = page.get_pixmap(dpi=self.dpi)
                raw = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width, pixmap.n)
                image = cv2.cvtColor(raw, cv2.COLOR_RGBA2BGR) if pixmap.n == 4 else cv2.cvtColor(raw, cv2.COLOR_RGB2BGR)
                text = self.recognize_image(image)
                page_map.append((offset, offset + len(text) + 1, number))
                parts.append(text)
                offset += len(text) + 1
            return "\n".join(parts), page_map
        finally:
            document.close()


_OCR_SINGLETON: dict[tuple, PPocrv6OCR] = {}


def get_ocr(model_dir: Path | str, **kwargs: Any) -> PPocrv6OCR:
    """Process-wide pipeline cache (heavy ONNX sessions load once)."""
    key = (str(model_dir), tuple(sorted(kwargs.items())))
    if key not in _OCR_SINGLETON:
        _OCR_SINGLETON[key] = PPocrv6OCR(model_dir, **kwargs)
    return _OCR_SINGLETON[key]


__all__ = ["PPocrv6OCR"]

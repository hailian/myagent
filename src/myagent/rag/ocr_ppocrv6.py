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

import logging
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
_DET_MEAN = np.array([0.406, 0.456, 0.485], dtype=np.float32)  # BGR order (official)
_DET_STD = np.array([0.225, 0.224, 0.229], dtype=np.float32)
_DET_THRESH = 0.3
_REC_HEIGHT = 48
_REC_MAX_WIDTH = 3200
_UNCLIP_MARGIN = 4  # px expansion around detected text boxes (input scale)


def _download(url: str, target: Path) -> None:
    import httpx

    logger.info("downloading %s -> %s", url, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=300, follow_redirects=True) as client, client.stream("GET", url) as response:
        response.raise_for_status()
        with target.open("wb") as handle:
            for chunk in response.iter_bytes(1024 * 256):
                handle.write(chunk)


class PPocrv6OCR:
    """Lazy, thread-safe PP-OCRv6-small ONNX pipeline."""

    def __init__(
        self,
        model_dir: Path | str,
        *,
        dpi: int = 200,
        max_pages: int = 50,
        det_thresh: float = _DET_THRESH,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.dpi = dpi
        self.max_pages = max_pages
        self.det_thresh = det_thresh
        self._lock = threading.Lock()
        self._det: Any | None = None
        self._rec: Any | None = None
        self._table: list[str] | None = None

    # ───────────────────────── model loading ─────────────────────────
    def _ensure_file(self, name: str, url: str | None = None) -> Path:
        path = self.model_dir / name
        if not path.exists() or path.stat().st_size == 0:
            source = url or (_HF_BASE.format(kind="det" if "det" in name else "rec"))
            _download(source, path)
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
                det_path = self._ensure_file("det.onnx")
                rec_path = self._ensure_file("rec.onnx")
                options = ort.SessionOptions()
                options.intra_op_num_threads = max(1, (os.cpu_count() or 2) - 1)
                self._det = ort.InferenceSession(str(det_path), options, providers=["CPUExecutionProvider"])
                self._rec = ort.InferenceSession(str(rec_path), options, providers=["CPUExecutionProvider"])
                self._table = self._load_table()
        return self._det, self._rec, self._table  # type: ignore[return-value]

    # ───────────────────────── preprocessing ─────────────────────────
    @staticmethod
    def _det_prep(image_bgr: np.ndarray) -> tuple[np.ndarray, float]:
        """Resize so the short side ≤ 736 (keep ratio), pad to /32; returns (tensor, scale)."""
        h, w = image_bgr.shape[:2]
        scale = min(1.0, _DET_LIMIT_SIDE / min(h, w))
        resized = cv2.resize(image_bgr, (int(w * scale), int(h * scale))) if scale < 1.0 else image_bgr.copy()
        rh, rw = resized.shape[:2]
        ph = ((rh + 31) // 32) * 32
        pw = ((rw + 31) // 32) * 32
        padded = np.zeros((ph, pw, 3), dtype=np.float32)
        padded[:rh, :rw] = resized.astype(np.float32)
        x = (padded / 255.0 - _DET_MEAN) / _DET_STD
        tensor = x.transpose(2, 0, 1)[np.newaxis]  # [1,3,H,W]
        return tensor, scale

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
            pad = _UNCLIP_MARGIN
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
        for idx in ids:
            if idx != prev and idx != 0:
                decoded.append(table[idx])
            prev = idx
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
        调用——20 行的页面从 ~15s 降到 ~1s。
        """
        det, rec, table = self._ensure_loaded()
        tensor, scale = self._det_prep(image_bgr)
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
                rec_input = self._rec_prep(image_bgr[y0:y1, x0:x1])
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
        import fitz  # pymupdf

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


async def ocr_pdf(pdf_path: Path | str, *, model_dir: Path | str, **kwargs: Any) -> tuple[str, list[tuple[int, int, int]]]:
    """Async wrapper: runs the (lazy) singleton pipeline off the event loop."""
    from ..utils import run_sync

    return await run_sync(get_ocr(model_dir, **kwargs).recognize_pdf, pdf_path)


__all__ = ["PPocrv6OCR", "ocr_pdf"]

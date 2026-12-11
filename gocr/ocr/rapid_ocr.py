"""RapidOCR engine (PaddleOCR models in ONNX format).

Lightweight implementation (onnxruntime + OpenCV only) of the DBNet detection and the
CRNN/CTC recognition used by RapidOCR. The models ship inside the app:
- det.onnx: PP-OCRv4 text detection.
- rec_latin_cyrillic.onnx: PP-OCRv5 Cyrillic recognition (Latin + Cyrillic alphabets:
  English, Spanish, Russian, Ukrainian...).
- rec.onnx: PP-OCRv4 Chinese recognition (Chinese + Latin).
In "auto" mode every line is read with the Latin/Cyrillic model; lines it cannot read
(Chinese) are read again with the Chinese model.
"""
from __future__ import annotations

import logging
import math
import os
import re
import time

import cv2
import numpy as np

from gocr.config import resource_path
from gocr.i18n import tr
from gocr.ocr import OcrError, OcrLine, upscale_factor

log = logging.getLogger(__name__)


def gpu_available() -> bool:
    """DirectML (any DirectX 12 graphics card) is available with the onnxruntime-directml package."""
    try:
        import onnxruntime as ort
        return "DmlExecutionProvider" in ort.get_available_providers()
    except Exception:  # noqa: BLE001
        return False


def _session(path, gpu: bool = False):
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 2)))
    opts.inter_op_num_threads = 1
    opts.log_severity_level = 3
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    providers = ["CPUExecutionProvider"]
    if gpu:
        opts.enable_mem_pattern = False          # required by DirectML
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        providers = ["DmlExecutionProvider", "CPUExecutionProvider"]
    return ort.InferenceSession(str(path), sess_options=opts, providers=providers)


def _benchmark_image() -> np.ndarray:
    """A game-like strip of text used to compare the processor and the graphics card."""
    img = np.full((170, 1400, 3), (32, 28, 24), np.uint8)
    lines = ["Quest updated: speak with the merchant near the old bridge.",
             "You obtained 3 Iron Ore and 250 gil. Press any key to continue.",
             "EXIT GAME    OPTIONS    LOAD GAME"]
    for i, text in enumerate(lines):
        cv2.putText(img, text, (30, 45 + i * 50), cv2.FONT_HERSHEY_SIMPLEX, 0.95, (235, 230, 215), 2, cv2.LINE_AA)
    return cv2.cvtColor(img, cv2.COLOR_BGR2BGRA)


SCRIPTS = ("auto", "latin", "chinese")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]")


class _Recognizer:
    """One CRNN/CTC recognition model with its dictionary."""

    def __init__(self, path, gpu: bool = False):
        self.session = _session(path, gpu)
        meta = self.session.get_modelmeta().custom_metadata_map
        chars = meta.get("character", "").splitlines()
        if not chars:
            raise OcrError(tr("err.rapid_dict"))
        self.chars = ["blank"] + chars + [" "]
        self.input = self.session.get_inputs()[0].name


class RapidOcr:
    name = "rapid"

    # RapidOCR parameters (config.yaml)
    det_limit_max = 2000
    det_text_px = 24            # line height (detected box, ~1.8x the letters) the detector gets
    _text_h = 0.0
    det_thresh = 0.3
    box_thresh = 0.5
    unclip_ratio = 1.6
    text_score = 0.5
    rec_h = 48
    rec_w = 320

    def __init__(self, variant: str = "auto"):
        """variant: "<alphabet>" or "<alphabet>|<device>" (device: auto, cpu or gpu)."""
        script, _, device = variant.partition("|")
        self.script = script if script in SCRIPTS else "auto"
        device = device or "auto"
        self._det_path = resource_path("gocr", "models", "det.onnx")
        self._rec_paths = {"chinese": resource_path("gocr", "models", "rec.onnx"),
                           "latin": resource_path("gocr", "models", "rec_latin_cyrillic.onnx")}
        needed = ["latin", "chinese"] if self.script == "auto" else [self.script]
        if not self._det_path.exists() or any(not self._rec_paths[k].exists() for k in needed):
            raise OcrError(tr("err.rapid_models"))
        self.device = "cpu"
        self.timings: dict[str, float] = {}
        try:
            self._load(needed, gpu=False)
            # "auto" stays on the processor: with a game open it was faster than the graphics card
            # (80-170 ms against 200-480 ms in the logs), because the game keeps the card busy
            if device == "gpu" and gpu_available():
                self._try_gpu(needed, forced=True)
        except OcrError:
            raise
        except Exception as exc:
            raise OcrError(tr("err.rapid_load", error=exc)) from exc

    def _load(self, needed, gpu: bool):
        # Text detection always runs on the processor: on some graphics cards (DirectML) it
        # split lines in pieces, sometimes in the middle of a word. Recognition, the slowest
        # part, is the one that moves to the graphics card.
        self.det = _session(self._det_path, False)
        self.recs = {k: _Recognizer(self._rec_paths[k], gpu) for k in needed}
        self.det_input = self.det.get_inputs()[0].name

    def _time(self, img, runs: int = 3) -> float:
        self._recognize(img)   # first pass prepares the models
        t0 = time.perf_counter()
        for _ in range(runs):
            self._recognize(img)
        return (time.perf_counter() - t0) / runs * 1000

    def _try_gpu(self, needed, forced: bool):
        """Uses the graphics card when it is faster than the processor (or when forced)."""
        img = _benchmark_image()
        cpu_state = (self.det, self.recs, self.det_input)
        try:
            cpu_text = [ln.text for ln in self.recognize(img)]
            cpu_ms = None if forced else self._time(img)
            self._log_gpu_detection(img)
            self._load(needed, gpu=True)
            gpu_text = [ln.text for ln in self.recognize(img)]
            gpu_ms = self._time(img)
        except Exception as exc:  # noqa: BLE001 - fall back to the processor
            log.warning("RapidOCR on the graphics card failed: %r", exc)
            self.det, self.recs, self.det_input = cpu_state
            return
        if cpu_ms is not None:
            self.timings["cpu"] = cpu_ms
        self.timings["gpu"] = gpu_ms
        same = gpu_text == cpu_text
        if not same:
            log.warning("RapidOCR reads differently on the graphics card (%r vs %r): using the processor",
                        gpu_text, cpu_text)
        if same and (forced or gpu_ms < cpu_ms * 0.9):
            self.device = "gpu"
            self._cpu_state = cpu_state       # to go back if the card gets busy (see recognize)
            self._auto = not forced
        else:
            self.det, self.recs, self.det_input = cpu_state
        log.info("RapidOCR device: %s (processor %s ms, graphics card %.0f ms)", self.device,
                 "-" if cpu_ms is None else f"{cpu_ms:.0f}", gpu_ms)

    def _log_gpu_detection(self, img) -> None:
        """Diagnostics only: does text detection on the graphics card find the same lines?"""
        try:
            det_gpu = _session(self._det_path, True)
        except Exception:  # noqa: BLE001
            return
        cpu_det = self.det
        try:
            bgr = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
            n_cpu = len(self._detect(bgr))
            self.det = det_gpu
            n_gpu = len(self._detect(bgr))
            log.info("Text detection: %d lines on the processor, %d on the graphics card", n_cpu, n_gpu)
        except Exception as exc:  # noqa: BLE001
            log.info("Text detection on the graphics card failed: %r", exc)
        finally:
            self.det = cpu_det

    # ------------------------------------------------------------------ API
    def recognize(self, img_bgra: np.ndarray, roi=None) -> list[OcrLine]:
        """roi (x, y, w, h): only the lines touching it are read (the others are just found)."""
        if self.device != "gpu" or not getattr(self, "_auto", False):
            return self._recognize(img_bgra, roi)
        t0 = time.perf_counter()
        lines = self._recognize(img_bgra, roi)
        self._watch_gpu((time.perf_counter() - t0) * 1000)
        return lines

    def _watch_gpu(self, ms: float) -> None:
        """A game uses the graphics card too: while it does, reading on the card can take
        seconds instead of milliseconds. After 2 slow reads in a row, go back to the processor."""
        limit = max(600.0, 2.5 * self.timings.get("cpu", 300.0))
        self._slow = getattr(self, "_slow", 0) + 1 if ms > limit else 0
        if self._slow >= 2:
            self.det, self.recs, self.det_input = self._cpu_state
            self.device = "cpu"
            self._auto = False
            log.warning("RapidOCR on the graphics card is slow right now (%.0f ms, busy with a game?): "
                        "switching to the processor", ms)

    def _recognize(self, img_bgra: np.ndarray, roi=None) -> list[OcrLine]:
        img = cv2.cvtColor(img_bgra, cv2.COLOR_BGRA2BGR)
        h, w = img.shape[:2]
        # small text: upscale before detecting (the boxes are scaled back later)
        scale = upscale_factor(w, h, 1200) if max(w, h) < 600 else 1.0
        if scale > 1.0:
            img = cv2.resize(img, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_CUBIC)
        boxes = self._detect(img)
        if roi is not None:      # reading is the slow part: skip the lines far from the area
            rx0, ry0 = roi[0] * scale, roi[1] * scale
            rx1, ry1 = (roi[0] + roi[2]) * scale, (roi[1] + roi[3]) * scale
            boxes = [b for b in boxes if b[:, 0].max() >= rx0 and b[:, 0].min() <= rx1
                     and b[:, 1].max() >= ry0 and b[:, 1].min() <= ry1]
        if not boxes:
            return []
        crops = [self._crop(img, b) for b in boxes]
        texts = self._read(crops)
        lines = []
        for box, (text, score, xs) in zip(boxes, texts):
            if score < self.text_score or not text.strip():
                continue
            x0, y0 = box[:, 0].min(), box[:, 1].min()
            x1, y1 = box[:, 0].max(), box[:, 1].max()
            words = self._words(text, xs, float(box[0, 0]), float(y0), float(y1 - y0), (x1 - x0) / max(len(text), 1))
            words = [(t, int(wx / scale), int(wy / scale), max(1, int(ww / scale)), max(1, int(wh / scale)))
                     for t, wx, wy, ww, wh in words]
            lines.append(OcrLine(text=text.strip(),
                                 x=int(x0 / scale), y=int(y0 / scale),
                                 w=max(1, int((x1 - x0) / scale)), h=max(1, int((y1 - y0) / scale)),
                                 words=words or None))
        return lines

    @staticmethod
    def _words(text: str, xs: list, left: float, top: float, height: float, char_w: float) -> list:
        """Groups letters into words with their approximate horizontal position."""
        words, cur, cx = [], "", []
        for ch, x in zip(text, xs):
            if ch == " ":
                if cur:
                    words.append((cur, cx))
                cur, cx = "", []
            else:
                cur += ch
                cx.append(x)
        if cur:
            words.append((cur, cx))
        out = []
        for w, cx in words:
            a = left + min(cx) - char_w * 0.5
            b = left + max(cx) + char_w * 0.5
            out.append((w, a, top, max(1.0, b - a), height))
        return out

    # ------------------------------------------------------------------ detection
    def _detect(self, img: np.ndarray) -> list[np.ndarray]:
        """Finds the text lines. The image is scaled so the text is about det_text_px tall for
        the detector (using the text height of the previous pass): big game text is shrunk,
        which makes this step 2-3 times faster, and small text is enlarged."""
        h, w = img.shape[:2]
        ratio = 1.0
        if self._text_h:
            ratio = min(2.0, max(0.6, self.det_text_px / self._text_h))
        boxes = self._detect_at(img, ratio)
        if not boxes and ratio < 1.0:            # the text got smaller: look again at full size
            boxes = self._detect_at(img, 1.0)
        if boxes:
            heights = sorted(float(np.linalg.norm(b[0] - b[3])) for b in boxes)
            self._text_h = heights[len(heights) // 2]
        return boxes

    def _detect_at(self, img: np.ndarray, ratio: float) -> list[np.ndarray]:
        h, w = img.shape[:2]
        if max(h, w) * ratio > self.det_limit_max:
            ratio = self.det_limit_max / max(h, w)
        rh = max(32, int(round(h * ratio / 32) * 32))
        rw = max(32, int(round(w * ratio / 32) * 32))
        resized = cv2.resize(img, (rw, rh), interpolation=cv2.INTER_AREA if ratio < 1 else cv2.INTER_LINEAR)
        x = (resized.astype(np.float32) / 255.0 - 0.5) / 0.5
        x = x.transpose(2, 0, 1)[None].astype(np.float32)
        pred = self.det.run(None, {self.det_input: x})[0][0, 0]

        mask = (pred > self.det_thresh).astype(np.uint8)
        mask = cv2.dilate(mask, np.ones((2, 2), np.uint8))
        contours, _ = cv2.findContours(mask * 255, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
        boxes = []
        for contour in contours[:1000]:
            rect = cv2.minAreaRect(contour)
            if min(rect[1]) < 3:
                continue
            score = self._box_score(pred, cv2.boxPoints(rect))
            if score < self.box_thresh:
                continue
            (cx, cy), (bw, bh), angle = rect
            area, perim = bw * bh, 2 * (bw + bh)
            d = area * self.unclip_ratio / max(perim, 1e-6)
            rect = ((cx, cy), (bw + 2 * d, bh + 2 * d), angle)
            if min(rect[1]) < 5:
                continue
            pts = cv2.boxPoints(rect)
            pts[:, 0] = np.clip(np.round(pts[:, 0] / rw * w), 0, w - 1)
            pts[:, 1] = np.clip(np.round(pts[:, 1] / rh * h), 0, h - 1)
            pts = self._order(pts)
            if np.linalg.norm(pts[0] - pts[1]) <= 3 or np.linalg.norm(pts[0] - pts[3]) <= 3:
                continue
            boxes.append(pts)
        boxes.sort(key=lambda b: (b[0, 1], b[0, 0]))
        return boxes

    @staticmethod
    def _box_score(pred: np.ndarray, pts: np.ndarray) -> float:
        h, w = pred.shape
        xmin = int(np.clip(np.floor(pts[:, 0].min()), 0, w - 1))
        xmax = int(np.clip(np.ceil(pts[:, 0].max()), 0, w - 1))
        ymin = int(np.clip(np.floor(pts[:, 1].min()), 0, h - 1))
        ymax = int(np.clip(np.ceil(pts[:, 1].max()), 0, h - 1))
        mask = np.zeros((ymax - ymin + 1, xmax - xmin + 1), dtype=np.uint8)
        shifted = pts.copy()
        shifted[:, 0] -= xmin
        shifted[:, 1] -= ymin
        cv2.fillPoly(mask, shifted.reshape(1, -1, 2).astype(np.int32), 1)
        return float(cv2.mean(pred[ymin:ymax + 1, xmin:xmax + 1], mask)[0])

    @staticmethod
    def _order(pts: np.ndarray) -> np.ndarray:
        xs = pts[np.argsort(pts[:, 0])]
        left = xs[:2][np.argsort(xs[:2, 1])]
        right = xs[2:][np.argsort(xs[2:, 1])]
        return np.array([left[0], right[0], right[1], left[1]], dtype=np.float32)

    @staticmethod
    def _crop(img: np.ndarray, pts: np.ndarray) -> np.ndarray:
        cw = int(max(np.linalg.norm(pts[0] - pts[1]), np.linalg.norm(pts[2] - pts[3])))
        ch = int(max(np.linalg.norm(pts[0] - pts[3]), np.linalg.norm(pts[1] - pts[2])))
        dst = np.float32([[0, 0], [cw, 0], [cw, ch], [0, ch]])
        m = cv2.getPerspectiveTransform(pts.astype(np.float32), dst)
        crop = cv2.warpPerspective(img, m, (cw, ch), borderMode=cv2.BORDER_REPLICATE, flags=cv2.INTER_CUBIC)
        if ch * 1.0 / max(cw, 1) >= 1.5:
            crop = np.rot90(crop)
        return crop

    # ------------------------------------------------------------------ recognition
    def _read(self, crops: list[np.ndarray]) -> list:
        if self.script != "auto":
            return self._recognize_crops(crops, self.recs[self.script])
        results = self._recognize_crops(crops, self.recs["latin"])
        # Chinese text read by the Latin/Cyrillic model comes out empty, very short for the
        # size of the box, or with low confidence: those lines are read again.
        retry = [i for i, (text, conf, _xs) in enumerate(results)
                 if self._doubtful(text, conf, crops[i])]
        if retry:
            again = self._recognize_crops([crops[i] for i in retry], self.recs["chinese"])
            for i, alt in zip(retry, again):
                text = results[i][0]
                alt_text = alt[0].replace(" ", "")
                cjk = len(_CJK.findall(alt_text))
                if alt_text and (cjk >= max(1, 0.3 * len(alt_text)) or not text.strip()):
                    results[i] = alt
        return results

    @staticmethod
    def _doubtful(text: str, conf: float, crop: np.ndarray) -> bool:
        chars = len(text.replace(" ", ""))
        ratio = crop.shape[1] / max(crop.shape[0], 1)
        return chars == 0 or conf < 0.8 or chars < 0.4 * ratio

    def _recognize_crops(self, crops: list[np.ndarray], rec: _Recognizer) -> list[tuple[str, float, list]]:
        results: list[tuple[str, float, list]] = [("", 0.0, [])] * len(crops)
        order = np.argsort([c.shape[1] / max(c.shape[0], 1) for c in crops])
        batch = 6
        for start in range(0, len(crops), batch):
            idx = order[start:start + batch]
            max_ratio = max([self.rec_w / self.rec_h] + [crops[i].shape[1] / max(crops[i].shape[0], 1) for i in idx])
            width = int(self.rec_h * max_ratio)
            tensor = np.zeros((len(idx), 3, self.rec_h, width), dtype=np.float32)
            for j, i in enumerate(idx):
                c = crops[i]
                ratio = c.shape[1] / max(c.shape[0], 1)
                rw = min(width, int(math.ceil(self.rec_h * ratio)))
                resized = cv2.resize(c, (max(1, rw), self.rec_h)).astype(np.float32)
                resized = (resized.transpose(2, 0, 1) / 255.0 - 0.5) / 0.5
                tensor[j, :, :, :rw] = resized
            preds = rec.session.run(None, {rec.input: tensor})[0]
            T = preds.shape[1]
            for j, i in enumerate(idx):
                c = crops[i]
                rw = min(width, int(math.ceil(self.rec_h * c.shape[1] / max(c.shape[0], 1))))
                # CTC column -> x inside the original crop
                col_to_x = (width / T) * (c.shape[1] / max(rw, 1))
                results[i] = self._ctc_decode(preds[j], rec.chars, col_to_x)
        return results

    @staticmethod
    def _ctc_decode(pred: np.ndarray, charset: list, col_to_x: float = 1.0):
        ids = pred.argmax(axis=1)
        probs = pred.max(axis=1)
        keep = np.ones(len(ids), dtype=bool)
        keep[1:] = ids[1:] != ids[:-1]
        keep &= ids != 0
        cols = np.nonzero(keep)[0]
        chars, xs = [], []
        for col in cols:
            if ids[col] < len(charset):
                chars.append(charset[ids[col]])
                xs.append((col + 0.5) * col_to_x)
        conf = float(np.mean(probs[keep])) if keep.any() else 0.0
        return "".join(chars), conf, xs

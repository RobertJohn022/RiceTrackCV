"""
vision.py
----------
Computer-vision module for RiceTrack.

Color-analysis policy (restored from the November build):
    - Vegetation segmentation: Excess Green (ExG = 2G - R - B) thresholded
      with Otsu, then limited to pixels with HSV Saturation >= 40 and
      HSV Value between 12 and 250. A 5x5 open/close removes speckle.
    - Median HSV Hue is the primary leaf-color statistic because it is less
      sensitive than the mean to glare, shadow and other atypical pixels.
    - Median CIELAB L*, a*, b* are computed as supporting descriptors. They
      are stored for later validation/calibration but do not decide the
      classification.

The Hue standards in common.py (STANDARDS["hue"]) are the single source of
truth for the healthy band. They are read at call time so a change made on
the Standards tab applies to the next evaluation without a restart.

The YOLO scene alert (humans / objects / plants) is kept from the newer
branch; it does not affect the health classification.
"""

from dataclasses import dataclass, field
import os
import threading
from typing import TypedDict

import cv2
import numpy as np
from PySide6.QtGui import QImage, QPixmap

from common import STANDARDS

# Segmentation thresholds informed by the preliminary LCC image test.
MIN_HSV_VALUE = 12
MIN_HSV_SATURATION = 40
MAX_HSV_VALUE = 250

MIN_VEGETATION_COVERAGE_PCT = 3.0

_HEALTHY_LO, _HEALTHY_HI = STANDARDS["hue"]
IDEAL_HUE = (_HEALTHY_LO + _HEALTHY_HI) / 2


def lcc_table() -> list[tuple[float, float, str, str, str]]:
    """Hue bands (OpenCV 0-179) for LCC panels 2-5, built from the current standard.

    Each band is lo <= hue < hi, so a median such as 41.5 is never left
    between two panels, and the healthy band always wins over Panel 3.
    """
    lo, hi = STANDARDS["hue"]
    return [
        (30, 42, "Panel 2 - Yellowish", "yellowish", "Needs Inspection"),
        (42, lo, "Panel 3 - Light Green", "light green", "Needs Inspection"),
        (lo, hi + 1, "Panel 4 - Healthy Green", "healthy green", "Healthy"),
        (hi + 1, 86, "Panel 5 - Dark Green", "dark green", "Needs Inspection"),
    ]


# Kept for code that reads the table directly (values reflect startup standards).
LCC_TABLE = lcc_table()


class LCCReference(TypedDict):
    panel_num: int
    panel: str
    tone: str
    status: str
    hsv: tuple[float, float, float]
    lab: tuple[float, float, float]
    bgr: tuple[int, int, int]


# Reference readings of the IRRI 4-panel chart (OpenCV 8-bit HSV / Lab).
# Used only by pdf_manuals.py for the calibration table; the classifier
# above does not snap to these values.
IRRI_LCC_REFERENCES: list[LCCReference] = [
    {"panel_num": 2, "panel": "Panel 2 - Yellowish", "tone": "yellowish",
     "status": "Needs Inspection", "hsv": (35.0, 202.0, 122.0),
     "lab": (123.0, 108.0, 175.0), "bgr": (25, 122, 105)},
    {"panel_num": 3, "panel": "Panel 3 - Light Green", "tone": "light green",
     "status": "Needs Inspection", "hsv": (38.0, 175.0, 93.0),
     "lab": (94.0, 111.0, 161.0), "bgr": (29, 93, 76)},
    {"panel_num": 4, "panel": "Panel 4 - Healthy Green", "tone": "healthy green",
     "status": "Healthy", "hsv": (39.0, 147.0, 66.0),
     "lab": (66.0, 116.0, 149.0), "bgr": (28, 66, 54)},
    {"panel_num": 5, "panel": "Panel 5 - Dark Green", "tone": "dark green",
     "status": "Needs Inspection", "hsv": (46.0, 119.0, 41.0),
     "lab": (38.0, 120.0, 138.0), "bgr": (22, 41, 30)},
]


class NoVegetationDetected(Exception):
    """Raised when too little of the frame reads as leaf/canopy."""


@dataclass
class HealthResult:
    coverage_pct: float
    mean_hue: float
    median_hue: float
    lab_l: float
    lab_a: float
    lab_b: float
    panel: str
    tone: str
    status: str
    mask: np.ndarray
    # Fields the web app and desktop tab still read. The 4-panel chart
    # auto-detection was removed, so these keep their defaults.
    matched_panel_num: int = 0
    delta_e: float = 0.0
    is_lcc_chart: bool = False
    detected_panels: list = field(default_factory=list)
    is_plant_verified: bool = True


def segment_vegetation(img_bgr: np.ndarray) -> np.ndarray:
    """Isolate rice/leaf pixels from sky, soil, dikes, and signage."""
    b, g, r = cv2.split(img_bgr.astype(np.float32))
    exg = 2 * g - r - b
    if float(exg.max() - exg.min()) < 1.0:
        # Flat image (e.g. lens cap on): nothing to threshold.
        return np.zeros(img_bgr.shape[:2], dtype=np.uint8)
    exg_norm = cv2.normalize(exg, None, 0, 255, cv2.NORM_MINMAX).astype(np.uint8)
    _, mask = cv2.threshold(exg_norm, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    mask = cv2.bitwise_and(mask, cv2.inRange(hsv[:, :, 1], MIN_HSV_SATURATION, 255))
    mask = cv2.bitwise_and(mask, cv2.inRange(hsv[:, :, 2], MIN_HSV_VALUE, MAX_HSV_VALUE))

    kernel = np.ones((5, 5), np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    return mask


def classify_hue(hue: float) -> tuple[str, str, str]:
    """Map the median Hue to the LCC bands."""
    for lo, hi, panel, tone, status in lcc_table():
        if lo <= hue < hi:
            return panel, tone, status
    return "Out of range", "out of range", "Needs Inspection"


def _panel_number(panel: str) -> int:
    parts = panel.split()
    return int(parts[1]) if len(parts) > 1 and parts[0] == "Panel" and parts[1].isdigit() else 0


def classify_lcc(hue: float, *_lab) -> tuple[str, str, str, int, float]:
    """Compatibility wrapper: (panel, tone, status, panel_num, delta_e=0)."""
    panel, tone, status = classify_hue(hue)
    return panel, tone, status, _panel_number(panel), 0.0


def evaluate(img_bgr: np.ndarray) -> HealthResult:
    """Run segmentation, robust Hue extraction, and classification."""
    mask = segment_vegetation(img_bgr)
    vegetation = mask > 0
    coverage_pct = float(np.count_nonzero(vegetation)) / mask.size * 100.0

    if coverage_pct < MIN_VEGETATION_COVERAGE_PCT:
        raise NoVegetationDetected(
            f"Only {coverage_pct:.1f}% of the frame reads as vegetation. "
            "Point the camera at the rice canopy and try again."
        )

    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)

    hues = hsv[:, :, 0][vegetation].astype(np.float32)
    lab_pixels = lab[vegetation].astype(np.float32)

    mean_hue = float(np.mean(hues))
    median_hue = float(np.median(hues))
    lab_l, lab_a, lab_b = (float(v) for v in np.median(lab_pixels, axis=0))

    panel, tone, status = classify_hue(median_hue)

    return HealthResult(
        coverage_pct=coverage_pct,
        mean_hue=mean_hue,
        median_hue=median_hue,
        lab_l=lab_l,
        lab_a=lab_a,
        lab_b=lab_b,
        panel=panel,
        tone=tone,
        status=status,
        mask=mask,
        matched_panel_num=_panel_number(panel),
    )


def overlay_mask(img_bgr: np.ndarray, mask: np.ndarray, alpha: float = 0.45,
                 result: HealthResult | None = None) -> np.ndarray:
    """Blend a red highlight over segmented pixels for visual QA.

    `result` is accepted for compatibility with callers and is not used.
    """
    overlay = img_bgr.copy()
    overlay[mask > 0] = (0, 0, 255)
    return cv2.addWeighted(img_bgr, 1 - alpha, overlay, alpha, 0)


# ---------------------------------------------------------------------------
# Scene alert: humans / objects / plants (YOLOv8n). Independent of health.
# ---------------------------------------------------------------------------
YOLO_MODEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "yolov8n.pt")
YOLO_CONF = 0.40
YOLO_IMGSZ = 320
PERSON_CLASS_ID = 0
PLANT_CLASS_NAMES = {"potted plant", "broccoli"}

_yolo_model = None
_yolo_failed = False
_yolo_lock = threading.Lock()


@dataclass
class SceneDetection:
    label: str
    category: str  # "human" | "object" | "plant"
    confidence: float
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2


@dataclass
class SceneAlert:
    humans: list[SceneDetection] = field(default_factory=list)
    objects: list[SceneDetection] = field(default_factory=list)
    plants: list[SceneDetection] = field(default_factory=list)
    plant_coverage_pct: float = 0.0
    detector_ready: bool = True

    @property
    def has_human(self) -> bool:
        return bool(self.humans)

    @property
    def has_objects(self) -> bool:
        return bool(self.objects)

    @property
    def has_plants(self) -> bool:
        return bool(self.plants) or self.plant_coverage_pct >= MIN_VEGETATION_COVERAGE_PCT

    @property
    def level(self) -> str:
        """red = human, orange = objects, green = plants only, gray = nothing."""
        if self.has_human:
            return "red"
        if self.has_objects:
            return "orange"
        if self.has_plants:
            return "green"
        return "gray"

    @property
    def message(self) -> str:
        parts: list[str] = []
        if self.has_human:
            parts.append(f"Person in view ({len(self.humans)})")
        if self.has_objects:
            names: dict[str, int] = {}
            for o in self.objects:
                names[o.label] = names.get(o.label, 0) + 1
            parts.append("Object: " + ", ".join(f"{n} x {k}" if n > 1 else k for k, n in names.items()))
        if self.has_plants:
            parts.append(f"Plants: {self.plant_coverage_pct:.0f}% of frame")
        if not parts:
            return "Nothing detected"
        if not self.detector_ready:
            parts.append("(object detector offline)")
        return " | ".join(parts)


def _get_yolo():
    """Lazy-load YOLOv8n once; returns None if ultralytics/model is unavailable."""
    global _yolo_model, _yolo_failed
    if _yolo_model is not None or _yolo_failed:
        return _yolo_model
    try:
        from ultralytics import YOLO  # heavy import, deferred
        _yolo_model = YOLO(YOLO_MODEL_PATH if os.path.exists(YOLO_MODEL_PATH) else "yolov8n.pt")
    except Exception:
        _yolo_failed = True
        _yolo_model = None
    return _yolo_model


def detect_scene(img_bgr: np.ndarray, plant_mask: np.ndarray | None = None) -> SceneAlert:
    """Sort what is in front of the camera into humans, objects, and plants."""
    alert = SceneAlert()

    if plant_mask is None:
        try:
            plant_mask = segment_vegetation(img_bgr)
        except Exception:
            plant_mask = None
    if plant_mask is not None and plant_mask.size:
        alert.plant_coverage_pct = float(np.count_nonzero(plant_mask)) / plant_mask.size * 100.0

    model = _get_yolo()
    if model is None:
        alert.detector_ready = False
        return alert

    try:
        with _yolo_lock:
            res = model.predict(img_bgr, imgsz=YOLO_IMGSZ, conf=YOLO_CONF, verbose=False)[0]
    except Exception:
        alert.detector_ready = False
        return alert

    names = res.names
    boxes = res.boxes
    if boxes is not None:
        for box in boxes:
            cls_id = int(box.cls[0])
            conf = float(box.conf[0])
            x1, y1, x2, y2 = (int(v) for v in box.xyxy[0].tolist())
            label = str(names.get(cls_id, cls_id))
            if cls_id == PERSON_CLASS_ID:
                alert.humans.append(SceneDetection(label, "human", conf, (x1, y1, x2, y2)))
            elif label in PLANT_CLASS_NAMES:
                alert.plants.append(SceneDetection(label, "plant", conf, (x1, y1, x2, y2)))
            else:
                alert.objects.append(SceneDetection(label, "object", conf, (x1, y1, x2, y2)))
    return alert


_ALERT_COLORS_BGR = {
    "human": (60, 60, 255),
    "object": (40, 180, 255),
    "plant": (80, 220, 90),
}


def draw_scene_alert(img_bgr: np.ndarray, alert: SceneAlert | None) -> np.ndarray:
    """Draw labelled boxes for humans/objects/plants and a bottom status strip."""
    if alert is None:
        return img_bgr
    out = img_bgr.copy()
    h, w = out.shape[:2]

    for det in alert.humans + alert.objects + alert.plants:
        color = _ALERT_COLORS_BGR[det.category]
        x1, y1, x2, y2 = det.bbox
        cv2.rectangle(out, (x1, y1), (x2, y2), color, 2)
        tag = f"{det.label} {det.confidence * 100:.0f}%"
        (tw, th), _ = cv2.getTextSize(tag, cv2.FONT_HERSHEY_SIMPLEX, 0.45, 1)
        ty = max(th + 6, y1)
        cv2.rectangle(out, (x1, ty - th - 6), (x1 + tw + 8, ty), color, -1)
        cv2.putText(out, tag, (x1 + 4, ty - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (15, 15, 15), 1, cv2.LINE_AA)

    strip_colors = {"red": (40, 40, 200), "orange": (20, 120, 200), "green": (40, 120, 40), "gray": (50, 50, 50)}
    strip_h = 26
    cv2.rectangle(out, (0, h - strip_h), (w, h), strip_colors[alert.level], -1)
    cv2.putText(out, alert.message, (10, h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
    return out


def encode_thumbnail(img_bgr: np.ndarray, max_dim: int = 480) -> bytes:
    """Downscale and JPEG-encode a photo before it is stored in SQLite."""
    h, w = img_bgr.shape[:2]
    scale = min(1.0, max_dim / max(h, w))
    if scale < 1.0:
        img_bgr = cv2.resize(img_bgr, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return buf.tobytes() if ok else b""


def cv_to_qpixmap(img_bgr: np.ndarray) -> QPixmap:
    """Convert an OpenCV BGR ndarray into a QPixmap for display."""
    rgb = np.ascontiguousarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB))
    h, w, ch = rgb.shape
    qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())

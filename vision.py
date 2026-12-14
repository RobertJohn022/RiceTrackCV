"""
vision.py
----------
Computer-vision module for RiceTrack.

What this module does, and what it does not do:
    - Vegetation segmentation: Excess Green (ExG = 2G - R - B) thresholded
      with Otsu, then limited to pixels with HSV Saturation >= 40 and
      HSV Value between 12 and 250. A 5x5 open/close removes speckle.
    - Median HSV Hue is the primary leaf-color statistic because it is less
      sensitive than the mean to glare, shadow and other atypical pixels.
      The median hue alone decides the Leaf Color Chart panel.
    - Median CIELAB L*, a*, b* and the Dark Green Color Index are recorded as
      supporting descriptors only. Nothing here compares colors by CIELAB
      distance (delta E) and nothing here decides the panel from them.
    - There is no species or "is this really a plant" check. Any green pixel
      that passes the thresholds above is counted as canopy, so weeds and
      green objects in frame are counted too. The 3% coverage floor only
      rejects frames with almost no green in them.

The Hue standards in common.py (STANDARDS["hue"]) are the single source of
truth for the healthy band. They are read at call time so a change made on
the Standards tab applies to the next evaluation without a restart.

"""

from dataclasses import dataclass
import math
from typing import TypedDict

import cv2
import numpy as np
from PySide6.QtGui import QImage, QPixmap

from common import classify_hue_bands, lcc_bands

# Segmentation thresholds informed by the preliminary LCC image test.
MIN_HSV_VALUE = 12
MIN_HSV_SATURATION = 40
MAX_HSV_VALUE = 250

MIN_VEGETATION_COVERAGE_PCT = 3.0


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
    {"panel_num": 3, "panel": "Panel 3 - Yellow Green", "tone": "yellow green",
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
    """One evaluated photo. `panel`, `tone` and `status` come from the median
    hue alone; the Lab values and the DGCI are recorded for analysis only."""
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
    # Median Dark Green Color Index of the leaf pixels (0-1, higher = darker
    # green). Logged for validation; classification still uses hue.
    dgci: float = 0.0


def dgci_values(hsv_pixels: np.ndarray) -> np.ndarray:
    """Dark Green Color Index per pixel (Karcher & Richardson, 2003).

    DGCI = [(H - 60)/60 + (1 - S) + (1 - B)] / 3, with H in degrees and S, B
    in 0-1. OpenCV stores H as 0-179 (degrees / 2) and S, V as 0-255.
    Darker, less saturated green gives a higher value; it steps evenly across
    the Leaf Color Chart panels where hue alone does not.
    """
    px = hsv_pixels.reshape(-1, 3).astype(np.float32)
    h_deg = px[:, 0] * 2.0
    s = px[:, 1] / 255.0
    b = px[:, 2] / 255.0
    return ((h_deg - 60.0) / 60.0 + (1.0 - s) + (1.0 - b)) / 3.0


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
    """Map the median Hue to the current variety's LCC panels (healthy first)."""
    return classify_hue_bands(hue, lcc_bands())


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
    dgci = float(np.median(dgci_values(hsv[vegetation])))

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
        dgci=dgci,
    )


def overlay_mask(img_bgr: np.ndarray, mask: np.ndarray, alpha: float = 0.45) -> np.ndarray:
    """Blend a red highlight over the segmented pixels, so the saved copy shows
    which pixels the leaf-colour and height figures were measured from."""
    overlay = img_bgr.copy()
    overlay[mask > 0] = (0, 0, 255)
    return cv2.addWeighted(img_bgr, 1 - alpha, overlay, alpha, 0)


# ---------------------------------------------------------------------------
# Plant height from a side view of the crop row
# ---------------------------------------------------------------------------
# Vertical field of view of the fitted camera, used to turn image rows into
# angles. Raspberry Pi Camera Module V2.1 (Sony IMX219): 62.2 x 48.8 degrees.
# Camera Module 3 standard lens: 66 x 41 degrees. Both assume the full sensor
# is used; esp32_hardware.ESP32Camera picks a full-view sensor mode and
# reports the real value for its model, which live captures use instead.
CAMERA_VFOV_DEG = 48.8
CAMERA_VFOV_BY_SENSOR = {"imx219": 48.8, "imx708": 41.0}
# Downward tilt of the camera on its mount; 0 means the optical axis is level.
CAMERA_TILT_DEG = 0.0
HEIGHT_MIN_COLUMNS_PCT = 20.0          # share of image columns that must show canopy
HEIGHT_TOP_CUT_PCT = 20.0              # canopy at the top edge in more columns = top out of frame
HEIGHT_LOW_PCT, HEIGHT_HIGH_PCT = 5.0, 95.0   # "min" and "max" ignore stray leaves


@dataclass
class HeightResult:
    avg_cm: float | None
    min_cm: float | None
    max_cm: float | None
    window_cm: tuple[float, float]   # lowest and highest height in view at the crop distance
    cm_per_px: float                 # vertical scale at the image centre
    columns: int                     # image columns that contributed
    reason: str = ""                 # why nothing was measured, when nothing was

    @property
    def measured(self) -> bool:
        return self.avg_cm is not None


def _focal_px(image_height: int, vfov_deg: float) -> float:
    return (image_height / 2.0) / math.tan(math.radians(vfov_deg) / 2.0)


def row_height_cm(rows, image_height: int, camera_height_m: float, distance_m: float,
                  vfov_deg: float = CAMERA_VFOV_DEG, tilt_deg: float = CAMERA_TILT_DEG) -> np.ndarray:
    """Height above the ground, in cm, of the point at `distance_m` seen through image rows.

    Pinhole model: a row v is at angle tilt + atan((v - cy) / f) below the
    horizontal, so the point it shows at horizontal distance D is at
    height = camera_height - D * tan(angle). With a level camera this is the
    "ground baseline plus fixed cm-per-pixel ratio" method, with the ratio D / f.
    """
    f = _focal_px(image_height, vfov_deg)
    cy = image_height / 2.0
    angle = math.radians(tilt_deg) + np.arctan((np.asarray(rows, dtype=np.float64) + 0.5 - cy) / f)
    return (camera_height_m - distance_m * np.tan(angle)) * 100.0


def _median_smooth(values: np.ndarray, k: int) -> np.ndarray:
    if k <= 1 or values.size < k:
        return values
    padded = np.pad(values, k // 2, mode="edge")
    return np.median(np.lib.stride_tricks.sliding_window_view(padded, k), axis=1)


def estimate_canopy_height(mask: np.ndarray, camera_height_m: float, distance_m: float,
                           vfov_deg: float = CAMERA_VFOV_DEG,
                           tilt_deg: float = CAMERA_TILT_DEG,
                           base_offset_m: float = 0.0) -> HeightResult:
    """Average, minimum and maximum plant height of the crop row in view.

    1. For every image column that contains leaf pixels (the vegetation mask
       from segment_vegetation), take the topmost leaf pixel: the canopy top.
    2. Smooth that profile with a narrow median filter so one noisy column
       cannot set the result.
    3. Convert each canopy-top row to centimetres with row_height_cm().
    4. Report the mean as the average, and the 5th / 95th percentiles as the
       minimum / maximum, so a single stray leaf tip or speck is ignored.

    Mount the camera level and LOWER than the plant tops, facing the row from
    the side. Then each row behind the first one appears lower in the image
    than the first row (it is further away), so the topmost leaf pixel in each
    column belongs to the first row, with sky behind it. With the camera above
    the canopy the opposite happens: rows further back sit higher in the image
    and read as taller plants. That case is refused (step 5).

    base_offset_m: how far the soil (or water) the plants stand in is BELOW
    the ground the rover and camera height are measured from. Heights are
    measured from the plant base, so this is added to the geometric height.
    """
    h, w = mask.shape[:2]
    lo_cm, hi_cm = (float(v) for v in row_height_cm([h - 1, 0], h, camera_height_m,
                                                     distance_m, vfov_deg, tilt_deg))
    offset_cm = base_offset_m * 100.0
    window = (round(lo_cm + offset_cm, 1), round(hi_cm + offset_cm, 1))
    cm_per_px = distance_m * 100.0 / _focal_px(h, vfov_deg)

    veg = mask > 0
    cols = np.flatnonzero(veg.any(axis=0))

    def unmeasured(reason: str) -> HeightResult:
        return HeightResult(None, None, None, window, cm_per_px, int(cols.size), reason)

    if cols.size < w * HEIGHT_MIN_COLUMNS_PCT / 100.0:
        return unmeasured("Too little of the crop row is in view to measure height.")

    top = veg.argmax(axis=0)[cols].astype(np.float64)    # first leaf pixel from the top
    if np.mean(top == 0) * 100.0 > HEIGHT_TOP_CUT_PCT:
        return unmeasured(f"The canopy runs past the top of the frame (above {hi_cm:.0f} cm).")

    top = _median_smooth(top, max(5, (w // 200) | 1))
    heights = row_height_cm(top, h, camera_height_m, distance_m, vfov_deg, tilt_deg)
    heights = heights[np.isfinite(heights)]

    # 5. The canopy must stand above the camera (see the docstring).
    #    Both numbers are from the rover's ground.
    if heights.size and float(np.median(heights)) <= camera_height_m * 100.0:
        return unmeasured(
            f"The canopy reads lower than the camera ({camera_height_m * 100:.0f} cm), so rows "
            "behind the first one would look taller. Lower the camera below the plant tops.")

    heights = heights + offset_cm          # from the plant base, not the rover's ground
    heights = heights[heights > 0]
    if heights.size == 0:
        return unmeasured("The camera height and distance give no valid heights.")

    return HeightResult(
        avg_cm=round(float(np.mean(heights)), 1),
        min_cm=round(float(np.percentile(heights, HEIGHT_LOW_PCT)), 1),
        max_cm=round(float(np.percentile(heights, HEIGHT_HIGH_PCT)), 1),
        window_cm=window,
        cm_per_px=cm_per_px,
        columns=int(heights.size),
    )


# ---------------------------------------------------------------------------
# Leaf Color Chart calibration: hue bands from a photo of the physical chart
# ---------------------------------------------------------------------------
class LccCalibrationError(ValueError):
    """The photo does not show four separable LCC panels."""


def calibrate_lcc(img_bgr: np.ndarray, current_bands: dict | None = None) -> dict:
    """Measure the four panels of a photographed LCC and suggest hue bands.

    The chart should lie flat on white paper, fill most of the frame, in shade
    or overcast light, photographed with the rover camera at its field
    settings. Panels are numbered by lightness (lightest = Panel 2, darkest =
    Panel 5), so the chart's orientation in the photo does not matter.

    Each boundary between neighbouring panels is the midpoint of their median
    hues. The outer edges keep the current band if it is wider, so leaves
    yellower than Panel 2 or darker than Panel 5 still land in a panel.
    """
    hsv = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2LAB)
    raw = cv2.inRange(hsv, np.array([20, 30, 12]), np.array([90, 255, 255]))
    raw = cv2.morphologyEx(raw, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    contours, _ = cv2.findContours(raw, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = img_bgr.shape[0] * img_bgr.shape[1] * 0.01
    regions = sorted((c for c in contours if cv2.contourArea(c) > min_area),
                     key=cv2.contourArea, reverse=True)
    if len(regions) < 4:
        raise LccCalibrationError(
            f"Found {len(regions)} chart panel{'s' if len(regions) != 1 else ''}, need 4. "
            "Lay the chart flat on white paper, fill the frame and avoid glare.")

    side = max(3, int(min(img_bgr.shape[:2]) * 0.01)) | 1
    erode = np.ones((side, side), np.uint8)
    panels = []
    for cnt in regions[:4]:
        single = np.zeros(raw.shape, np.uint8)
        cv2.drawContours(single, [cnt], -1, 255, thickness=cv2.FILLED)
        single = cv2.erode(single, erode, iterations=2)    # keep away from the edges
        px = single > 0
        if np.count_nonzero(px) < 50:
            raise LccCalibrationError("A chart panel is too small in the photo. Move closer.")
        hues = hsv[:, :, 0][px].astype(np.float32)
        panels.append({
            "hue": float(np.median(hues)),
            "hue_iqr": [float(v) for v in np.percentile(hues, [25, 75])],
            "hue_p5_p95": [float(v) for v in np.percentile(hues, [5, 95])],
            "lightness": float(np.median(lab[:, :, 0][px])) * 100.0 / 255.0,
        })
    panels.sort(key=lambda p: -p["lightness"])          # lightest first
    for n, p in zip((2, 3, 4, 5), panels):
        p["panel"] = n
    by = {p["panel"]: p for p in panels}

    for n in (2, 3, 4):
        if by[n + 1]["hue"] <= by[n]["hue"]:
            raise LccCalibrationError(
                f"Panels {n} and {n + 1} have the same or reversed hue "
                f"({by[n]['hue']:.0f} and {by[n + 1]['hue']:.0f}), so hue cannot separate them "
                "in this photo. Retake it in even light.")

    cuts = {n: int(math.floor((by[n]["hue"] + by[n + 1]["hue"]) / 2.0)) for n in (2, 3, 4)}
    cur = current_bands or {}
    p2_lo = int(math.floor(by[2]["hue_p5_p95"][0]))
    p5_hi = int(math.ceil(by[5]["hue_p5_p95"][1]))
    if 2 in cur:
        p2_lo = min(p2_lo, int(cur[2][0]))
    if 5 in cur:
        p5_hi = max(p5_hi, int(cur[5][1]))
    bands = {2: [max(0, min(p2_lo, cuts[2])), cuts[2]],
             3: [cuts[2] + 1, cuts[3]],
             4: [cuts[3] + 1, cuts[4]],
             5: [cuts[4] + 1, min(179, max(p5_hi, cuts[4] + 1))]}

    warnings = []
    for n in (2, 3, 4):
        if bands[n][0] > bands[n][1]:
            raise LccCalibrationError(
                f"Panel {n} gets no whole-number hue of its own "
                f"(panel hues {by[n]['hue']:.0f} and {by[n + 1]['hue']:.0f}). Retake the photo.")
        if by[n]["hue_iqr"][1] >= by[n + 1]["hue_iqr"][0]:
            warnings.append(f"Panels {n} and {n + 1} overlap in hue; expect some mix-ups between them.")
    return {"panels": panels, "bands": {str(n): b for n, b in bands.items()}, "warnings": warnings}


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

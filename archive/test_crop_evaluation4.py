import sys
import cv2
import numpy as np
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
    QVBoxLayout,
    QLabel,
    QPushButton,
    QFileDialog,
    QScrollArea,
)
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtCore import Qt

# LCC calibration (version 4).
# - Same segmentation as version 3: panels are found left to right and
#   numbered 2, 3, 4, 5 to match the chart.
# - Adds the Dark Green Color Index (DGCI, Karcher & Richardson 2003) and
#   CIELAB in true units, because hue alone barely separates Panels 3 and 4.
# - Suggests thresholds: the boundary between two panels is the midpoint of
#   their medians. The hue bands can be typed into the Standards tab.
# - For real calibration, photograph the physical LCC with the rover camera
#   in the field, at the time of day captures are taken. A chart image from
#   a website is not a reference for the rover camera's colours.

PANEL_NAMES = {2: "Yellowish", 3: "Yellow Green", 4: "Healthy Green", 5: "Dark Green"}


def dgci(hsv_pixels):
    """Dark Green Color Index per pixel: [(H - 60)/60 + (1 - S) + (1 - B)] / 3,
    with H in degrees and S, B in 0-1. OpenCV stores H / 2 and S, V as 0-255."""
    px = hsv_pixels.reshape(-1, 3).astype(np.float32)
    return ((px[:, 0] * 2.0 - 60.0) / 60.0 + (1.0 - px[:, 1] / 255.0)
            + (1.0 - px[:, 2] / 255.0)) / 3.0


def analyse_lcc(image):
    """Segment the four LCC panels and return one stats dict per panel, plus the mask."""
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    lab = cv2.cvtColor(image, cv2.COLOR_BGR2LAB)

    # Preliminary demo thresholds from the LCC test (unchanged from version 3).
    raw_mask = cv2.inRange(hsv, np.array([25, 30, 12]), np.array([85, 255, 255]))
    cleaned = cv2.morphologyEx(
        raw_mask, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))

    contours, _ = cv2.findContours(cleaned, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_area = image.shape[0] * image.shape[1] * 0.015
    panels = sorted((c for c in contours if cv2.contourArea(c) > min_area),
                    key=lambda c: cv2.boundingRect(c)[0])

    final_mask = np.zeros_like(cleaned)
    erode = cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15))
    stats = []
    for idx, cnt in enumerate(panels):
        single = np.zeros_like(cleaned)
        cv2.drawContours(single, [cnt], -1, 255, thickness=cv2.FILLED)
        single = cv2.erode(single, erode, iterations=2)
        final_mask = cv2.bitwise_or(final_mask, single)

        p_hsv = hsv[single > 0]
        p_lab = lab[single > 0].astype(np.float32)
        if p_hsv.size == 0:
            continue
        hues = p_hsv[:, 0].astype(np.float32)
        d = dgci(p_hsv)
        l8, a8, b8 = np.median(p_lab, axis=0)
        stats.append({
            "panel": idx + 2,                    # LCC numbering: 2, 3, 4, 5
            "hue": float(np.median(hues)),
            "hue_iqr": tuple(float(v) for v in np.percentile(hues, [25, 75])),
            "hue_p5_p95": tuple(float(v) for v in np.percentile(hues, [5, 95])),
            "sat": float(np.median(p_hsv[:, 1])),
            "val": float(np.median(p_hsv[:, 2])),
            "dgci": float(np.median(d)),
            "dgci_iqr": tuple(float(v) for v in np.percentile(d, [25, 75])),
            # OpenCV 8-bit Lab -> true CIELAB: L* = L * 100/255, a* = a - 128, b* = b - 128
            "lab": (float(l8) * 100.0 / 255.0, float(a8) - 128.0, float(b8) - 128.0),
            "lab_8bit": (float(l8), float(a8), float(b8)),
        })
    return stats, final_mask


def _overlaps(a, b):
    return a[1] >= b[0]          # a's upper quartile reaches b's lower quartile


def suggest_thresholds(stats):
    """Midpoint boundaries between neighbouring panels, for hue and for DGCI.

    Returns hue bands as whole numbers ready for the Standards tab, the DGCI
    boundaries, and warnings wherever two panels' middle 50% overlap, which
    means that metric cannot tell those two panels apart reliably.
    """
    by = {s["panel"]: s for s in stats}
    if sorted(by) != [2, 3, 4, 5]:
        return None
    hue_cut = {n: (by[n]["hue"] + by[n + 1]["hue"]) / 2.0 for n in (2, 3, 4)}
    dgci_cut = {n: (by[n]["dgci"] + by[n + 1]["dgci"]) / 2.0 for n in (2, 3, 4)}

    edges = [int(np.floor(by[2]["hue_p5_p95"][0])),
             int(np.floor(hue_cut[2])), int(np.floor(hue_cut[3])), int(np.floor(hue_cut[4])),
             int(np.ceil(by[5]["hue_p5_p95"][1]))]
    bands = {2: (edges[0], edges[1]), 3: (edges[1] + 1, edges[2]),
             4: (edges[2] + 1, edges[3]), 5: (edges[3] + 1, max(edges[4], edges[3] + 1))}

    warnings = []
    for n in (2, 3, 4):
        if _overlaps(by[n]["hue_iqr"], by[n + 1]["hue_iqr"]):
            warnings.append(f"Hue: Panels {n} and {n + 1} overlap "
                            f"({by[n]['hue_iqr'][0]:.0f}-{by[n]['hue_iqr'][1]:.0f} vs "
                            f"{by[n + 1]['hue_iqr'][0]:.0f}-{by[n + 1]['hue_iqr'][1]:.0f}).")
        if _overlaps(by[n]["dgci_iqr"], by[n + 1]["dgci_iqr"]):
            warnings.append(f"DGCI: Panels {n} and {n + 1} overlap.")
    for n, (lo, hi) in bands.items():
        if lo > hi:
            warnings.append(f"Hue: Panel {n} has no whole-number hue of its own.")
    return {"hue_bands": bands, "hue_cut": hue_cut, "dgci_cut": dgci_cut, "warnings": warnings}


class LccSegmentAnalysis(QWidget):
    def __init__(self, default_image_path="images/lcc.jpg"):
        super().__init__()
        self.setWindowTitle("Leaf Color Chart - Calibration")
        self.resize(760, 920)

        main_layout = QVBoxLayout(self)
        self.img_label = QLabel()
        self.img_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        main_layout.addWidget(self.img_label)

        upload_btn = QPushButton("Select Image")
        upload_btn.setFixedHeight(40)
        upload_btn.clicked.connect(self._upload_image)
        main_layout.addWidget(upload_btn)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.stats_label = QLabel()
        self.stats_label.setTextFormat(Qt.TextFormat.RichText)
        self.stats_label.setWordWrap(True)
        self.scroll.setWidget(self.stats_label)
        main_layout.addWidget(self.scroll)

        self.process_and_display(default_image_path)

    def process_and_display(self, file_path):
        image = cv2.imread(file_path)
        if image is None:
            self.img_label.setText(f"Could not load image at '{file_path}'.")
            self.stats_label.setText("")
            return

        stats, final_mask = analyse_lcc(image)
        if not stats:
            self.stats_label.setText(
                "<p>No LCC panels detected. Check the HSV bounds or image quality.</p>")
        else:
            self.stats_label.setText(self._report_html(stats))

        segmented = cv2.bitwise_and(image, image, mask=final_mask)
        rgb = cv2.cvtColor(segmented, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        q_img = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888)
        self.img_label.setPixmap(QPixmap.fromImage(q_img).scaledToHeight(
            350, Qt.TransformationMode.SmoothTransformation))

    @staticmethod
    def _report_html(stats):
        html = "<h2>LCC Calibration</h2>"
        for s in stats:
            L, a, b = s["lab"]
            html += (
                f"<b>PANEL {s['panel']} · {PANEL_NAMES.get(s['panel'], '')}</b><br>"
                f"Median hue {s['hue']:.1f} (IQR {s['hue_iqr'][0]:.0f}-{s['hue_iqr'][1]:.0f}) · "
                f"S {s['sat']:.0f} · V {s['val']:.0f}<br>"
                f"<b>DGCI {s['dgci']:.3f}</b> (IQR {s['dgci_iqr'][0]:.3f}-{s['dgci_iqr'][1]:.3f})<br>"
                f"CIELAB L* {L:.1f}, a* {a:.1f}, b* {b:.1f}<br><br>"
            )
        sug = suggest_thresholds(stats)
        if sug is None:
            return html + "<p>Need all four panels (2-5) to suggest thresholds.</p>"
        html += "<h3>Suggested hue bands (Standards tab)</h3>"
        for n, (lo, hi) in sug["hue_bands"].items():
            html += f"Panel {n} · {PANEL_NAMES[n]}: {lo} to {hi}<br>"
        html += "<h3>Suggested DGCI boundaries</h3>"
        html += " · ".join(f"P{n}|P{n + 1}: {v:.3f}" for n, v in sug["dgci_cut"].items())
        if sug["warnings"]:
            html += "<h3>Warnings</h3>" + "<br>".join(sug["warnings"])
        return html

    def _upload_image(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self, "Select LCC Image", "", "Images (*.png *.jpg *.jpeg *.bmp)")
        if file_path:
            self.process_and_display(file_path)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    window = LccSegmentAnalysis("images/lcc.jpg")
    window.show()
    sys.exit(app.exec())

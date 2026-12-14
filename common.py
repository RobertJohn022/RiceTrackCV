from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget
)

# Palette from the November build. Flat colors only: no gradients or glow.
BG = "#151515"
CARD = "#1a1a19"
CARD_ALT = "#212120"
LINE = "#2d2d2d"
TEXT = "#f0efec"
MUTED = "#b9b8ae"
GREEN = "#3b6d11"
GREEN_DARK = "#27500a"
GOOD = "#12a812"

RED_BG, RED_TEXT, RED_LINE, RED_PIN = "#3c0e0e", "#ec7e7e", "#5a1c1c", "#a32d2d"
WARN_BG, WARN_TEXT, WARN_LINE = "#311a00", "#d89400", "#4a2c00"
BLUE_BG, BLUE_TEXT, BLUE = "#032042", "#6b9fdc", "#378add"

# (background, text, border). Border matches the background so chips are flat pills.
CHIP_COLORS = {
    "gray":   ("#262625", MUTED, "#262625"),
    "green":  ("#11260f", GOOD, "#11260f"),
    "orange": (WARN_BG, WARN_TEXT, WARN_BG),
    "red":    (RED_BG, RED_TEXT, RED_BG),
    "blue":   (BLUE_BG, BLUE_TEXT, BLUE_BG),
}

# Calibrated to IRRI 4-panel LCC standards for standard inbreds (NSIC Rc 222 / Tubigan 18)
STANDARDS = {
    "variety": "NSIC Rc 222 (Tubigan 18)",
    "hue": (48, 75),  # Healthy/Optimal greenness band (LCC Panels 4 & 5)
    "height": (98, 101),
    "camera_distance": 1.0,  # camera to crop row, m (measured with a tape)
    "camera_tilt": 0.0,   # camera's fixed downward tilt (degrees)
    "crop_offset": 0.0,   # how far below the rover's ground the plants stand (m)
    "pole": 0.5,  # camera height above ground (m): mounted below the plant tops
    "gps_n": 5,
    "tilt": 15,
    "auto_drive_s": 5,  # desktop app's Auto Train Drive interval (seconds)
    "sec_per_meter": 3.0,  # Speed calibration: seconds per meter in instructed roving
    # Leaf Color Chart panel bands (OpenCV hue 0-179), inclusive whole numbers.
    # Panel 4 is the healthy band and always mirrors STANDARDS["hue"].
    "lcc_panels": {2: (30, 41), 3: (42, 47), 4: (48, 75), 5: (76, 85)},
    # PhilRice: an LCC reading of 4 or more needs no extra nitrogen, so Panel 5
    # (dark green) counts as healthy unless the variety turns this off.
    "p5_healthy": True,
    # Health Index weight of leaf colour (%); height gets the rest (paper: 70/30).
    "color_weight": 70,
}

# ---------------------------------------------------------------------------
# Leaf Color Chart bands: one rule shared by vision.py (the verdict shown after
# Evaluate) and database.py (the status stored with the record), so the two can
# never disagree.
# ---------------------------------------------------------------------------
LCC_PANELS = (
    (2, "Panel 2 - Yellowish", "yellowish"),
    (3, "Panel 3 - Yellow Green", "yellow green"),
    (4, "Panel 4 - Healthy Green", "healthy green"),
    (5, "Panel 5 - Dark Green", "dark green"),
)
HEALTHY_PANEL = 4
HUE_LIMITS = (0, 179)   # OpenCV 8-bit hue


def in_band(hue: float, lo: float, hi: float) -> bool:
    """Bands are whole numbers shown inclusively (48 to 75), but medians are
    fractional: 75.6 still belongs to 75. So a band covers lo <= hue < hi + 1,
    and adjacent bands (41 | 42) leave no gap for a median like 41.5."""
    return lo <= hue < hi + 1


def default_lcc_panels(lo: int, hi: int) -> dict:
    """Panels 2, 3 and 5 laid out around a given healthy band."""
    lo, hi = int(lo), int(hi)
    p3 = (42, lo - 1) if lo - 1 >= 42 else (max(0, lo - 6), lo - 1)
    p2 = (30, 41) if p3[0] >= 42 else (max(0, p3[0] - 12), p3[0] - 1)
    p5 = (hi + 1, max(hi + 1, 85))
    return {2: p2, 3: p3, 4: (lo, hi), 5: p5}


def lcc_bands() -> dict:
    """The current standard's bands. Panel 4 always comes from STANDARDS["hue"]
    so code that edits only the healthy band still takes effect."""
    lo, hi = STANDARDS["hue"]
    bands = dict(STANDARDS.get("lcc_panels") or default_lcc_panels(lo, hi))
    bands[HEALTHY_PANEL] = (int(lo), int(hi))
    return bands


def healthy_panels(p5_healthy: bool | None = None) -> tuple:
    """Panels that count as healthy: 4, plus 5 when the variety says so."""
    if p5_healthy is None:
        p5_healthy = STANDARDS.get("p5_healthy", True)
    return (HEALTHY_PANEL, 5) if p5_healthy else (HEALTHY_PANEL,)


def hue_is_healthy(hue: float, bands: dict, p5_healthy: bool | None = None) -> bool:
    return any(in_band(hue, *bands[n]) for n in healthy_panels(p5_healthy))


def healthy_hue_span(bands: dict, p5_healthy: bool | None = None) -> tuple:
    """(low, high) hue covered by the healthy panels, for the Health Index."""
    ns = healthy_panels(p5_healthy)
    return min(bands[n][0] for n in ns), max(bands[n][1] for n in ns)


def classify_hue_bands(hue: float, bands: dict,
                       p5_healthy: bool | None = None) -> tuple[str, str, str]:
    """(panel, tone, status) for a median hue. The healthy panels are tested
    first so a hue inside them can never read as another panel."""
    names = {n: (panel, tone) for n, panel, tone in LCC_PANELS}
    healthy = healthy_panels(p5_healthy)
    order = list(healthy) + [n for n, _p, _t in LCC_PANELS if n not in healthy]
    for n in order:
        lo, hi = bands[n]
        if in_band(hue, lo, hi):
            panel, tone = names[n]
            return panel, tone, "Healthy" if n in healthy else "Needs Inspection"
    return "Out of range", "out of range", "Needs Inspection"


APP_QSS = f"""
* {{ font-family: "Inter", "Segoe UI", "Helvetica Neue", Arial, sans-serif; }}
QWidget#root {{ background: {BG}; }}
QStackedWidget {{ background: transparent; }}
QLabel {{ background: transparent; color: {TEXT}; font-size: 13px; }}

QFrame[card="true"]  {{ background: {CARD}; border-radius: 14px; }}
QFrame[inset="true"] {{ background: {BG};   border-radius: 10px; }}

QPushButton[nav="true"] {{
    text-align: left; padding: 9px 12px; color: #e3eed8; background: transparent;
    border: none; border-radius: 17px; font-size: 13px; font-weight: 600; }}
QPushButton[nav="true"]:hover   {{ background: rgba(255,255,255,0.10); }}
QPushButton[nav="true"]:pressed {{ background: rgba(0,0,0,0.15); }}
QPushButton[nav="true"]:checked {{ background: #ffffff; color: {GREEN_DARK}; }}

QPushButton[btn="dark"] {{
    background: {BG}; color: {TEXT}; border: 1px solid {LINE}; border-radius: 10px;
    padding: 8px 14px; font-size: 13px; font-weight: 600; }}
QPushButton[btn="dark"]:hover    {{ background: #232322; border-color: #3a3a39; }}
QPushButton[btn="dark"]:pressed  {{ background: #2c2c2b; }}
QPushButton[btn="dark"]:checked  {{ background: {GREEN}; color: #ffffff; border-color: {GREEN}; }}
QPushButton[btn="dark"]:disabled {{ color: #818181; }}

QPushButton[btn="primary"] {{
    background: {GREEN}; color: #ffffff; border: none; border-radius: 10px;
    padding: 9px 14px; font-size: 13px; font-weight: 600; }}
QPushButton[btn="primary"]:hover    {{ background: #4a8516; }}
QPushButton[btn="primary"]:pressed  {{ background: #315c0e; }}
QPushButton[btn="primary"]:disabled {{ background: #293f16; color: #818181; }}

QPushButton[btn="pad"] {{
    background: {BG}; color: {TEXT}; border: 1px solid {LINE}; border-radius: 19px; font-size: 15px; }}
QPushButton[btn="pad"]:hover   {{ background: #252524; border-color: #3a3a39; }}
QPushButton[btn="pad"]:pressed {{ background: {GREEN}; border-color: {GREEN}; color: #ffffff; }}
QPushButton[btn="pad"][active="true"] {{ background: {GREEN}; border-color: {GREEN}; color: #ffffff; }}

QPushButton[btn="seg"] {{
    background: transparent; color: {MUTED}; border: none; border-radius: 14px;
    padding: 6px 18px; font-size: 13px; font-weight: 600; }}
QPushButton[btn="seg"]:hover   {{ background: #232322; color: {TEXT}; }}
QPushButton[btn="seg"]:pressed {{ background: #2c2c2b; }}
QPushButton[btn="seg"]:checked {{ background: {GREEN}; color: #ffffff; }}

QPushButton[btn="filter"] {{
    background: {CARD}; color: {MUTED}; border: none; border-radius: 14px;
    padding: 7px 14px; font-size: 12px; font-weight: 600; }}
QPushButton[btn="filter"]:hover   {{ background: #232322; color: {TEXT}; }}
QPushButton[btn="filter"]:pressed {{ background: #2c2c2b; }}
QPushButton[btn="filter-red"] {{
    background: {RED_BG}; color: {RED_TEXT}; border: none; border-radius: 14px;
    padding: 7px 14px; font-size: 12px; font-weight: 600; }}
QPushButton[btn="filter-red"]:hover {{ background: #4a1414; }}

QFrame[row="true"] {{ background: transparent; border: none; border-bottom: 1px solid {LINE}; }}
QFrame[row="true"]:hover {{ background: #1f1f1e; }}
QFrame[row="true"][selected="true"] {{ background: {BG}; border-radius: 8px; border-bottom: 1px solid {LINE}; }}

QProgressBar {{ background: #333332; border: none; border-radius: 2px; min-height: 4px; max-height: 4px; }}
QProgressBar::chunk {{ background: {BLUE}; border-radius: 2px; }}

QSpinBox, QDoubleSpinBox, QLineEdit {{
    background: {CARD}; border: 1px solid #555554; border-radius: 8px; color: {TEXT};
    padding: 4px 8px; font-size: 13px; selection-background-color: {GREEN}; selection-color: #ffffff; }}
QSpinBox:hover, QDoubleSpinBox:hover, QLineEdit:hover {{ border-color: #6a6a68; }}
QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus {{ border-color: {GREEN}; }}
QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ width: 0px; height: 0px; border: none; background: transparent; }}

QComboBox {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 14px; padding: 6px 14px;
    color: {TEXT}; font-size: 12px; font-weight: 600; }}
QComboBox:hover {{ background: #232322; border-color: #3a3a39; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{
    background: {CARD}; color: {TEXT}; border: 1px solid {LINE};
    selection-background-color: {GREEN}; selection-color: #ffffff; padding: 4px; }}

QScrollArea, QScrollArea > QWidget, QScrollArea > QWidget > QWidget {{ background: {CARD}; border: none; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 0px; }}
QScrollBar::handle:vertical {{ background: #3a3a39; border-radius: 4px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: #4a4a48; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0px; }}

QDialog {{ background: {CARD}; color: {TEXT}; }}
QToolTip {{ background: #ffffff; color: #222222; border: none; padding: 4px 6px; }}
"""

def set_prop(widget, name, value):
    widget.setProperty(name, value)
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)


def lbl(text="", size=13, color=TEXT, weight=None, align=None, wrap=False):
    label = QLabel(text)
    css = f"font-size: {size}px; color: {color};"
    if weight:
        css += f" font-weight: {weight};"
    label.setStyleSheet(css)
    if align is not None:
        label.setAlignment(align)
    label.setWordWrap(wrap)
    return label


def card(margins=(18, 16, 18, 16), spacing=12):
    frame = QFrame()
    frame.setProperty("card", "true")
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(*margins)
    layout.setSpacing(spacing)
    return frame, layout


def kv_row(name, value_widget, name_color=MUTED):
    row = QHBoxLayout()
    row.setSpacing(8)
    row.addWidget(lbl(name, 13, name_color))
    row.addStretch()
    row.addWidget(value_widget)
    return row


def button(text, kind="dark", icon=None, icon_color=TEXT, checkable=False):
    btn = QPushButton(text)
    btn.setProperty("btn", kind)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    if icon:
        btn.setIcon(QIcon(make_pixmap(icon, icon_color, 16)))
        btn.setIconSize(QSize(16, 16))
    btn.setCheckable(checkable)
    return btn


def make_pixmap(kind, color, size=18):
    dpr = 2
    pm = QPixmap(size * dpr, size * dpr)
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.scale(size / 18.0, size / 18.0)
    c = QColor(color)
    pen = QPen(c, 1.6)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)

    def poly(*pts, closed=False):
        path = QPainterPath(QPointF(*pts[0]))
        for pt in pts[1:]:
            path.lineTo(QPointF(*pt))
        if closed:
            path.closeSubpath()
        p.drawPath(path)

    def line(x1, y1, x2, y2):
        p.drawLine(QPointF(x1, y1), QPointF(x2, y2))

    def filled():
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)

    if kind == "leaf":
        path = QPainterPath(QPointF(3, 15))
        path.cubicTo(1.5, 5.5, 9, 2, 16, 2.5)
        path.cubicTo(16, 10, 10.5, 15.5, 3, 15)
        p.drawPath(path)
        line(3, 15, 10, 8)
    elif kind == "wheel":
        p.drawEllipse(QRectF(2, 2, 14, 14))
        p.drawEllipse(QRectF(7.5, 7.5, 3, 3))
        line(2.5, 9, 7.5, 9)
        line(10.5, 9, 15.5, 9)
        line(9, 10.5, 9, 15.5)
    elif kind == "map":
        poly((2, 4.5), (6.5, 3), (11.5, 5), (16, 3.5), (16, 13.5), (11.5, 15), (6.5, 13), (2, 14.5), closed=True)
        line(6.5, 3, 6.5, 13)
        line(11.5, 5, 11.5, 15)
    elif kind == "list":
        for y in (5, 9, 13):
            p.drawEllipse(QRectF(2.8, y - 0.7, 1.4, 1.4))
            line(7, y, 15.5, y)
    elif kind == "chart":
        poly((2.5, 2.5), (2.5, 15.5), (15.5, 15.5))
        poly((5.5, 12), (9, 8), (11.5, 10), (15, 5))
    elif kind == "sliders":
        for x, y in ((4, 6), (9, 12), (14, 8)):
            line(x, 3, x, 15)
            p.setBrush(c)
            p.drawEllipse(QPointF(x, y), 2, 2)
            p.setBrush(Qt.BrushStyle.NoBrush)
    elif kind == "battery":
        p.drawRoundedRect(QRectF(1.5, 5, 12, 8), 1.8, 1.8)
        filled()
        p.drawRect(QRectF(14, 7.5, 1.8, 3))
        p.drawRoundedRect(QRectF(3.3, 6.8, 5, 4.4), 0.8, 0.8)
    elif kind == "signal":
        filled()
        for x, top in ((2.5, 11), (6.3, 8), (10.1, 5), (13.9, 2)):
            p.drawRoundedRect(QRectF(x, top, 2.4, 15 - top), 0.8, 0.8)
    elif kind == "wifi":
        for r in (3, 6.5, 10):
            p.drawArc(QRectF(9 - r, 14 - r, 2 * r, 2 * r), 45 * 16, 90 * 16)
        filled()
        p.drawEllipse(QPointF(9, 14), 1, 1)
    elif kind == "target":
        p.drawEllipse(QRectF(3.5, 3.5, 11, 11))
        line(9, 0.8, 9, 3.5)
        line(9, 14.5, 9, 17.2)
        line(0.8, 9, 3.5, 9)
        line(14.5, 9, 17.2, 9)
        filled()
        p.drawEllipse(QPointF(9, 9), 1.5, 1.5)
    elif kind == "download":
        line(9, 2.5, 9, 11.5)
        poly((5, 8), (9, 12), (13, 8))
        line(3, 15.5, 15, 15.5)
    elif kind == "file":
        poly((4, 2), (10.5, 2), (14.5, 6), (14.5, 16), (4, 16), closed=True)
        poly((10.5, 2), (10.5, 6), (14.5, 6))
    elif kind == "info":
        p.drawEllipse(QRectF(2, 2, 14, 14))
        line(9, 8, 9, 12.5)
        filled()
        p.drawEllipse(QPointF(9, 5.6), 0.9, 0.9)
    elif kind == "hand":
        p.drawRoundedRect(QRectF(4.5, 8, 9, 7.5), 2, 2)
        for x in (6.75, 9, 11.25):
            line(x, 3.5, x, 8)
    elif kind == "pause":
        filled()
        p.drawRoundedRect(QRectF(4.5, 3.5, 3, 11), 1, 1)
        p.drawRoundedRect(QRectF(10.5, 3.5, 3, 11), 1, 1)
    elif kind == "play":
        filled()
        p.drawPolygon(QPolygonF([QPointF(5, 3.5), QPointF(14, 9), QPointF(5, 14.5)]))
    elif kind == "check":
        poly((4, 9.5), (7.5, 13), (14, 5.5))
    elif kind == "close":
        line(4.5, 4.5, 13.5, 13.5)
        line(13.5, 4.5, 4.5, 13.5)
    elif kind == "camera":
        p.drawRoundedRect(QRectF(2, 5, 14, 10), 2, 2)
        poly((6, 5), (7.2, 3), (10.8, 3), (12, 5))
        p.drawEllipse(QRectF(6.5, 7.5, 5, 5))
    elif kind == "cpu":
        p.drawRoundedRect(QRectF(4.5, 4.5, 9, 9), 1.8, 1.8)
        p.drawRect(QRectF(7, 7, 4, 4))
        for pos in (6.5, 9, 11.5):
            line(pos, 2, pos, 4.5)
            line(pos, 13.5, pos, 16)
            line(2, pos, 4.5, pos)
            line(13.5, pos, 16, pos)

    p.end()
    return pm


class Chip(QFrame):
    def __init__(self, text, kind="gray", icon=None):
        super().__init__()
        bg, fg, border = CHIP_COLORS[kind]
        self.setObjectName("chip")
        self.setStyleSheet(
            f"QFrame#chip {{ background: {bg}; border: 1px solid {border}; border-radius: 13px; }}"
        )
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(11, 5, 11, 5)
        layout.setSpacing(6)
        self._icon_name = icon
        self._icon_label = None
        if icon:
            self._icon_label = QLabel()
            self._icon_label.setPixmap(make_pixmap(icon, fg, 14))
            self._icon_label.setFixedSize(14, 14)
            layout.addWidget(self._icon_label)
        self._text = lbl(text, 12, fg, "600")
        layout.addWidget(self._text)

    def set_kind(self, kind):
        bg, fg, border = CHIP_COLORS[kind]
        self.setStyleSheet(
            f"QFrame#chip {{ background: {bg}; border: 1px solid {border}; border-radius: 13px; }}"
        )
        self._text.setStyleSheet("font-size: 12px; font-weight: 600; color: " + fg + ";")
        if self._icon_label and self._icon_name:
            self._icon_label.setPixmap(make_pixmap(self._icon_name, fg, 14))

    def set_text(self, text, kind=None):
        if kind is not None:
            self.set_kind(kind)
        self._text.setText(text)


def pill(text, kind):
    bg, fg, border = CHIP_COLORS[kind]
    label = QLabel(text)
    label.setStyleSheet(
        f"background: {bg}; color: {fg}; border: 1px solid {border}; border-radius: 11px; "
        f"padding: 3px 11px; font-size: 12px; font-weight: 600;"
    )
    holder = QWidget()
    lay = QHBoxLayout(holder)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(label)
    lay.addStretch()
    return holder


def banner(kind, icon=None):
    bg, line_c, fg = {
        "red": (RED_BG, RED_LINE, RED_TEXT),
        "orange": (WARN_BG, WARN_LINE, WARN_TEXT),
    }[kind]
    frame = QFrame()
    frame.setObjectName("banner")
    frame.setStyleSheet(
        f"QFrame#banner {{ background: {bg}; border: 1px solid {line_c}; border-radius: 12px; }}"
    )
    lay = QHBoxLayout(frame)
    lay.setContentsMargins(14, 10, 14, 10)
    lay.setSpacing(8)
    if icon:
        icon_label = QLabel()
        icon_label.setPixmap(make_pixmap(icon, fg, 16))
        lay.addWidget(icon_label)
    text = lbl("", 13, fg, "600")
    lay.addWidget(text, 1)
    return frame, text


class _Row(QFrame):
    clicked = Signal()

    def mousePressEvent(self, event):
        self.clicked.emit()
        super().mousePressEvent(event)


class DataTable(QWidget):
    row_selected = Signal(int)

    def __init__(self, columns, weights, selectable=False, row_height=46):
        super().__init__()
        self.weights = weights
        self.selectable = selectable
        self.row_height = row_height
        self._rows = []
        self._selected = -1

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)

        header = _Row()
        header.setProperty("row", "true")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(14, 0, 14, 0)
        hl.setSpacing(8)
        header.setFixedHeight(38)
        for name, weight in zip(columns, weights):
            label = lbl(name.upper(), 11, MUTED, "700")
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            hl.addWidget(label, int(weight))
        self._layout.addWidget(header)

    @staticmethod
    def _cell(spec):
        if isinstance(spec, QWidget):
            spec.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            return spec
        if isinstance(spec, tuple):
            text, color, bold = (list(spec) + [None, None])[:3]
        else:
            text, color, bold = spec, None, False
        label = lbl(str(text), 13, color or TEXT, "600" if bold else None)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        return label

    def set_rows(self, rows):
        for row in self._rows:
            self._layout.removeWidget(row)
            row.deleteLater()
        self._rows = []
        self._selected = -1

        for index, cells in enumerate(rows):
            row = _Row()
            row.setProperty("row", "true")
            row.setFixedHeight(self.row_height)
            rl = QHBoxLayout(row)
            rl.setContentsMargins(14, 0, 14, 0)
            rl.setSpacing(8)
            for spec, weight in zip(cells, self.weights):
                rl.addWidget(self._cell(spec), int(weight))
            if self.selectable:
                row.setCursor(Qt.CursorShape.PointingHandCursor)
                row.clicked.connect(lambda i=index: self.select(i))
            self._layout.addWidget(row)
            self._rows.append(row)

    def select(self, index):
        if not self.selectable or not (0 <= index < len(self._rows)):
            return
        if 0 <= self._selected < len(self._rows):
            set_prop(self._rows[self._selected], "selected", "false")
        self._selected = index
        set_prop(self._rows[index], "selected", "true")
        self.row_selected.emit(index)

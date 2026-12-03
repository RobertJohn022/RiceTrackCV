"""
database.py
-------------
SQLite-backed storage for RiceTrack operational records and validation data.

Operational records contain the CV result. Validation readings are stored
separately so manual/reference measurements do not masquerade as rover/CV
measurements.
"""

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path

from common import (
    HEALTHY_PANEL, HUE_LIMITS, LCC_PANELS, STANDARDS, classify_hue_bands,
    default_lcc_panels, healthy_hue_span, hue_is_healthy, lcc_bands,
)

DB_PATH = Path(__file__).resolve().parent / "ricetrack.db"
AUTO_DRIVE_JSON_PATH = Path(__file__).resolve().parent / "auto_drive_path.json"
FARM_CAPTURES_DIR = Path(__file__).resolve().parent / "farm_captures"   # older builds saved here
# Every capture is saved as image files, one folder per day:
#   captures/2026-11-21/2026-11-21-03.jpg            full quality, as the camera took it
#   captures/2026-11-21/2026-11-21-03_segmented.jpg  smaller copy with the leaf pixels marked
CAPTURES_DIR = Path(__file__).resolve().parent / "captures"
FULL_JPEG_QUALITY = 95
SEGMENTED_MAX_WIDTH, SEGMENTED_JPEG_QUALITY = 960, 70

DEFAULT_PLOT = "A-01"
UNASSIGNED_PLOT = "Unassigned"   # a capture with no GPS fix, or too far from every plot
DEFAULT_VARIANT = "NSIC Rc 222"
DEFAULT_GPS = "15.67170, 120.89280"
DEFAULT_AVG_HEIGHT = 100.0
DEFAULT_HEIGHT_REPORT = "healthy"

# Nothing in the capture pipeline measures plant height yet, so a record
# carries the placeholder DEFAULT_AVG_HEIGHT. Records marked with this report
# are judged on leaf colour alone: comparing a variety's height range against a
# number nobody measured would flag every capture of a short variety.
HEIGHT_NOT_MEASURED = "not measured"

# Rover-wide settings persisted in app_settings. They do not change with the
# rice variety. Values are (STANDARDS key, type, default, min, max).
ROVER_SETTINGS = {
    "pole": (float, 0.5, 0.3, 3.0),                 # camera height above ground, m (below the canopy)
    "camera_distance": (float, 1.0, 0.2, 5.0),      # camera to crop row, m
    "camera_tilt": (float, 0.0, 0.0, 60.0),         # camera's fixed downward tilt on the rod, degrees
    "crop_offset": (float, 0.0, -1.0, 2.0),         # plant base below the rover's ground, m
    "gps_n": (int, 5, 1, 30),
    "tilt": (int, 15, 1, 45),
    "auto_drive_s": (int, 5, 1, 60),
    "sec_per_meter": (float, 3.0, 0.5, 30.0),
}

VARIETY_NAME_MAX = 60
HUE_MIN, HUE_MAX = HUE_LIMITS      # OpenCV hue units
PANEL_NUMS = tuple(n for n, _p, _t in LCC_PANELS)            # 2, 3, 4, 5
PANEL_NAMES = {n: panel for n, panel, _t in LCC_PANELS}
HEIGHT_MIN, HEIGHT_MAX = 10, 250   # cm

# Health Index (thesis): HI = 70% colour score + 30% height score, Healthy at
# HI >= 80. Each score is 100 at the centre of the healthy range and falls
# linearly to HI_EDGE_SCORE at its edges, so "inside the range" and
# "score >= 80" mean the same thing for each part.
HI_EDGE_SCORE = 80.0
HI_HEALTHY = 80.0
# Leaf colour's share of the Health Index, in percent; height gets the rest.
# Set per variety on the Standards tab. Must stay between 21 and 79: at 80 or
# more a perfect colour passes even with a height score of 0 (height would
# never matter), and at 20 or less the same happens the other way round.
DEFAULT_COLOR_WEIGHT = 70
COLOR_WEIGHT_MIN, COLOR_WEIGHT_MAX = 21, 79

_DISTINCT_ALLOWED = {"plot", "variant", "status"}


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _add_column_if_missing(conn, table: str, column: str, definition: str):
    existing = {
        row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db():
    with _connect() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS records (
                id TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL,
                plot TEXT NOT NULL,
                variant TEXT NOT NULL,
                gps TEXT NOT NULL,
                avg_height REAL NOT NULL,
                avg_hue REAL NOT NULL,
                height_report TEXT NOT NULL,
                leaf_report TEXT NOT NULL,
                status TEXT NOT NULL,
                image BLOB
            )
            """
        )

        # Demo color-calibration fields. They are nullable so existing DBs
        # remain compatible with older records.
        _add_column_if_missing(conn, "records", "lab_l", "REAL")
        _add_column_if_missing(conn, "records", "lab_a", "REAL")
        _add_column_if_missing(conn, "records", "lab_b", "REAL")
        _add_column_if_missing(conn, "records", "hue_method", "TEXT")
        _add_column_if_missing(conn, "records", "segmentation_v_min", "INTEGER")
        _add_column_if_missing(conn, "records", "file_path", "TEXT")
        # Measured canopy height spread (cm) and Dark Green Color Index.
        _add_column_if_missing(conn, "records", "min_height", "REAL")
        _add_column_if_missing(conn, "records", "max_height", "REAL")
        _add_column_if_missing(conn, "records", "dgci", "REAL")
        _add_column_if_missing(conn, "records", "health_index", "REAL")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS validation_readings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                record_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                manual_height REAL NOT NULL,
                manual_hue REAL NOT NULL,
                height_error REAL NOT NULL,
                hue_error REAL NOT NULL,
                color_score REAL NOT NULL,
                height_score REAL NOT NULL,
                health_index REAL NOT NULL,
                status TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(record_id) REFERENCES records(id)
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_validation_record_id "
            "ON validation_readings(record_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_validation_created_at "
            "ON validation_readings(created_at)"
        )
        # Rice varieties: each one is a named set of healthy ranges. Exactly
        # one row has is_current = 1, and that row is what evaluation uses.
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS varieties (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                hue_lo INTEGER NOT NULL,
                hue_hi INTEGER NOT NULL,
                height_lo REAL NOT NULL,
                height_hi REAL NOT NULL,
                is_current INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        # hue_lo / hue_hi are Panel 4 (healthy). Panels 2, 3 and 5 sit beside
        # them so every variety carries its own full Leaf Color Chart.
        for n in (2, 3, 5):
            _add_column_if_missing(conn, "varieties", f"p{n}_lo", "INTEGER")
            _add_column_if_missing(conn, "varieties", f"p{n}_hi", "INTEGER")
        # 1 = Panel 5 (dark green) also counts as healthy (PhilRice: LCC >= 4).
        _add_column_if_missing(conn, "varieties", "p5_healthy", "INTEGER NOT NULL DEFAULT 1")
        _add_column_if_missing(conn, "varieties", "color_weight",
                               f"INTEGER NOT NULL DEFAULT {DEFAULT_COLOR_WEIGHT}")

        # Which variety a record was judged against. Linked by id so renaming
        # a variety does not orphan its records.
        _add_column_if_missing(conn, "records", "variety_id", "INTEGER")

        # Field map: rice plots drawn as polygons (corners as JSON [[lat, lon], ...]).
        # A record belongs to the plot nearest to where the rover was (plot_id).
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS plots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                variety_id INTEGER,
                corners TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        _add_column_if_missing(conn, "records", "plot_id", "INTEGER")
        _add_column_if_missing(conn, "records", "seg_path", "TEXT")
        # 1 = plot/variety set by hand in the Records tab; plot changes won't move it.
        _add_column_if_missing(conn, "records", "manual", "INTEGER NOT NULL DEFAULT 0")
        # 1 = average height typed in the Records tab instead of measured by the app
        _add_column_if_missing(conn, "records", "height_manual", "INTEGER NOT NULL DEFAULT 0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS auto_drive_cycles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cycle_num INTEGER NOT NULL,
                logged_at TEXT NOT NULL,
                mode TEXT NOT NULL,
                direction TEXT NOT NULL,
                interval_s INTEGER NOT NULL,
                gps TEXT NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                sats INTEGER NOT NULL DEFAULT 0,
                roll REAL NOT NULL DEFAULT 0.0,
                pitch REAL NOT NULL DEFAULT 0.0,
                speed_mps REAL NOT NULL DEFAULT 0.0,
                median_hue REAL,
                status TEXT NOT NULL DEFAULT 'Auto Drive',
                record_id TEXT
            )
            """
        )


def _compute_status(color_ok: bool, height_ok: bool) -> str:
    if color_ok and height_ok:
        return "Healthy"
    if not color_ok and not height_ok:
        return "Needs Inspection - both"
    return "Needs Inspection - " + ("color" if not color_ok else "height")


def _colour(bands: dict | None = None, p5_healthy: bool | None = None,
            color_weight: int | None = None) -> dict:
    """A variety's leaf-colour standard: its four panel bands, whether Panel 5
    counts as healthy, and colour's weight in the Health Index (percent).
    Anything left out comes from the current standard."""
    return {
        "bands": bands if bands is not None else lcc_bands(),
        "p5_healthy": STANDARDS.get("p5_healthy", True) if p5_healthy is None else bool(p5_healthy),
        "color_weight": int(STANDARDS.get("color_weight", DEFAULT_COLOR_WEIGHT)
                            if color_weight is None else color_weight),
    }


def _row_colour(row) -> dict:
    keys = row.keys()
    p5 = row["p5_healthy"] if "p5_healthy" in keys and row["p5_healthy"] is not None else 1
    w = row["color_weight"] if "color_weight" in keys and row["color_weight"] is not None \
        else DEFAULT_COLOR_WEIGHT
    return _colour(_row_bands(row), bool(p5), int(w))


def _judge(avg_hue: float, avg_height: float, height_report: str,
           colour: dict, height_rng) -> tuple[str, float]:
    """(status, health_index) of one record against one variety.

    Health Index = colour weight x colour score + height weight x height score
    (see _health_index_scores). Healthy when HI >= 80. Otherwise the status
    names the part that scored below 80. When height was not measured, the
    index is the colour score alone.
    """
    measured = height_report != HEIGHT_NOT_MEASURED
    c_score, h_score, hi = _health_index_scores(
        avg_height if measured else None, avg_hue, colour, height_rng)
    if hi >= HI_HEALTHY:
        return "Healthy", hi
    color_low = c_score < HI_EDGE_SCORE
    height_low = measured and h_score < HI_EDGE_SCORE
    if color_low and height_low:
        return "Needs Inspection - both", hi
    return "Needs Inspection - " + ("height" if height_low else "color"), hi


def _record_status(avg_hue: float, avg_height: float, height_report: str,
                   colour: dict, height_rng) -> str:
    return _judge(avg_hue, avg_height, height_report, colour, height_rng)[0]


def compute_test_status(manual_height: float, manual_hue: float,
                        colour: dict | None = None, height_rng=None) -> str:
    """Return the Test-* status for a manual/reference reading.

    Same rule as a record (Health Index >= 80), against the current standard
    unless a variety's colour standard and height range are given.
    """
    colour = colour or _colour()
    height_rng = height_rng or STANDARDS["height"]
    status, _hi = _judge(manual_hue, manual_height, "measured", colour, height_rng)
    if status == "Healthy":
        return "Test - Healthy"
    part = status.rsplit(" - ", 1)[1]
    return "Test - Unhealthy - " + ("color + height" if part == "both" else part)


def _range_score(x: float, lo: float, hi: float) -> float:
    """100 at the centre of [lo, hi], HI_EDGE_SCORE at either edge, falling
    linearly beyond and floored at 0."""
    centre = (lo + hi) / 2.0
    half = max((hi - lo) / 2.0, 0.5)
    score = 100.0 - (100.0 - HI_EDGE_SCORE) * abs(x - centre) / half
    return max(0.0, min(100.0, score))


def _health_index_scores(manual_height, manual_hue: float,
                         colour: dict | None = None, height_rng=None):
    """Colour score, height score and Health Index against a variety's ranges.

    Hue bands are whole numbers read as lo <= hue < hi + 1 (see in_band), so
    the colour range runs to hi + 1. A height of None (not measured) gives a
    height score of 0 and an index made of the colour score alone.
    """
    colour = colour or _colour()
    height_rng = height_rng or STANDARDS["height"]
    lo, hi = healthy_hue_span(colour["bands"], colour["p5_healthy"])
    color_score = _range_score(float(manual_hue), lo, hi + 1)
    if manual_height is None:
        return color_score, 0.0, color_score
    height_score = _range_score(float(manual_height), float(height_rng[0]), float(height_rng[1]))
    w = colour["color_weight"] / 100.0
    health_index = w * color_score + (1.0 - w) * height_score
    return color_score, height_score, health_index


def recompute_variety_statuses(variety_id: int) -> int:
    """Re-judge every record (and its validation readings) of one variety
    against that variety's saved ranges. Returns the number of records touched.

    Records of other varieties are left alone: changing NSIC Rc 160's hue band
    must not rewrite verdicts that were made against NSIC Rc 222.
    """
    with _connect() as conn:
        v = conn.execute("SELECT * FROM varieties WHERE id = ?", (variety_id,)).fetchone()
        if v is None:
            return 0
        colour = _row_colour(v)
        height_rng = (v["height_lo"], v["height_hi"])

        recs = conn.execute(
            "SELECT id, avg_height, avg_hue, height_report FROM records WHERE variety_id = ?",
            (variety_id,),
        ).fetchall()
        for r in recs:
            # Status, panel name and height verdict all follow the variety's
            # current ranges. An unmeasured height stays unmeasured.
            _panel, tone, _status = classify_hue_bands(
                float(r["avg_hue"]), colour["bands"], colour["p5_healthy"])
            height_report = r["height_report"]
            if height_report != HEIGHT_NOT_MEASURED:
                height_report = ("healthy" if height_rng[0] <= float(r["avg_height"]) <= height_rng[1]
                                 else "out of range")
            status, hi = _judge(r["avg_hue"], r["avg_height"], height_report, colour, height_rng)
            conn.execute(
                "UPDATE records SET status = ?, health_index = ?, leaf_report = ?, "
                "height_report = ? WHERE id = ?",
                (status, round(hi, 1), tone, height_report, r["id"]),
            )

        vals = conn.execute(
            """
            SELECT v.id, v.manual_height, v.manual_hue, r.avg_height, r.avg_hue
            FROM validation_readings AS v JOIN records AS r ON r.id = v.record_id
            WHERE r.variety_id = ?
            """,
            (variety_id,),
        ).fetchall()
        for row in vals:
            mh, mhue = float(row["manual_height"]), float(row["manual_hue"])
            c_score, h_score, h_idx = _health_index_scores(mh, mhue, colour, height_rng)
            conn.execute(
                "UPDATE validation_readings SET color_score = ?, height_score = ?, "
                "health_index = ?, status = ?, height_error = ?, hue_error = ? WHERE id = ?",
                (c_score, h_score, h_idx,
                 compute_test_status(mh, mhue, colour, height_rng),
                 abs(float(row["avg_height"]) - mh), abs(float(row["avg_hue"]) - mhue), row["id"]),
            )
    return len(recs)


def recompute_all_statuses():
    """Re-judge every record against the variety it belongs to.

    The desktop Standards tab edits STANDARDS in place and then calls this, so
    the current variety row is first brought in line with STANDARDS.
    """
    current = get_current_variety()
    if current is not None:
        lo, hi = STANDARDS["hue"]
        h_lo, h_hi = STANDARDS["height"]
        if (current["hue_lo"], current["hue_hi"], current["height_lo"], current["height_hi"]) != \
                (lo, hi, h_lo, h_hi):
            with _connect() as conn:
                conn.execute(
                    "UPDATE varieties SET hue_lo = ?, hue_hi = ?, height_lo = ?, height_hi = ?, "
                    "updated_at = ? WHERE id = ?",
                    (int(lo), int(hi), float(h_lo), float(h_hi), _now(), current["id"]),
                )
    for v in list_varieties():
        recompute_variety_statuses(v["id"])


def save_capture_images(record_id, captured_at, raw_bgr=None, seg_bgr=None, thumb_bytes=None):
    """Write a capture's images under captures/<day>/ and return their paths
    relative to the project folder: (full image, segmented image). Either can
    be None. With no camera frame (older code paths) the thumbnail is saved
    instead, named _thumbnail so it isn't mistaken for the full photo."""
    import cv2
    day_dir = CAPTURES_DIR / str(captured_at)[:10]
    full_rel = seg_rel = None
    try:
        day_dir.mkdir(parents=True, exist_ok=True)
        if raw_bgr is not None:
            target = day_dir / f"{record_id}.jpg"
            cv2.imwrite(str(target), raw_bgr, [cv2.IMWRITE_JPEG_QUALITY, FULL_JPEG_QUALITY])
            full_rel = target.relative_to(CAPTURES_DIR.parent).as_posix()
        elif thumb_bytes:
            target = day_dir / f"{record_id}_thumbnail.jpg"
            target.write_bytes(bytes(thumb_bytes))
            full_rel = target.relative_to(CAPTURES_DIR.parent).as_posix()
        if seg_bgr is not None:
            h, w = seg_bgr.shape[:2]
            if w > SEGMENTED_MAX_WIDTH:
                seg_bgr = cv2.resize(seg_bgr, (SEGMENTED_MAX_WIDTH, round(h * SEGMENTED_MAX_WIDTH / w)),
                                     interpolation=cv2.INTER_AREA)
            target = day_dir / f"{record_id}_segmented.jpg"
            cv2.imwrite(str(target), seg_bgr, [cv2.IMWRITE_JPEG_QUALITY, SEGMENTED_JPEG_QUALITY])
            seg_rel = target.relative_to(CAPTURES_DIR.parent).as_posix()
    except Exception as exc:
        print(f"[RiceTrack] Could not save the images of {record_id}: {exc}")
    return full_rel, seg_rel


def record_file(rel_path):
    """Absolute path of a stored image, or None if it is missing or outside the project."""
    if not rel_path:
        return None
    base = CAPTURES_DIR.parent.resolve()
    path = (base / rel_path).resolve()
    if base not in path.parents or not path.is_file():
        return None
    return path


def _next_id(conn, captured_at: str) -> str:
    """Record IDs are the capture date plus a number for that day:
    2026-11-23-01, 2026-11-23-02, ... A number already used is skipped."""
    day = str(captured_at)[:10]
    n = conn.execute("SELECT COUNT(*) FROM records WHERE id LIKE ?", (day + "-%",)).fetchone()[0]
    while True:
        n += 1
        candidate = f"{day}-{n:02d}"
        if not conn.execute("SELECT 1 FROM records WHERE id = ?", (candidate,)).fetchone():
            return candidate


def _rename_records_to_date_ids(conn) -> int:
    """One-time switch from plot-based IDs (A-01-03, Plot1-03) to date-based
    IDs (2026-11-23-03): renumber each day's records in capture order, update
    every table that points at them, and rename their image files."""
    rows = conn.execute("SELECT id, captured_at, file_path, seg_path FROM records "
                        "ORDER BY captured_at, rowid").fetchall()
    per_day, renames = {}, []
    for r in rows:
        day = str(r["captured_at"])[:10]
        per_day[day] = per_day.get(day, 0) + 1
        new_id = f"{day}-{per_day[day]:02d}"
        if new_id != r["id"]:
            renames.append((r, new_id))
    # Two passes through temporary IDs so a new ID never collides with an old one.
    for r, new_id in renames:
        conn.execute("UPDATE records SET id = ? WHERE id = ?", ("tmp:" + new_id, r["id"]))
        for table in ("validation_readings", "auto_drive_cycles"):
            conn.execute(f"UPDATE {table} SET record_id = ? WHERE record_id = ?",
                         ("tmp:" + new_id, r["id"]))
    for r, new_id in renames:
        conn.execute("UPDATE records SET id = ? WHERE id = ?", (new_id, "tmp:" + new_id))
        for table in ("validation_readings", "auto_drive_cycles"):
            conn.execute(f"UPDATE {table} SET record_id = ? WHERE record_id = ?",
                         (new_id, "tmp:" + new_id))
        # Image files: <old id>.jpg -> <new id>.jpg (same folder)
        for col in ("file_path", "seg_path"):
            old_path = record_file(r[col])
            if old_path is None:
                continue
            new_name = old_path.name.replace(r["id"], new_id, 1)
            new_path = old_path.with_name(new_name)
            try:
                old_path.rename(new_path)
                rel = new_path.relative_to(CAPTURES_DIR.parent.resolve()).as_posix()
                conn.execute(f"UPDATE records SET {col} = ? WHERE id = ?", (rel, new_id))
            except OSError as exc:
                print(f"[RiceTrack] Could not rename {old_path}: {exc}")
    return len(renames)


def insert_record(record: dict) -> str:
    """Insert one operational inspection record and return its ID."""
    gps = record.get("gps", DEFAULT_GPS)
    # Which plot: the one nearest to the rover's GPS position (see nearest_plot).
    plot_id, plot, match = None, record.get("plot"), None
    if plot is None:
        match = nearest_plot(gps)
        plot_id, plot = (match["id"], match["name"]) if match else (None, UNASSIGNED_PLOT)
    avg_hue = float(record["avg_hue"])
    leaf_report = record["leaf_report"]
    image_bytes = record.get("image")
    captured_at = record.get("captured_at") or datetime.now().isoformat(timespec="seconds")

    # Judge against the plot's variety when the plot has one, otherwise the
    # current standard, and remember which one it was.
    current = get_current_variety()
    if plot_id is not None and match.get("variety_id") is not None:
        current = get_judging_variety(match["variety_id"]) or current
    variety_id = current["id"] if current else None
    variant = record.get("variant") or (current["name"] if current else DEFAULT_VARIANT)
    colour = _colour(current["bands"], current["p5_healthy"], current["color_weight"]) \
        if current else _colour()
    height_rng = (current["height_lo"], current["height_hi"]) if current else STANDARDS["height"]

    if record.get("avg_height") is None:
        # No height measurement in this capture: store the schema placeholder
        # and say so, rather than claiming the plant is 100 cm tall.
        avg_height = DEFAULT_AVG_HEIGHT
        height_report = HEIGHT_NOT_MEASURED
    else:
        avg_height = float(record["avg_height"])
        height_report = record.get("height_report") or (
            "healthy" if height_rng[0] <= avg_height <= height_rng[1] else "out of range")

    status, health_index = _judge(avg_hue, avg_height, height_report, colour, height_rng)
    status = record.get("status") or status
    record["status_final"] = status
    record["health_index"] = round(health_index, 1)
    record["variety_name"] = variant

    with _connect() as conn:
        record_id = _next_id(conn, captured_at)

        file_path_rel, seg_path_rel = save_capture_images(
            record_id, captured_at, record.get("raw_bgr"), record.get("seg_bgr"), image_bytes)

        record["saved_file_path"] = file_path_rel

        conn.execute(
            """
            INSERT INTO records
                (id, captured_at, plot, variant, gps, avg_height, avg_hue,
                 height_report, leaf_report, status, image,
                 lab_l, lab_a, lab_b, hue_method, segmentation_v_min, file_path,
                 variety_id, min_height, max_height, dgci, health_index, plot_id, seg_path)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                captured_at,
                plot,
                variant,
                gps,
                avg_height,
                avg_hue,
                height_report,
                leaf_report,
                status,
                image_bytes,
                record.get("lab_l"),
                record.get("lab_a"),
                record.get("lab_b"),
                record.get("hue_method", "median"),
                record.get("segmentation_v_min", 12),
                file_path_rel,
                variety_id,
                record.get("min_height") if height_report != HEIGHT_NOT_MEASURED else None,
                record.get("max_height") if height_report != HEIGHT_NOT_MEASURED else None,
                record.get("dgci"),
                record["health_index"],
                plot_id,
                seg_path_rel,
            ),
        )
    return record_id


def fetch_records(month=None, plot=None, variant=None, status=None) -> list:
    """Return matching operational records, newest first."""
    query = "SELECT * FROM records WHERE 1=1"
    params = []

    if month and month != "All":
        query += " AND strftime('%Y-%m', captured_at) = ?"
        params.append(month)
    if plot and plot != "All":
        query += " AND plot = ?"
        params.append(plot)
    if variant and variant != "All":
        query += " AND variant = ?"
        params.append(variant)
    if status and status != "All":
        if status == "Needs Inspection":
            query += " AND status LIKE 'Needs Inspection%'"
        else:
            query += " AND status = ?"
            params.append(status)

    query += " ORDER BY captured_at DESC"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def distinct(column: str) -> list:
    if column not in _DISTINCT_ALLOWED:
        raise ValueError(f"Unsupported column for distinct(): {column}")
    with _connect() as conn:
        rows = conn.execute(
            f"SELECT DISTINCT {column} FROM records ORDER BY {column}"
        ).fetchall()
    return [row[0] for row in rows]


def distinct_months() -> list:
    """Distinct YYYY-MM values present in captured_at, newest first."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT strftime('%Y-%m', captured_at) AS m
            FROM records
            WHERE captured_at IS NOT NULL
            ORDER BY m DESC
            """
        ).fetchall()
    return [row[0] for row in rows if row[0]]


def _clean_reading(manual_height, manual_hue) -> tuple[float, float]:
    try:
        manual_height = float(manual_height)
        manual_hue = float(manual_hue)
    except (TypeError, ValueError) as exc:
        raise ValueError("Manual height and hue must be numeric.") from exc
    if not math.isfinite(manual_height) or not math.isfinite(manual_hue):
        raise ValueError("Manual height and hue must be finite values.")
    if not (0.0 <= manual_hue <= 179.0):
        raise ValueError("Manual hue must be between 0 and 179.")
    if manual_height <= 0.0:
        raise ValueError("Manual height must be greater than 0 cm.")
    return manual_height, manual_hue


def _reading_values(conn, record_id, manual_height, manual_hue) -> dict:
    """Errors, scores and status of a manual reading against its CV record,
    scored with the variety the record was captured under."""
    cv_row = conn.execute(
        """
        SELECT r.avg_height, r.avg_hue, v.*
        FROM records AS r LEFT JOIN varieties AS v ON v.id = r.variety_id
        WHERE r.id = ?
        """,
        (record_id,),
    ).fetchone()
    if cv_row is None:
        raise ValueError(f"CV record {record_id} was not found.")
    if cv_row["hue_lo"] is not None:
        colour = _row_colour(cv_row)
        height_rng = (cv_row["height_lo"], cv_row["height_hi"])
    else:
        colour, height_rng = _colour(), STANDARDS["height"]
    color_score, height_score, health_index = _health_index_scores(
        manual_height, manual_hue, colour, height_rng)
    return {
        "height_error": abs(float(cv_row["avg_height"]) - manual_height),
        "hue_error": abs(float(cv_row["avg_hue"]) - manual_hue),
        "color_score": color_score,
        "height_score": height_score,
        "health_index": health_index,
        "status": compute_test_status(manual_height, manual_hue, colour, height_rng),
    }


def insert_validation_reading(
    record_id: str,
    manual_height: float,
    manual_hue: float,
    notes: str = "",
) -> int:
    """Store one manual/reference measurement linked to a CV record."""
    manual_height, manual_hue = _clean_reading(manual_height, manual_hue)
    with _connect() as conn:
        v = _reading_values(conn, record_id, manual_height, manual_hue)
        cursor = conn.execute(
            """
            INSERT INTO validation_readings
                (record_id, created_at, manual_height, manual_hue,
                 height_error, hue_error, color_score, height_score,
                 health_index, status, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (record_id, datetime.now().isoformat(timespec="seconds"), manual_height, manual_hue,
             v["height_error"], v["hue_error"], v["color_score"], v["height_score"],
             v["health_index"], v["status"], (notes or "").strip()),
        )
        last_id = cursor.lastrowid
        return int(last_id) if last_id is not None else 0


def update_validation_reading(validation_id: int, manual_height, manual_hue, notes: str = "") -> None:
    """Change a manual reading; errors, scores and status are worked out again."""
    manual_height, manual_hue = _clean_reading(manual_height, manual_hue)
    with _connect() as conn:
        row = conn.execute("SELECT record_id FROM validation_readings WHERE id = ?",
                           (int(validation_id),)).fetchone()
        if row is None:
            raise ValueError("That validation reading no longer exists.")
        v = _reading_values(conn, row["record_id"], manual_height, manual_hue)
        conn.execute(
            """
            UPDATE validation_readings SET manual_height = ?, manual_hue = ?, height_error = ?,
                hue_error = ?, color_score = ?, height_score = ?, health_index = ?, status = ?,
                notes = ?
            WHERE id = ?
            """,
            (manual_height, manual_hue, v["height_error"], v["hue_error"], v["color_score"],
             v["height_score"], v["health_index"], v["status"], (notes or "").strip(),
             int(validation_id)),
        )


def delete_validation_reading(validation_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM validation_readings WHERE id = ?", (int(validation_id),))


def fetch_validation_pairs() -> list:
    """Return stored validation readings joined to their CV records."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT
                v.id AS validation_id,
                v.record_id,
                r.captured_at,
                r.plot,
                r.avg_height AS cv_height,
                r.height_report AS cv_height_report,
                r.avg_hue AS cv_hue,
                r.lab_l AS cv_lab_l,
                r.lab_a AS cv_lab_a,
                r.lab_b AS cv_lab_b,
                v.manual_height,
                v.manual_hue,
                v.height_error,
                v.hue_error,
                v.color_score,
                v.height_score,
                v.health_index,
                v.status,
                v.notes,
                v.created_at
            FROM validation_readings AS v
            JOIN records AS r ON r.id = v.record_id
            ORDER BY v.created_at DESC, v.id DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def validation_metrics() -> dict:
    """Live MAE / RMSE of the CV readings against the manual reference readings.

    Height error only counts pairs whose CV height was actually measured from
    the image; a record holding the placeholder would make the error mean
    nothing. n_height says how many pairs that leaves.
    """
    rows = fetch_validation_pairs()
    n = len(rows)
    measured = [r for r in rows if r.get("cv_height_report") != HEIGHT_NOT_MEASURED]
    height_errors = [float(r["height_error"]) for r in measured]
    hue_errors = [float(r["hue_error"]) for r in rows]

    def mae(errs):
        return sum(abs(e) for e in errs) / len(errs) if errs else None

    def rmse(errs):
        return math.sqrt(sum(e * e for e in errs) / len(errs)) if errs else None

    return {
        "n": n,
        "n_height": len(measured),
        "height_mae": mae(height_errors),
        "height_rmse": rmse(height_errors),
        "hue_mae": mae(hue_errors),
        "hue_rmse": rmse(hue_errors),
    }


def log_auto_drive_cycle(entry: dict) -> dict:
    """
    Persist one 5-second Auto Train Drive cycle into BOTH:
      1. SQLite `auto_drive_cycles` GPS path table in `ricetrack.db`
      2. JSON file `auto_drive_path.json` (GPS Path + Telemetry log)
    """
    logged_at = entry.get("logged_at") or datetime.now().isoformat(timespec="seconds")
    cycle_num = int(entry.get("cycle_num", 1))
    mode = str(entry.get("mode", "train_pulse"))
    direction = str(entry.get("direction", "forward"))
    interval_s = int(entry.get("interval_s", STANDARDS.get("auto_drive_s", 5)))
    lat = float(entry.get("lat", 15.67170))
    lon = float(entry.get("lon", 120.89280))
    gps_str = str(entry.get("gps") or f"{lat:.5f}, {lon:.5f}")
    sats = int(entry.get("sats", 0))
    roll = float(entry.get("roll", 0.0))
    pitch = float(entry.get("pitch", 0.0))
    speed_mps = float(entry.get("speed_mps", 0.6))
    median_hue = entry.get("median_hue")
    median_hue_val = float(median_hue) if median_hue is not None else None
    status = str(entry.get("status") or "Auto Drive")
    record_id = entry.get("record_id")

    with _connect() as conn:
        cursor = conn.execute(
            """
            INSERT INTO auto_drive_cycles
                (cycle_num, logged_at, mode, direction, interval_s,
                 gps, lat, lon, sats, roll, pitch, speed_mps,
                 median_hue, status, record_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cycle_num,
                logged_at,
                mode,
                direction,
                interval_s,
                gps_str,
                lat,
                lon,
                sats,
                roll,
                pitch,
                speed_mps,
                median_hue_val,
                status,
                record_id,
            ),
        )
        row_id = int(cursor.lastrowid or 0)
        rows = conn.execute(
            "SELECT * FROM auto_drive_cycles ORDER BY id ASC LIMIT 500"
        ).fetchall()

    path_list = [dict(r) for r in rows]
    payload = {
        "updated_at": logged_at,
        "total_cycles": len(path_list),
        "latest_cycle": cycle_num,
        "latest_direction": direction,
        "latest_gps": gps_str,
        "gps_path": path_list,
    }
    try:
        AUTO_DRIVE_JSON_PATH.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError:
        pass

    return {
        "id": row_id,
        "cycle_num": cycle_num,
        "logged_at": logged_at,
        "direction": direction,
        "gps": gps_str,
        "lat": lat,
        "lon": lon,
        "json_path": str(AUTO_DRIVE_JSON_PATH.name),
    }


def fetch_auto_drive_path(limit: int = 100) -> list:
    """Return logged Auto Train Drive GPS path waypoints ordered chronologically."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM auto_drive_cycles ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------------------
# Rice varieties (named healthy-range standards) and rover-wide settings
# ---------------------------------------------------------------------------
def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _row_bands(row) -> dict:
    """All four panel bands of a varieties row, filling any gap from defaults."""
    lo, hi = int(row["hue_lo"]), int(row["hue_hi"])
    fallback = default_lcc_panels(lo, hi)
    bands = {HEALTHY_PANEL: (lo, hi)}
    keys = row.keys()
    for n in (2, 3, 5):
        a, b = f"p{n}_lo", f"p{n}_hi"
        if a in keys and row[a] is not None and row[b] is not None:
            bands[n] = (int(row[a]), int(row[b]))
        else:
            bands[n] = fallback[n]
    return bands


def _variety_dict(row, record_count: int | None = None) -> dict:
    bands = _row_bands(row)
    d = {
        "id": row["id"],
        "name": row["name"],
        "hue": list(bands[HEALTHY_PANEL]),             # Panel 4, the healthy band
        "panels": {str(n): list(bands[n]) for n in PANEL_NUMS},
        "p5_healthy": _row_colour(row)["p5_healthy"],
        "color_weight": _row_colour(row)["color_weight"],
        "height": [float(row["height_lo"]), float(row["height_hi"])],
        "is_current": bool(row["is_current"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if record_count is not None:
        d["record_count"] = int(record_count)
    return d


def _clean_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("Give the variety a name.")
    if len(name) > VARIETY_NAME_MAX:
        raise ValueError(f"Keep the name to {VARIETY_NAME_MAX} characters or fewer.")
    return name


def _clean_bands(panels: dict) -> dict:
    """Validate the four LCC panel bands.

    Each band is whole-number hue within 0-179, low <= high, and the panels
    run in order without overlapping: 2 below 3 below 4 below 5. Gaps are
    allowed; a hue in a gap reads as "Out of range".
    """
    out = {}
    for n in PANEL_NUMS:
        raw = panels.get(n, panels.get(str(n)))
        try:
            lo, hi = (int(round(float(v))) for v in raw)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{PANEL_NAMES[n]} needs a low and a high hue.") from exc
        if lo < HUE_MIN or hi > HUE_MAX:
            raise ValueError(f"{PANEL_NAMES[n]} must stay within hue {HUE_MIN} to {HUE_MAX}.")
        if lo > hi:
            raise ValueError(f"{PANEL_NAMES[n]}: the low hue is above the high hue.")
        out[n] = (lo, hi)
    for below, above in zip(PANEL_NUMS, PANEL_NUMS[1:]):
        if out[above][0] <= out[below][1]:
            raise ValueError(
                f"{PANEL_NAMES[above]} must start above {PANEL_NAMES[below]} "
                f"(which ends at {out[below][1]})."
            )
    return out


def _clean_weight(weight) -> int:
    try:
        w = int(round(float(weight)))
    except (TypeError, ValueError) as exc:
        raise ValueError("Leaf color weight must be a number.") from exc
    if not COLOR_WEIGHT_MIN <= w <= COLOR_WEIGHT_MAX:
        raise ValueError(f"Leaf color weight must be between {COLOR_WEIGHT_MIN} and "
                         f"{COLOR_WEIGHT_MAX}%, so both color and height count.")
    return w


def _clean_height(height_lo, height_hi):
    try:
        height_lo, height_hi = float(height_lo), float(height_hi)
    except (TypeError, ValueError) as exc:
        raise ValueError("Height range must be numbers.") from exc
    if not (math.isfinite(height_lo) and math.isfinite(height_hi)):
        raise ValueError("Height range must be finite numbers.")
    if height_lo > height_hi:
        raise ValueError("The lowest healthy height is above the highest.")
    if height_lo < HEIGHT_MIN or height_hi > HEIGHT_MAX:
        raise ValueError(f"Height range must stay within {HEIGHT_MIN} to {HEIGHT_MAX} cm.")
    return round(height_lo, 1), round(height_hi, 1)


def _panel_args(bands: dict) -> tuple:
    """Column values in the order hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, p5_lo, p5_hi."""
    return (bands[4][0], bands[4][1], bands[2][0], bands[2][1],
            bands[3][0], bands[3][1], bands[5][0], bands[5][1])


def list_varieties() -> list:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT v.*, (SELECT COUNT(*) FROM records r WHERE r.variety_id = v.id) AS n
            FROM varieties AS v ORDER BY v.name COLLATE NOCASE
            """
        ).fetchall()
    return [_variety_dict(r, r["n"]) for r in rows]


def get_variety(variety_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT v.*, (SELECT COUNT(*) FROM records r WHERE r.variety_id = v.id) AS n
            FROM varieties AS v WHERE v.id = ?
            """,
            (int(variety_id),),
        ).fetchone()
    return _variety_dict(row, row["n"]) if row else None


def get_current_variety() -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM varieties WHERE is_current = 1 ORDER BY id LIMIT 1"
        ).fetchone()
    return _judging_dict(row)


def get_judging_variety(variety_id) -> dict | None:
    """A variety in the same form as get_current_variety(), or None."""
    if variety_id is None:
        return None
    with _connect() as conn:
        row = conn.execute("SELECT * FROM varieties WHERE id = ?", (int(variety_id),)).fetchone()
    return _judging_dict(row)


def _judging_dict(row) -> dict | None:
    if row is None:
        return None
    return {
        "id": row["id"], "name": row["name"],
        "hue_lo": int(row["hue_lo"]), "hue_hi": int(row["hue_hi"]),
        "height_lo": float(row["height_lo"]), "height_hi": float(row["height_hi"]),
        "bands": _row_bands(row),
        "p5_healthy": _row_colour(row)["p5_healthy"],
        "color_weight": _row_colour(row)["color_weight"],
    }


def create_variety(name, panels: dict, height_lo, height_hi, p5_healthy: bool = True,
                   color_weight=DEFAULT_COLOR_WEIGHT) -> dict:
    """Add a variety. `panels` maps 2, 3, 4, 5 to (low, high) hue."""
    name = _clean_name(name)
    color_weight = _clean_weight(color_weight)
    bands = _clean_bands(panels)
    height_lo, height_hi = _clean_height(height_lo, height_hi)
    now = _now()
    try:
        with _connect() as conn:
            cur = conn.execute(
                "INSERT INTO varieties (name, hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, "
                "p5_lo, p5_hi, height_lo, height_hi, p5_healthy, color_weight, is_current, "
                "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (name, *_panel_args(bands), height_lo, height_hi, int(bool(p5_healthy)),
                 color_weight, now, now),
            )
            new_id = int(cur.lastrowid)
    except sqlite3.IntegrityError as exc:
        raise ValueError(f'A variety named "{name}" already exists.') from exc
    return get_variety(new_id)


def update_variety(variety_id: int, name, panels: dict | None = None,
                   height_lo=None, height_hi=None, p5_healthy: bool | None = None,
                   color_weight=None) -> dict:
    """Rename a variety and/or save its panel bands and height range, then
    re-judge that variety's records. Anything left as None keeps its value."""
    existing = get_variety(variety_id)
    if existing is None:
        raise ValueError("That variety no longer exists.")
    name = _clean_name(name)
    bands = _clean_bands(panels if panels is not None else existing["panels"])
    color_weight = _clean_weight(existing["color_weight"] if color_weight is None else color_weight)
    height_lo, height_hi = _clean_height(
        existing["height"][0] if height_lo is None else height_lo,
        existing["height"][1] if height_hi is None else height_hi,
    )
    try:
        with _connect() as conn:
            conn.execute(
                "UPDATE varieties SET name = ?, hue_lo = ?, hue_hi = ?, p2_lo = ?, p2_hi = ?, "
                "p3_lo = ?, p3_hi = ?, p5_lo = ?, p5_hi = ?, height_lo = ?, height_hi = ?, "
                "p5_healthy = ?, color_weight = ?, updated_at = ? WHERE id = ?",
                (name, *_panel_args(bands), height_lo, height_hi,
                 int(existing["p5_healthy"] if p5_healthy is None else bool(p5_healthy)),
                 color_weight, _now(), int(variety_id)),
            )
            if name != existing["name"]:
                # Records keep the id; refresh the display name they carry.
                conn.execute("UPDATE records SET variant = ? WHERE variety_id = ?",
                             (name, int(variety_id)))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f'A variety named "{name}" already exists.') from exc

    recompute_variety_statuses(int(variety_id))
    if existing["is_current"]:
        load_standards()
    return get_variety(variety_id)


def set_current_variety(variety_id: int) -> dict:
    if get_variety(variety_id) is None:
        raise ValueError("That variety no longer exists.")
    with _connect() as conn:
        conn.execute("UPDATE varieties SET is_current = 0 WHERE is_current = 1")
        conn.execute("UPDATE varieties SET is_current = 1 WHERE id = ?", (int(variety_id),))
    load_standards()
    return get_variety(variety_id)


def delete_variety(variety_id: int) -> None:
    v = get_variety(variety_id)
    if v is None:
        return
    if v["is_current"]:
        raise ValueError("Set another variety as the current standard before deleting this one.")
    if v.get("record_count"):
        n = v["record_count"]
        raise ValueError(
            f"{v['name']} has {n} record{'s' if n != 1 else ''} judged against it, "
            "so it is kept. Rename it instead if the name is wrong."
        )
    with _connect() as conn:
        conn.execute("DELETE FROM varieties WHERE id = ?", (int(variety_id),))


def get_rover_settings() -> dict:
    return {key: STANDARDS.get(key, spec[1]) for key, spec in ROVER_SETTINGS.items()}


def save_rover_settings(values: dict) -> dict:
    """Validate and persist rover-wide settings, and apply them to STANDARDS."""
    clean = {}
    for key, (kind, _default, lo, hi) in ROVER_SETTINGS.items():
        if key not in values or values[key] is None:
            continue
        try:
            val = kind(values[key]) if kind is float else int(round(float(values[key])))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{key} must be a number.") from exc
        if not (lo <= val <= hi) or (kind is float and not math.isfinite(val)):
            raise ValueError(f"{key} must be between {lo:g} and {hi:g}.")
        clean[key] = round(val, 2) if kind is float else val
    with _connect() as conn:
        for key, val in clean.items():
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (f"rover.{key}", json.dumps(val)),
            )
    STANDARDS.update(clean)
    return get_rover_settings()


def load_standards() -> None:
    """Make STANDARDS reflect the stored current variety and rover settings.

    Everything that judges a capture (vision.classify_hue, insert_record,
    compute_test_status) reads STANDARDS, so this is what "set as the current
    standard" ultimately does.
    """
    current = get_current_variety()
    if current is not None:
        STANDARDS["variety"] = current["name"]
        STANDARDS["hue"] = (current["hue_lo"], current["hue_hi"])
        STANDARDS["height"] = (current["height_lo"], current["height_hi"])
        STANDARDS["lcc_panels"] = dict(current["bands"])
        STANDARDS["p5_healthy"] = current["p5_healthy"]
        STANDARDS["color_weight"] = current["color_weight"]

    with _connect() as conn:
        rows = conn.execute(
            "SELECT key, value FROM app_settings WHERE key LIKE 'rover.%'"
        ).fetchall()
    stored = {r["key"][len("rover."):]: r["value"] for r in rows}
    for key, (kind, default, lo, hi) in ROVER_SETTINGS.items():
        if key in stored:
            try:
                val = kind(json.loads(stored[key]))
                if lo <= val <= hi:
                    STANDARDS[key] = val
                    continue
            except (TypeError, ValueError):
                pass
        STANDARDS.setdefault(key, default)


def _seed_and_migrate() -> bool:
    """First-run setup, safe to repeat on every start.

    Returns True when existing records were changed and need re-judging.
    """
    now = _now()
    changed = False
    with _connect() as conn:
        n = conn.execute("SELECT COUNT(*) FROM varieties").fetchone()[0]
        if n == 0:
            from common import lcc_bands
            h_lo, h_hi = STANDARDS["height"]
            conn.execute(
                "INSERT INTO varieties (name, hue_lo, hue_hi, p2_lo, p2_hi, p3_lo, p3_hi, "
                "p5_lo, p5_hi, height_lo, height_hi, is_current, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
                (STANDARDS["variety"], *_panel_args(lcc_bands()),
                 float(h_lo), float(h_hi), now, now),
            )

        # Varieties saved before panels 2, 3 and 5 were per-variety only have a
        # healthy band. Lay the other three around it, once.
        for row in conn.execute(
                "SELECT id, hue_lo, hue_hi FROM varieties WHERE p2_lo IS NULL").fetchall():
            b = default_lcc_panels(row["hue_lo"], row["hue_hi"])
            conn.execute(
                "UPDATE varieties SET p2_lo = ?, p2_hi = ?, p3_lo = ?, p3_hi = ?, "
                "p5_lo = ?, p5_hi = ? WHERE id = ?",
                (b[2][0], b[2][1], b[3][0], b[3][1], b[5][0], b[5][1], row["id"]),
            )
        # Exactly one current standard.
        if conn.execute("SELECT COUNT(*) FROM varieties WHERE is_current = 1").fetchone()[0] == 0:
            conn.execute(
                "UPDATE varieties SET is_current = 1 WHERE id = (SELECT MIN(id) FROM varieties)")

        current = conn.execute(
            "SELECT id, name FROM varieties WHERE is_current = 1 ORDER BY id LIMIT 1").fetchone()

        # Records from before varieties existed belong to the original standard.
        # Their variant was the hard-coded default, so give them its full name.
        conn.execute(
            "UPDATE records SET variant = ? WHERE variety_id IS NULL AND variant = ?",
            (current["name"], DEFAULT_VARIANT),
        )
        cur = conn.execute("UPDATE records SET variety_id = ? WHERE variety_id IS NULL",
                           (current["id"],))
        changed = changed or cur.rowcount > 0

        # Older builds stored the 100 cm placeholder as a "healthy" measured
        # height. Nothing ever measured it, so mark those rows honestly, once.
        done = conn.execute(
            "SELECT 1 FROM app_settings WHERE key = 'migration.height_placeholder'").fetchone()
        if not done:
            cur = conn.execute(
                "UPDATE records SET height_report = ? WHERE avg_height = ? AND height_report = ?",
                (HEIGHT_NOT_MEASURED, DEFAULT_AVG_HEIGHT, DEFAULT_HEIGHT_REPORT),
            )
            changed = changed or cur.rowcount > 0
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.height_placeholder', ?)",
                (json.dumps(now),),
            )

        # Panel 5 now counts as healthy by default and the Health Index scores
        # changed, so every verdict and validation score is refreshed once.
        if not conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'migration.hi_verdict_v3'").fetchone():
            changed = changed or conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] > 0
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.hi_verdict_v3', ?)",
                (json.dumps(now),),
            )

        # Field map: start with the example plot from the PhilRice test field.
        if not conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'migration.example_plot'").fetchone():
            if conn.execute("SELECT COUNT(*) FROM plots").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO plots (name, variety_id, corners, created_at) VALUES (?, ?, ?, ?)",
                    (EXAMPLE_PLOT[0], current["id"], json.dumps(EXAMPLE_PLOT[1]), now))
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.example_plot', ?)",
                (json.dumps(now),))

        # Records from before images were saved as files: write their database
        # thumbnail to captures/<day>/<id>_thumbnail.jpg so every record has a file.
        if not conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'migration.thumbnail_files'").fetchone():
            for r in conn.execute(
                    "SELECT id, captured_at, image FROM records "
                    "WHERE (file_path IS NULL OR file_path = '') AND image IS NOT NULL").fetchall():
                full_rel, _seg = save_capture_images(r["id"], r["captured_at"], thumb_bytes=r["image"])
                if full_rel:
                    conn.execute("UPDATE records SET file_path = ? WHERE id = ?", (full_rel, r["id"]))
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('migration.thumbnail_files', ?)",
                (json.dumps(now),))

        # Date-based record IDs (2026-11-23-01) instead of plot-based ones.
        if not conn.execute(
                "SELECT 1 FROM app_settings WHERE key = 'migration.date_ids'").fetchone():
            if _rename_records_to_date_ids(conn):
                changed = True
            conn.execute("INSERT INTO app_settings (key, value) VALUES ('migration.date_ids', ?)",
                         (json.dumps(now),))

        # Persist the rover settings the first time so later edits have a row.
        for key, (kind, default, _lo, _hi) in ROVER_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                (f"rover.{key}", json.dumps(STANDARDS.get(key, default))),
            )
    return changed



# ---------------------------------------------------------------------------
# Field map: plots and which plot each capture belongs to
# ---------------------------------------------------------------------------
# The rover stops on the air strip beside a plot and faces it, so its GPS
# position is just outside the plot. A capture belongs to the nearest plot,
# as long as that plot is within MAX_PLOT_DISTANCE_M (the NEO-6M is only
# accurate to a few metres, and the air strip line given for PhilRice is
# about 18 m from the example plot).
MAX_PLOT_DISTANCE_M = 25.0
PLOT_NAME_MAX = 30

# The plot from the PhilRice test field, added on the first run.
EXAMPLE_PLOT = ("Plot 1", [[15.671253, 120.894869], [15.671240, 120.894940],
                           [15.671140, 120.894917], [15.671147, 120.894846]])


def parse_gps(text):
    """'15.67125, 120.89487' -> (15.67125, 120.89487), or None."""
    try:
        lat, lon = (float(v) for v in str(text).split(","))
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return lat, lon


def _to_metres(lat, lon, lat0, lon0):
    """Flat x/y in metres around (lat0, lon0). Fine over a few hundred metres."""
    x = (lon - lon0) * 111320.0 * math.cos(math.radians(lat0))
    y = (lat - lat0) * 110540.0
    return x, y


def _distance_to_plot_m(lat, lon, corners) -> float:
    """0 inside the plot, otherwise the distance in metres to its nearest edge."""
    pts = [_to_metres(a, b, lat, lon) for a, b in corners]   # the point itself is (0, 0)
    inside = False
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        if (y1 > 0) != (y2 > 0) and 0 < x1 + (0 - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    if inside:
        return 0.0
    best = float("inf")
    for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]):
        dx, dy = x2 - x1, y2 - y1
        length2 = dx * dx + dy * dy
        t = 0.0 if length2 == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / length2))
        best = min(best, math.hypot(x1 + t * dx, y1 + t * dy))
    return best


def _plot_dict(row) -> dict:
    return {"id": row["id"], "name": row["name"], "variety_id": row["variety_id"],
            "corners": json.loads(row["corners"])}


def list_plots() -> list:
    with _connect() as conn:
        rows = conn.execute("SELECT * FROM plots ORDER BY name COLLATE NOCASE").fetchall()
    return [_plot_dict(r) for r in rows]


def nearest_plot(gps_text, plots=None):
    """The plot a capture at this GPS position belongs to, or None."""
    pos = parse_gps(gps_text)
    if pos is None:
        return None
    best, best_d = None, MAX_PLOT_DISTANCE_M
    for p in plots if plots is not None else list_plots():
        d = _distance_to_plot_m(pos[0], pos[1], p["corners"])
        if d <= best_d:
            best, best_d = p, d
    return best


def _clean_plot(name, corners, variety_id):
    name = " ".join(str(name or "").split())
    if not name:
        raise ValueError("Give the plot a name.")
    if len(name) > PLOT_NAME_MAX:
        raise ValueError(f"Keep the plot name to {PLOT_NAME_MAX} characters or fewer.")
    if name.lower() == UNASSIGNED_PLOT.lower():
        raise ValueError(f'"{UNASSIGNED_PLOT}" is reserved. Pick another name.')
    try:
        pts = [[float(a), float(b)] for a, b in corners]
    except (TypeError, ValueError) as exc:
        raise ValueError("Each corner needs a latitude and a longitude.") from exc
    if len(pts) < 3:
        raise ValueError("A plot needs at least 3 corners.")
    for lat, lon in pts:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError(f"{lat}, {lon} is not a valid coordinate.")
    if variety_id is not None and get_variety(int(variety_id)) is None:
        raise ValueError("That rice variety no longer exists.")
    return name, pts, (int(variety_id) if variety_id is not None else None)


def reassign_plots() -> int:
    """Put every record with a GPS fix in its nearest plot again, and judge it
    against that plot's variety (if the plot has one). Called after plots are
    added, moved, deleted or given another variety. Records edited by hand in
    the Records tab (manual = 1) are left alone. Record IDs do not change."""
    plots = list_plots()
    names = {v["id"]: v["name"] for v in list_varieties()}
    changed, touched_varieties = 0, set()
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, gps, plot, plot_id, variety_id FROM records WHERE manual = 0").fetchall()
        for r in rows:
            if parse_gps(r["gps"]) is None:
                continue
            match = nearest_plot(r["gps"], plots)
            plot_id, plot = (match["id"], match["name"]) if match else (None, UNASSIGNED_PLOT)
            variety_id = r["variety_id"]
            if match and match["variety_id"] is not None:
                variety_id = match["variety_id"]
            if (r["plot_id"], r["plot"], r["variety_id"]) != (plot_id, plot, variety_id):
                conn.execute(
                    "UPDATE records SET plot_id = ?, plot = ?, variety_id = ?, "
                    "variant = COALESCE(?, variant) WHERE id = ?",
                    (plot_id, plot, variety_id, names.get(variety_id), r["id"]))
                changed += 1
                if r["variety_id"] != variety_id:
                    touched_varieties.update(v for v in (r["variety_id"], variety_id) if v is not None)
    for vid in touched_varieties:
        recompute_variety_statuses(vid)
    return changed


def save_plot(plot_id, name, corners, variety_id) -> dict:
    """Create (plot_id None) or update a plot, then re-sort the records."""
    name, pts, variety_id = _clean_plot(name, corners, variety_id)
    try:
        with _connect() as conn:
            if plot_id is None:
                cur = conn.execute(
                    "INSERT INTO plots (name, variety_id, corners, created_at) VALUES (?, ?, ?, ?)",
                    (name, variety_id, json.dumps(pts), _now()))
                plot_id = cur.lastrowid
            else:
                if not conn.execute("SELECT 1 FROM plots WHERE id = ?", (int(plot_id),)).fetchone():
                    raise ValueError("That plot no longer exists.")
                conn.execute("UPDATE plots SET name = ?, variety_id = ?, corners = ? WHERE id = ?",
                             (name, variety_id, json.dumps(pts), int(plot_id)))
                conn.execute("UPDATE records SET plot = ? WHERE plot_id = ?", (name, int(plot_id)))
    except sqlite3.IntegrityError as exc:
        raise ValueError(f'A plot named "{name}" already exists.') from exc
    reassign_plots()
    return next(p for p in list_plots() if p["id"] == int(plot_id))


def delete_plot(plot_id) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM plots WHERE id = ?", (int(plot_id),))
        conn.execute("UPDATE records SET plot_id = NULL, plot = ? WHERE plot_id = ?",
                     (UNASSIGNED_PLOT, int(plot_id)))
    reassign_plots()


def capture_dates() -> list:
    """Every day with at least one capture, newest first (YYYY-MM-DD)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT substr(captured_at, 1, 10) AS d FROM records ORDER BY d DESC"
        ).fetchall()
    return [r["d"] for r in rows]


def _color_and_height(r, v) -> dict:
    """Plain-language colour and height status of one record, judged against
    the variety it was captured under (v, a varieties row or None)."""
    colour = _row_colour(v) if v is not None else _colour()
    height_rng = (v["height_lo"], v["height_hi"]) if v is not None else STANDARDS["height"]
    color_ok = hue_is_healthy(float(r["avg_hue"]), colour["bands"], colour["p5_healthy"])
    tone = (r["leaf_report"] or "").strip()
    if r["height_report"] == HEIGHT_NOT_MEASURED:
        height_text, height_ok = "Not measured", None
    elif float(r["avg_height"]) < height_rng[0]:
        height_text, height_ok = "Stunted", False
    elif float(r["avg_height"]) > height_rng[1]:
        height_text, height_ok = "Too tall", False
    else:
        height_text, height_ok = "Healthy", True
    pos = parse_gps(r["gps"])
    return {
        "id": r["id"],
        "time": r["captured_at"][11:16],
        "lat": pos[0] if pos else None,
        "lon": pos[1] if pos else None,
        "plot": r["plot"],
        "color": "Healthy" if color_ok else "Needs Inspection",
        "color_detail": tone[:1].upper() + tone[1:] if tone else "Unknown",
        "height": "No data" if height_ok is None else ("Healthy" if height_ok else "Needs Inspection"),
        "height_detail": height_text,
        "height_cm": None if height_ok is None else round(float(r["avg_height"]), 1),
        "status": r["status"],
        "health_index": r["health_index"],
    }


def map_overview(day: str | None) -> dict:
    """Everything the Field map tab shows for one inspection day.

    Each plot gets its captures from that day (newest first). The plot's
    summary is its newest capture; a plot with none that day says "No data".
    """
    dates = capture_dates()
    if day not in dates:
        day = dates[0] if dates else None
    with _connect() as conn:
        varieties = {v["id"]: v for v in conn.execute("SELECT * FROM varieties").fetchall()}
        recs = [] if day is None else conn.execute(
            "SELECT * FROM records WHERE substr(captured_at, 1, 10) = ? ORDER BY captured_at DESC",
            (day,)).fetchall()
    by_plot = {}
    for r in recs:
        by_plot.setdefault(r["plot_id"], []).append(
            _color_and_height(r, varieties.get(r["variety_id"])))
    plots = []
    for p in list_plots():
        v = varieties.get(p["variety_id"])
        caps = by_plot.get(p["id"], [])
        plots.append({**p, "variety": v["name"] if v else None,
                      "latest": caps[0] if caps else None, "captures": caps})
    # Every capture of the day with a GPS fix, for the pins on the map.
    pins = [c for caps in by_plot.values() for c in caps if c["lat"] is not None]
    return {"dates": dates, "date": day, "plots": plots, "pins": pins,
            "unassigned": len(by_plot.get(None, []))}


# ---------------------------------------------------------------------------
# Editing and deleting records (Records tab)
# ---------------------------------------------------------------------------
HEIGHT_EDIT_MIN, HEIGHT_EDIT_MAX = 1, 300   # cm


def update_record(record_id, plot_choice, variety_id, gps, height="keep") -> dict:
    """Change where a record belongs, what it is judged against, and its height.

    height: a number (cm), None (not measured), or "keep" to leave it as is.
    A height that differs from the stored one is marked as entered by hand
    and its min/max are cleared, since nothing measured them.

    plot_choice: "auto" (nearest plot to the GPS, as for a new capture),
    "none" (no plot), or a plot id. A record set to a plot by hand, or to
    "none", is marked manual so later plot edits don't move it.
    """
    gps = " ".join(str(gps or "").split())
    if gps and parse_gps(gps) is None:
        raise ValueError("GPS must be written as: latitude, longitude")
    variety = get_judging_variety(variety_id)
    if variety is None:
        raise ValueError("Pick a rice variety.")
    with _connect() as conn:
        old = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    if old is None:
        raise ValueError("That record no longer exists.")

    if plot_choice == "auto":
        manual = 0
        match = nearest_plot(gps)
        plot_id, plot = (match["id"], match["name"]) if match else (None, UNASSIGNED_PLOT)
        if match and match["variety_id"] is not None:
            variety = get_judging_variety(match["variety_id"]) or variety
    elif plot_choice == "none":
        manual, plot_id, plot = 1, None, UNASSIGNED_PLOT
    else:
        chosen = next((p for p in list_plots() if p["id"] == int(plot_choice)), None)
        if chosen is None:
            raise ValueError("That plot no longer exists.")
        manual, plot_id, plot = 1, chosen["id"], chosen["name"]

    # Height
    old_measured = old["height_report"] != HEIGHT_NOT_MEASURED
    old_height = round(float(old["avg_height"]), 1) if old_measured else None
    if height != "keep":
        if height is not None:
            try:
                height = round(float(height), 1)
            except (TypeError, ValueError) as exc:
                raise ValueError("Height must be a number in cm.") from exc
            if not HEIGHT_EDIT_MIN <= height <= HEIGHT_EDIT_MAX:
                raise ValueError(f"Height must be between {HEIGHT_EDIT_MIN} and {HEIGHT_EDIT_MAX} cm.")
        if height == old_height:
            height = "keep"

    with _connect() as conn:
        conn.execute(
            "UPDATE records SET gps = ?, plot = ?, plot_id = ?, variety_id = ?, variant = ?, "
            "manual = ? WHERE id = ?",
            (gps, plot, plot_id, variety["id"], variety["name"], manual, record_id))
        if height != "keep":
            if height is None:
                conn.execute(
                    "UPDATE records SET avg_height = ?, height_report = ?, min_height = NULL, "
                    "max_height = NULL, height_manual = 0 WHERE id = ?",
                    (DEFAULT_AVG_HEIGHT, HEIGHT_NOT_MEASURED, record_id))
            else:
                # "healthy" is a placeholder; the re-judge below sets the real verdict.
                conn.execute(
                    "UPDATE records SET avg_height = ?, height_report = 'healthy', min_height = NULL, "
                    "max_height = NULL, height_manual = 1 WHERE id = ?",
                    (height, record_id))
    # Re-judge against the (possibly new) variety; the old one's records too.
    for vid in {old["variety_id"], variety["id"]} - {None}:
        recompute_variety_statuses(vid)
    return fetch_record(record_id)


def fetch_record(record_id) -> dict | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
    return dict(row) if row else None


def delete_record(record_id) -> None:
    """Delete a record, its validation readings and its image files."""
    rec = fetch_record(record_id)
    if rec is None:
        return
    with _connect() as conn:
        conn.execute("DELETE FROM validation_readings WHERE record_id = ?", (record_id,))
        conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
    for rel in (rec.get("file_path"), rec.get("seg_path")):
        path = record_file(rel)
        if path is not None:
            try:
                path.unlink()
            except OSError as exc:
                print(f"[RiceTrack] Could not delete {path}: {exc}")

init_db()
_migrated = _seed_and_migrate()
load_standards()
if _migrated:
    # Pre-existing records now follow the rules above (height only judged
    # when measured), so bring their verdicts up to date once.
    recompute_all_statuses()

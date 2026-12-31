"""
rover_sync.py
-------------
The "Sync" button on the Records tab. It runs on the laptop's copy of RiceTrack
and talks to the copy on the rover's Raspberry Pi over the rover's Wi-Fi.

  1. Both databases are merged: records, validation readings, sites, plots and
     varieties. The newer edit wins, and a deletion on one side is repeated on
     the other. Rover settings and the choice of current standard stay separate.
  2. Photos move from the Pi to the laptop's captures folder. The Pi deletes a
     photo only after the laptop has saved it, read it back from disk, and sent
     a checksum that matches the Pi's own file. An interrupted sync loses
     nothing: press Sync again and it carries on.

Both computers need this file and the matching database.py and web_app.py.
"""

import base64
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import threading
import time
from urllib.parse import urlsplit
import urllib.error
import urllib.request
import uuid

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

import database

PROTOCOL = 1
DEFAULT_ROVER_URL = "http://192.168.4.50:8000"      # the Pi's fixed address on RiceTrack-Rover
INSTANCE = uuid.uuid4().hex                          # tells this running copy from the other one
THUMBS_PER_REQUEST = 40
MAX_PHOTO_BYTES = 64 * 1024 * 1024
PHOTO_TRIES = 3
BACKUPS_KEPT = 5
ID_RE = re.compile(r"\d{4}-\d{2}-\d{2}-\d{2,}")

# Columns copied as they are. References to other tables travel as uids.
VARIETY_COLS = ("name", "hue_lo", "hue_hi", "p2_lo", "p2_hi", "p3_lo", "p3_hi", "p5_lo", "p5_hi",
                "p5_healthy", "color_weight", "height_lo", "height_hi", "created_at", "updated_at")
SITE_COLS = ("name", "path", "created_at", "updated_at")
PLOT_COLS = ("name", "corners", "created_at", "updated_at")
RECORD_FIXED = ("captured_at", "avg_hue", "leaf_report", "status", "health_index", "lab_l", "lab_a",
                "lab_b", "hue_method", "segmentation_v_min", "dgci")
RECORD_EDITABLE = ("gps", "avg_height", "min_height", "max_height", "height_report",
                   "plot_manual", "updated_at")
VALIDATION_COLS = ("created_at", "updated_at", "manual_height", "manual_panel", "manual_hue",
                   "height_error", "panel_error", "color_score", "height_score", "health_index",
                   "status", "notes")

router = APIRouter()
_hub = None
_is_pi = lambda: False      # replaced by setup()


def setup(app, hub, is_pi):
    global _hub, _is_pi
    _hub, _is_pi = hub, is_pi
    app.include_router(router)


def is_rover() -> bool:
    role = os.environ.get("RICETRACK_ROLE", "").lower()
    return role == "rover" if role in ("rover", "device") else _is_pi()


class SyncError(Exception):
    """A problem to show to the person pressing Sync."""


# ---------------------------------------------------------------------------
# Reading one database as plain data
# ---------------------------------------------------------------------------
def _pick(row, cols) -> dict:
    return {c: row[c] for c in cols}


def export_state(conn) -> dict:
    """Everything that is synced, without the images."""
    device = socket.gethostname()
    varieties = conn.execute("SELECT * FROM varieties ORDER BY id").fetchall()
    sites = conn.execute("SELECT * FROM sites ORDER BY id").fetchall()
    plots = conn.execute("SELECT * FROM plots ORDER BY id").fetchall()
    v_uid = {v["id"]: v["uid"] for v in varieties}
    s_uid = {s["id"]: s["uid"] for s in sites}
    p_uid = {p["id"]: p["uid"] for p in plots}

    records, r_uid = [], {}
    cols = ", ".join(("id", "uid", "variant", "plot", "plot_id", "variety_id", "file_path",
                      "seg_path", "photo_device") + RECORD_FIXED + RECORD_EDITABLE)
    for r in conn.execute(f"SELECT {cols} FROM records ORDER BY captured_at, id"):
        r_uid[r["id"]] = r["uid"]
        full, seg = database.record_file(r["file_path"]), database.record_file(r["seg_path"])
        records.append({
            "uid": r["uid"], "id": r["id"], "variant": r["variant"], "plot": r["plot"],
            "plot_uid": p_uid.get(r["plot_id"]), "variety_uid": v_uid.get(r["variety_id"]),
            "full_bytes": full.stat().st_size if full else 0,
            "seg_bytes": seg.stat().st_size if seg else 0,
            "full_is_thumb": bool(full and full.stem.endswith("_thumbnail")),
            "photo_device": device if full else r["photo_device"],
            **_pick(r, RECORD_FIXED), **_pick(r, RECORD_EDITABLE)})
    return {
        "protocol": PROTOCOL,
        "varieties": [{"uid": v["uid"], "is_current": v["is_current"], **_pick(v, VARIETY_COLS)}
                      for v in varieties],
        "sites": [{"uid": s["uid"], **_pick(s, SITE_COLS)} for s in sites],
        "plots": [{"uid": p["uid"], "site_uid": s_uid.get(p["site_id"]),
                   "variety_uid": v_uid.get(p["variety_id"]), **_pick(p, PLOT_COLS)} for p in plots],
        "records": records,
        "validation": [{"uid": v["uid"], "record_uid": r_uid[v["record_id"]],
                        **_pick(v, VALIDATION_COLS)}
                       for v in conn.execute("SELECT * FROM validation_readings ORDER BY id")
                       if v["record_id"] in r_uid],
        "deleted": {r["uid"]: r["kind"] for r in conn.execute("SELECT uid, kind FROM sync_deleted")},
    }


def _revision(state: dict) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


def _thumbs(conn, uids) -> dict:
    out = {}
    for uid in uids:
        row = conn.execute("SELECT image FROM records WHERE uid = ?", (uid,)).fetchone()
        if row and row["image"]:
            out[uid] = base64.b64encode(bytes(row["image"])).decode("ascii")
    return out


# ---------------------------------------------------------------------------
# Merging the other side's data into this database
# ---------------------------------------------------------------------------
def _version(kind: str, row: dict) -> tuple:
    """Which of two copies of a row is newer: the larger one."""
    stamp = row.get("updated_at") or ""
    if kind == "varieties":          # a standard nobody has edited loses to an edited one
        return (stamp != row["created_at"], stamp)
    if kind == "sites":
        name, pts = database.EXAMPLE_SITE
        untouched = row["name"] == name and row["path"] == json.dumps(pts)
        return (bool(stamp) or not untouched, stamp)
    if kind == "plots":
        name, pts = database.EXAMPLE_PLOT
        untouched = row["name"] == name and row["corners"] == json.dumps(pts)
        return (bool(stamp) or not untouched, stamp)
    if kind == "records":
        return (stamp, bool(row["plot_manual"]),
                row["height_report"] != database.HEIGHT_NOT_MEASURED)
    return (stamp,)


def _incoming_wins(kind, mine, theirs, ties_to_them) -> bool:
    a, b = _version(kind, mine), _version(kind, theirs)
    return b > a or (b == a and ties_to_them)


def _free_name(conn, table, name) -> str:
    n = 2
    while True:
        tail = f" ({n})"
        candidate = name[:30 - len(tail)] + tail
        if not conn.execute(f"SELECT 1 FROM {table} WHERE name = ?", (candidate,)).fetchone():
            return candidate
        n += 1


def _merge_named(conn, kind, cols, incoming, ties_to_them, extra) -> dict:
    """Varieties, sites and plots: add the missing ones, update the older ones."""
    counts = {"added": 0, "updated": 0}
    local = {r["uid"]: dict(r) for r in conn.execute(f"SELECT * FROM {kind}")}
    todo = []
    for row in incoming:
        mine = local.get(row["uid"])
        values = {**_pick(row, cols), **extra(row)}
        if mine is None:
            todo.append((row, values, None))
        elif any(mine[k] != v for k, v in values.items()) and \
                _incoming_wins(kind, mine, row, ties_to_them):
            todo.append((row, values, mine))
    # Two rows may have swapped names, so free the old names first.
    for row, _values, mine in todo:
        if mine:
            conn.execute(f"UPDATE {kind} SET name = ? WHERE uid = ?", ("~" + row["uid"], row["uid"]))
    for row, values, mine in todo:
        clash = conn.execute(f"SELECT uid, name FROM {kind} WHERE name = ?", (row["name"],)).fetchone()
        if clash:
            conn.execute(f"UPDATE {kind} SET name = ?, updated_at = ? WHERE uid = ?",
                         (_free_name(conn, kind, clash["name"]), database._now(), clash["uid"]))
        if mine:
            conn.execute(f"UPDATE {kind} SET {', '.join(k + ' = ?' for k in values)} WHERE uid = ?",
                         (*values.values(), row["uid"]))
            counts["updated"] += 1
        else:
            values["uid"] = row["uid"]
            conn.execute(f"INSERT INTO {kind} ({', '.join(values)}) "
                         f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
            counts["added"] += 1
    return counts


def _adopt_by_name(conn, remote, gone):
    """First sync: a site, plot or variety with the same name on both sides is
    the same one, so give ours the rover's uid."""
    for kind in ("varieties", "sites", "plots"):
        theirs = {r["uid"] for r in remote[kind]}
        for row in remote[kind]:
            if row["uid"] in gone or conn.execute(
                    f"SELECT 1 FROM {kind} WHERE uid = ?", (row["uid"],)).fetchone():
                continue
            mine = conn.execute(f"SELECT * FROM {kind} WHERE name = ?", (row["name"],)).fetchone()
            if mine is None or mine["uid"] in theirs or mine["uid"] in gone:
                continue
            if kind == "plots":       # "Plot 1" of another site is another plot
                site = conn.execute("SELECT uid FROM sites WHERE id = ?", (mine["site_id"],)).fetchone()
                if (site["uid"] if site else None) != row["site_uid"]:
                    continue
            conn.execute(f"UPDATE {kind} SET uid = ? WHERE id = ?", (row["uid"], mine["id"]))


def _renumber(conn, remote_records, trash) -> int:
    """Give our records the same IDs as on the rover. A record of ours whose ID
    is used there for another photo moves to the next free number."""
    theirs = {r["uid"]: r["id"] for r in remote_records if ID_RE.fullmatch(str(r["id"]))}
    taken = set(theirs.values())
    mine = conn.execute("SELECT uid, id, captured_at, file_path, seg_path FROM records "
                        "ORDER BY captured_at, id").fetchall()
    used = taken | {r["id"] for r in mine}
    moves = []
    for r in mine:
        want = theirs.get(r["uid"], r["id"])
        if r["uid"] not in theirs and r["id"] in taken:
            day, n = str(r["captured_at"])[:10], 1
            while f"{day}-{n:02d}" in used:
                n += 1
            want = f"{day}-{n:02d}"
            used.add(want)
        if want != r["id"]:
            moves.append((r, want))
    links = ("validation_readings", "auto_drive_cycles")
    for r, new in moves:
        conn.execute("UPDATE records SET id = ? WHERE id = ?", ("tmp:" + new, r["id"]))
        for t in links:
            conn.execute(f"UPDATE {t} SET record_id = ? WHERE record_id = ?", ("tmp:" + new, r["id"]))
    for r, new in moves:
        conn.execute("UPDATE records SET id = ? WHERE id = ?", (new, "tmp:" + new))
        for t in links:
            conn.execute(f"UPDATE {t} SET record_id = ? WHERE record_id = ?", (new, "tmp:" + new))
        # Copy the image to its new name; the old one goes only after the commit.
        for col in ("file_path", "seg_path"):
            old = database.record_file(r[col])
            if old is None or not old.name.startswith(r["id"]):
                continue
            target = database.free_image_path(old.parent, new, old.name[len(r["id"]):])
            shutil.copy2(old, target)
            conn.execute(f"UPDATE records SET {col} = ? WHERE id = ?",
                         (target.relative_to(database.CAPTURES_DIR.parent.resolve()).as_posix(), new))
            trash["replaced"].append(old)
    return len(moves)


def merge(conn, remote: dict, thumbs: dict, from_rover: bool, trash: dict) -> dict:
    """Merge the other side's state into this database, inside one transaction.

    from_rover is True on the laptop, which does the deciding: equal versions go
    to the rover, and record IDs follow the rover's. The result is then sent to
    the Pi, where this same function only has to take it over.
    """
    if from_rover:
        gone_kinds = {**remote["deleted"], **export_state(conn)["deleted"]}
    else:
        restored = set(remote.get("restored", []))
        gone_kinds = {u: k for u, k in {**export_state(conn)["deleted"], **remote["deleted"]}.items()
                      if u not in restored}
    mine = export_state(conn)
    counts = {}

    # Do not repeat the deletion of something the other side still uses.
    restored = []
    if from_rover:
        live = lambda kind: [r for r in mine[kind] + remote[kind] if r["uid"] not in gone_kinds]
        needed = {r["variety_uid"] for r in live("records")} | {p["site_uid"] for p in live("plots")}
        needed |= {v["uid"] for v in mine["varieties"] + remote["varieties"] if v["is_current"]}
        restored = [u for u in gone_kinds if u in needed]
        for u in restored:
            del gone_kinds[u]
        _adopt_by_name(conn, remote, gone_kinds)
    gone = set(gone_kinds)

    # Deletions
    deleted = 0
    for r in conn.execute("SELECT uid, id, file_path, seg_path FROM records").fetchall():
        if r["uid"] in gone:
            conn.execute("DELETE FROM validation_readings WHERE record_id = ?", (r["id"],))
            conn.execute("DELETE FROM records WHERE id = ?", (r["id"],))
            trash["deleted"] += [p for p in (database.record_file(r["file_path"]),
                                             database.record_file(r["seg_path"])) if p]
            deleted += 1
    for p in conn.execute("SELECT id, uid FROM plots").fetchall():
        if p["uid"] in gone:
            conn.execute("UPDATE records SET plot_id = NULL, plot = ?, plot_manual = NULL "
                         "WHERE plot_id = ?", (database.UNASSIGNED_PLOT, p["id"]))
            conn.execute("DELETE FROM plots WHERE id = ?", (p["id"],))
    for table in ("validation_readings", "varieties", "sites"):
        for r in conn.execute(f"SELECT id, uid FROM {table}").fetchall():
            if r["uid"] in gone:
                conn.execute(f"DELETE FROM {table} WHERE id = ?", (r["id"],))
    conn.executemany("INSERT OR IGNORE INTO sync_deleted (uid, kind) VALUES (?, ?)", gone_kinds.items())
    conn.executemany("DELETE FROM sync_deleted WHERE uid = ?",
                     [(u,) for u in (restored or remote.get("restored", []))])
    counts["records_deleted"] = deleted

    incoming = {k: [r for r in remote[k] if r["uid"] not in gone]
                for k in ("varieties", "sites", "plots", "records", "validation")}

    def ids(table):
        return {r["uid"]: r["id"] for r in conn.execute(f"SELECT uid, id FROM {table}")}

    counts["varieties"] = _merge_named(conn, "varieties", VARIETY_COLS, incoming["varieties"],
                                       from_rover, lambda r: {})
    counts["sites"] = _merge_named(conn, "sites", SITE_COLS, incoming["sites"], from_rover, lambda r: {})
    v_id, s_id = ids("varieties"), ids("sites")
    counts["plots"] = _merge_named(
        conn, "plots", PLOT_COLS, incoming["plots"], from_rover,
        lambda r: {"site_id": s_id.get(r["site_uid"]), "variety_id": v_id.get(r["variety_uid"])})
    p_id = ids("plots")

    # Records
    counts["renumbered"] = _renumber(conn, incoming["records"], trash) if from_rover else 0
    local = {r["uid"]: dict(r) for r in conn.execute(
        "SELECT uid, id, file_path, " + ", ".join(RECORD_EDITABLE) + " FROM records")}
    counts["records_added"] = counts["records_updated"] = 0
    for r in incoming["records"]:
        database.datetime.fromisoformat(r["captured_at"])      # it names a folder, so check it
        own = local.get(r["uid"])
        links = {"plot": r["plot"], "variant": r["variant"], "plot_id": p_id.get(r["plot_uid"]),
                 "variety_id": v_id.get(r["variety_uid"])}
        if own is None:
            new_id = str(r["id"])
            if not ID_RE.fullmatch(new_id) or conn.execute(
                    "SELECT 1 FROM records WHERE id = ?", (new_id,)).fetchone():
                new_id = database._next_id(conn, r["captured_at"])
            image = thumbs.get(r["uid"])
            values = {"id": new_id, "uid": r["uid"], **links, **_pick(r, RECORD_FIXED),
                      **_pick(r, RECORD_EDITABLE), "photo_device": r["photo_device"],
                      "image": base64.b64decode(image) if image else None}
            conn.execute(f"INSERT INTO records ({', '.join(values)}) "
                         f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
            counts["records_added"] += 1
            continue
        if any(own[c] != r[c] for c in RECORD_EDITABLE) and \
                _incoming_wins("records", own, r, from_rover):
            values = {**links, **_pick(r, RECORD_EDITABLE)}
            conn.execute(f"UPDATE records SET {', '.join(k + ' = ?' for k in values)} WHERE uid = ?",
                         (*values.values(), r["uid"]))
            counts["records_updated"] += 1
        if r["photo_device"] and database.record_file(own["file_path"]) is None:
            conn.execute("UPDATE records SET photo_device = ? WHERE uid = ?",
                         (r["photo_device"], r["uid"]))

    # Validation readings
    r_id = ids("records")
    have = {v["uid"]: dict(v) for v in conn.execute("SELECT * FROM validation_readings")}
    counts["validation"] = 0
    for v in incoming["validation"]:
        if v["record_uid"] not in r_id:
            continue
        values = {"record_id": r_id[v["record_uid"]], **_pick(v, VALIDATION_COLS)}
        own = have.get(v["uid"])
        if own is None:
            values["uid"] = v["uid"]
            conn.execute(f"INSERT INTO validation_readings ({', '.join(values)}) "
                         f"VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
            counts["validation"] += 1
        elif (own["updated_at"] or "") < (v["updated_at"] or ""):
            conn.execute(f"UPDATE validation_readings SET {', '.join(k + ' = ?' for k in values)} "
                         "WHERE uid = ?", (*values.values(), v["uid"]))
            counts["validation"] += 1

    # The names shown on each record follow its plot and variety.
    conn.execute("UPDATE records SET plot = (SELECT name FROM plots WHERE id = plot_id) "
                 "WHERE plot_id IN (SELECT id FROM plots)")
    conn.execute("UPDATE records SET variant = (SELECT name FROM varieties WHERE id = variety_id) "
                 "WHERE variety_id IN (SELECT id FROM varieties)")
    counts["restored"] = restored
    return counts


def _finish_merge(trash: dict, keep_deleted: bool):
    """After the commit: tidy files, then sort and judge the records again."""
    for path in trash["replaced"]:
        path.unlink(missing_ok=True)
    for path in trash["deleted"]:
        try:
            if keep_deleted:
                # Deleted on the rover's page. Keep the laptop's photo anyway.
                bin_dir = database.CAPTURES_DIR / "deleted"
                bin_dir.mkdir(parents=True, exist_ok=True)
                os.replace(path, database.free_image_path(bin_dir, path.stem, path.suffix))
            else:
                path.unlink(missing_ok=True)
        except OSError as exc:
            print(f"[RiceTrack] Sync could not move {path}: {exc}")
    database.reassign_plots()
    for v in database.list_varieties():
        database.recompute_variety_statuses(v["id"])
    database.load_standards()


def _merge_here(remote, thumbs, from_rover, expected_rev=None) -> dict:
    _backup_database()
    trash = {"replaced": [], "deleted": []}
    conn = database._connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if expected_rev is not None and _revision(export_state(conn)) != expected_rev:
            raise SyncError("changed")
        counts = merge(conn, remote, thumbs, from_rover, trash)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()
    _finish_merge(trash, keep_deleted=from_rover)
    return counts


def _backup_database():
    """Copy ricetrack.db to backups/ before a sync changes it."""
    folder = database.DB_PATH.parent / "backups"
    folder.mkdir(exist_ok=True)
    stamp = database.local_now().strftime("%Y%m%d-%H%M%S")
    src = database._connect()
    dst = sqlite3.connect(folder / f"ricetrack-before-sync-{stamp}.db")
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    old = sorted(folder.glob("ricetrack-before-sync-*.db"), key=lambda p: p.stat().st_mtime)
    for path in old[:-BACKUPS_KEPT]:
        path.unlink(missing_ok=True)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# The Pi's side: answers the laptop
# ---------------------------------------------------------------------------
def _refuse(message, code=409, **more):
    return JSONResponse(status_code=code, content={"ok": False, "error": message, **more})


def _rover_busy():
    """No syncing while the rover drives: a photo download fills the same Wi-Fi
    that the stop command travels on."""
    if not is_rover():
        return _refuse("That address is not the rover.")
    if _hub is not None and (_hub.survey_active or _hub.motor_cmd != "stop"):
        return _refuse("The rover is driving. Stop it first, then press Sync again.")
    return None


class StateRequest(BaseModel):
    client_time: str = ""


class ThumbsRequest(BaseModel):
    uids: list[str]


class ApplyRequest(BaseModel):
    state: dict
    thumbs: dict[str, str]
    base_rev: str


class PhotoSaved(BaseModel):
    uid: str
    kind: str
    sha256: str
    device: str = ""


@router.post("/api/sync/state")
def rover_state(req: StateRequest):
    if busy := _rover_busy():
        return busy
    if req.client_time:
        database.set_client_time(req.client_time)
    conn = database._connect()
    try:
        state = export_state(conn)
    finally:
        conn.close()
    return {"ok": True, "instance": INSTANCE, "state": state, "rev": _revision(state)}


@router.post("/api/sync/thumbs")
def rover_thumbs(req: ThumbsRequest):
    if busy := _rover_busy():
        return busy
    conn = database._connect()
    try:
        return {"ok": True, "thumbs": _thumbs(conn, req.uids[:THUMBS_PER_REQUEST])}
    finally:
        conn.close()


@router.post("/api/sync/apply")
def rover_apply(req: ApplyRequest):
    if busy := _rover_busy():
        return busy
    if req.state.get("protocol") != PROTOCOL:
        return _refuse("The laptop and the rover run different versions of RiceTrack.")
    try:
        counts = _merge_here(req.state, req.thumbs, from_rover=False, expected_rev=req.base_rev)
    except SyncError:
        return _refuse("The rover's data changed during the sync.", retry=True)
    return {"ok": True, "counts": counts}


def _photo_row(uid, kind):
    col = {"full": "file_path", "segmented": "seg_path"}.get(kind)
    if col is None:
        return None, None, None
    conn = database._connect()
    try:
        row = conn.execute(f"SELECT {col} AS rel FROM records WHERE uid = ?", (uid,)).fetchone()
    finally:
        conn.close()
    return col, (row["rel"] if row else None), database.record_file(row["rel"]) if row else None


@router.get("/api/sync/photo/{uid}/{kind}")
def rover_photo(uid: str, kind: str):
    if busy := _rover_busy():
        return busy
    _col, _rel, path = _photo_row(uid, kind)
    if path is None:
        return _refuse("That photo is no longer on the rover.", 404)
    data = path.read_bytes()
    return Response(data, media_type="image/jpeg",
                    headers={"X-Photo-SHA256": hashlib.sha256(data).hexdigest()})


@router.post("/api/sync/photo_saved")
def rover_photo_saved(req: PhotoSaved):
    """The laptop has this photo on disk. Delete ours if it is the same file."""
    if not is_rover():
        return _refuse("That address is not the rover.")
    col, rel, path = _photo_row(req.uid, req.kind)
    if path is None:
        return {"ok": True, "removed": False}
    if _sha256(path) != req.sha256:
        return _refuse("The laptop's copy is not the same as the rover's, so the rover keeps it.")
    conn = database._connect()
    try:
        with conn:
            conn.execute(f"UPDATE records SET {col} = NULL, photo_device = ? WHERE uid = ? AND {col} = ?",
                         (req.device[:60] or "laptop", req.uid, rel))
    finally:
        conn.close()
    # Only files the app saved itself; an old farm_captures file is left alone.
    captures = database.CAPTURES_DIR.resolve()
    if captures in path.parents:
        path.unlink(missing_ok=True)
        try:
            if path.parent != captures:
                path.parent.rmdir()         # only succeeds when the day's folder is empty
        except OSError:
            pass
    return {"ok": True, "removed": True}


# ---------------------------------------------------------------------------
# The laptop's side: runs the sync
# ---------------------------------------------------------------------------
_job_lock = threading.Lock()
_job = {"running": False, "step": "", "done": 0, "total": 0, "error": "", "summary": None}
_cancel = threading.Event()
# No proxy: the rover is on the local network.
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_rover_url() -> str:
    conn = database._connect()
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key = 'sync.rover_url'").fetchone()
    finally:
        conn.close()
    return json.loads(row["value"]) if row else DEFAULT_ROVER_URL


def _clean_url(text) -> str:
    text = str(text or "").strip().rstrip("/") or DEFAULT_ROVER_URL
    if "://" not in text:
        text = "http://" + text
    try:
        parts = urlsplit(text)
        host, port = parts.hostname or "", parts.port or 8000
    except ValueError as exc:
        raise SyncError("Write the rover address like 192.168.4.50:8000.") from exc
    try:
        local = ipaddress.ip_address(host).is_private
    except ValueError:
        local = host == "localhost" or host.endswith(".local")
    if parts.scheme != "http" or not local:
        raise SyncError("Write the rover address like 192.168.4.50:8000.")
    return f"http://{host}:{port}"


def _call(url, path, body=None, timeout=30):
    """One request to the rover. Returns (bytes, headers)."""
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url + path, data=data,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with _opener.open(req, timeout=timeout) as resp:
            raw = resp.read(MAX_PHOTO_BYTES + 1)
            length = resp.headers.get("Content-Length")
            if length is not None and int(length) != len(raw):
                raise ConnectionError("the transfer was cut short")
            return raw, resp.headers
    except urllib.error.HTTPError as exc:
        try:
            answer = json.loads(exc.read())
        except ValueError:
            answer = {}
        if exc.code in (404, 405) and "error" not in answer:
            raise SyncError("The rover's Raspberry Pi still runs the version without sync. "
                            "Update it first.") from exc
        err = SyncError(answer.get("error") or f"The rover answered with error {exc.code}.")
        err.retry = bool(answer.get("retry"))
        raise err from exc
    except http.client.HTTPException as exc:
        raise ConnectionError(f"the transfer broke off: {exc!r}") from exc


def _ask(url, path, body, timeout=30) -> dict:
    return json.loads(_call(url, path, body, timeout)[0])


def _set(**fields):
    with _job_lock:
        _job.update(fields)


def _check_cancel():
    if _cancel.is_set():
        raise SyncError("Sync stopped. Photos not copied yet are still on the rover.")


def _exchange_data(url) -> tuple[dict, dict, dict]:
    """Merge both databases. Returns (rover's state, what we got, what it got)."""
    for _attempt in range(4):
        _check_cancel()
        _set(step="Reading the rover's database")
        answer = _ask(url, "/api/sync/state", {
            "client_time": database.datetime.now().isoformat(timespec="seconds")})
        if answer["instance"] == INSTANCE:
            raise SyncError("That address is this laptop, not the rover.")
        remote = answer["state"]
        if remote.get("protocol") != PROTOCOL:
            raise SyncError("The laptop and the rover run different versions of RiceTrack.")

        conn = database._connect()
        try:
            known = {r["uid"] for r in conn.execute("SELECT uid FROM records UNION "
                                                    "SELECT uid FROM sync_deleted")}
        finally:
            conn.close()
        missing = [r["uid"] for r in remote["records"] if r["uid"] not in known]
        thumbs = {}
        for i in range(0, len(missing), THUMBS_PER_REQUEST):
            _check_cancel()
            _set(step="Copying new records", done=i, total=len(missing))
            thumbs.update(_ask(url, "/api/sync/thumbs",
                               {"uids": missing[i:i + THUMBS_PER_REQUEST]}, 60)["thumbs"])

        _check_cancel()
        _set(step="Merging the two databases", done=0, total=0)
        got = _merge_here(remote, thumbs, from_rover=True)

        conn = database._connect()
        try:
            state = export_state(conn)
            on_rover = {r["uid"] for r in remote["records"]}
            new = _thumbs(conn, [r["uid"] for r in state["records"] if r["uid"] not in on_rover])
        finally:
            conn.close()
        state["restored"] = got["restored"]
        _set(step="Updating the rover's database")
        try:
            sent = _ask(url, "/api/sync/apply",
                        {"state": state, "thumbs": new, "base_rev": answer["rev"]}, 180)["counts"]
            return remote, got, sent
        except SyncError as exc:
            if not getattr(exc, "retry", False):
                raise
            # Someone captured or edited on the rover in between: start over.
    raise SyncError("The rover's data keeps changing. Stop using the rover's page, then sync again.")


def _store_photo(uid, kind, data, is_thumb):
    """Save a photo in our captures folder and return its path once it is safely
    on disk and its record points at it. None when the record is gone."""
    col = "file_path" if kind == "full" else "seg_path"
    conn = database._connect()
    try:
        rec = conn.execute(f"SELECT id, captured_at, {col} AS rel FROM records WHERE uid = ?",
                           (uid,)).fetchone()
        if rec is None:
            return None
        have = database.record_file(rec["rel"])
        if have is not None and have.stat().st_size == len(data) and have.read_bytes() == data:
            return have
        day_dir = database.CAPTURES_DIR.resolve() / str(rec["captured_at"])[:10]
        day_dir.mkdir(parents=True, exist_ok=True)
        tail = "_segmented.jpg" if kind != "full" else "_thumbnail.jpg" if is_thumb else ".jpg"
        part = day_dir / f"{uuid.uuid4().hex}.part"
        try:
            with open(part, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            target = database.free_image_path(day_dir, rec["id"], tail)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        if have is None or have.stat().st_size < len(data):
            rel = target.relative_to(database.CAPTURES_DIR.parent.resolve()).as_posix()
            with conn:
                conn.execute(f"UPDATE records SET {col} = ?, photo_device = NULL WHERE uid = ?", (rel, uid))
        return target
    finally:
        conn.close()


def _move_photo(url, uid, kind, is_thumb) -> bool:
    data, headers = _call(url, f"/api/sync/photo/{uid}/{kind}", timeout=60)
    digest = hashlib.sha256(data).hexdigest()
    if digest != headers.get("X-Photo-SHA256"):
        raise ConnectionError("the photo arrived damaged")
    path = _store_photo(uid, kind, data, is_thumb)
    if path is None:
        return False
    # The checksum the Pi compares is of the file as it now is on our disk.
    _ask(url, "/api/sync/photo_saved", {"uid": uid, "kind": kind, "sha256": _sha256(path),
                                        "device": socket.gethostname()}, 60)
    return True


def _run(url):
    try:
        remote, got, sent = _exchange_data(url)
        photos = [(r["uid"], kind, r["full_is_thumb"], r[size])
                  for r in remote["records"] for kind, size in
                  (("full", "full_bytes"), ("segmented", "seg_bytes")) if r[size]]
        need = sum(p[3] for p in photos)
        database.CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        if need and shutil.disk_usage(database.CAPTURES_DIR).free < need + 200 * 1024 * 1024:
            raise SyncError("The records are synced, but this laptop does not have enough free "
                            "space for the photos. They are still on the rover.")
        moved, kept = 0, 0
        for i, (uid, kind, is_thumb, _size) in enumerate(photos):
            _check_cancel()
            _set(step="Moving photos to this laptop", done=i, total=len(photos))
            for attempt in range(PHOTO_TRIES):
                try:
                    moved += _move_photo(url, uid, kind, is_thumb)
                    break
                except (OSError, ValueError):
                    if attempt == PHOTO_TRIES - 1:
                        raise
                    time.sleep(1.5)
                except SyncError as exc:
                    if "driving" in str(exc):
                        raise
                    kept += 1        # one odd photo does not stop the rest
                    print(f"[RiceTrack] Sync left a photo on the rover: {exc}")
                    break
        _set(running=False, step="Done", done=len(photos), total=len(photos),
             summary={"received": got, "sent": sent, "photos": moved, "photos_kept": kept,
                      "at": database._now()})
    except SyncError as exc:
        _set(running=False, error=str(exc))
    except (OSError, ValueError) as exc:
        print(f"[RiceTrack] Sync failed: {exc!r}")
        full = getattr(exc, "errno", None) == 28
        _set(running=False, error=(
            "This laptop's disk is full. Photos not copied yet are still on the rover." if full else
            f"Lost contact with the rover at {url}. Connect this laptop to the RiceTrack-Rover "
            "Wi-Fi, then press Sync again. Nothing is lost: it carries on where it stopped."))
    except Exception as exc:
        import traceback
        traceback.print_exc()
        _set(running=False, error=f"Sync failed: {exc}. Photos not copied yet are still on the rover.")


class SyncStart(BaseModel):
    rover_url: str = ""


@router.get("/api/sync/status")
def sync_status():
    """What the Sync window shows, on the laptop and on the rover's own page."""
    if is_rover():
        n = size = 0
        for path in database.CAPTURES_DIR.rglob("*.jpg"):
            n, size = n + 1, size + path.stat().st_size
        return {"role": "rover", "photos": n, "photos_mb": round(size / 1e6, 1),
                "free_gb": round(shutil.disk_usage(database.DB_PATH.parent).free / 1e9, 1)}
    with _job_lock:
        job = dict(_job)
    return {"role": "device", "rover_url": _get_rover_url(),
            "captures_folder": str(database.CAPTURES_DIR), **job}


@router.post("/api/sync/start")
def sync_start(req: SyncStart):
    if is_rover():
        return _refuse("Start the sync from RiceTrack on the laptop.")
    try:
        url = _clean_url(req.rover_url)
    except SyncError as exc:
        return _refuse(str(exc), 400)
    with _job_lock:
        if _job["running"]:
            return _refuse("A sync is already running.")
        _job.update(running=True, step="Connecting to the rover", done=0, total=0, error="", summary=None)
    _cancel.clear()
    conn = database._connect()
    try:
        with conn:
            conn.execute("INSERT INTO app_settings (key, value) VALUES ('sync.rover_url', ?) "
                         "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (json.dumps(url),))
    finally:
        conn.close()
    threading.Thread(target=_run, args=(url,), daemon=True).start()
    return {"ok": True}


@router.post("/api/sync/stop")
def sync_stop():
    _cancel.set()
    return {"ok": True}

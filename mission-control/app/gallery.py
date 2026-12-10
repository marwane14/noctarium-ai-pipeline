"""Galerie des assets du jeu : versions, rendus, statistiques et alertes de budget.

L'observer du PC GPU envoie une nouvelle version à chaque fois qu'un .glb du jeu change
(rendus Blender + stats). Mission Control garde l'historique et calcule les alertes
à la lecture, pour qu'un changement de budget s'applique aussi aux anciennes versions.
"""

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

DB_PATH = Path("data/mission_control.db")
GALLERY_DIR = Path("data/assets/gallery")
GALLERY_DIR.mkdir(parents=True, exist_ok=True)
GALLERY_URL_PREFIX = "/assets/gallery"
VIEW_NAMES = ("three_quarter", "front", "side", "top")

# Budgets par dossier d'assets (repris de assets/AGENTS.md du jeu).
# Surchargeables via GALLERY_BUDGETS_JSON='{"cabin": {"triangles": 15000, "texture_px": 2048}}'.
# file_mb : poids max du .glb. Au-delà, les textures sont souvent embarquées sans compression
# et alourdissent l'export final du jeu.
DEFAULT_BUDGETS: Dict[str, Dict[str, int]] = {
    "grimoires": {"triangles": 30000, "texture_px": 4096, "file_mb": 25},
    "player": {"triangles": 30000, "texture_px": 4096, "file_mb": 25},
    "cabin": {"triangles": 15000, "texture_px": 2048, "file_mb": 20},
    "forest_river": {"triangles": 5000, "texture_px": 1024, "file_mb": 8},
    "sandbox": {"triangles": 30000, "texture_px": 4096, "file_mb": 25},
    "_default": {"triangles": 30000, "texture_px": 4096, "file_mb": 25},
}
PIVOT_TOLERANCE_M = 0.02

router = APIRouter()


def _budgets() -> Dict[str, Dict[str, int]]:
    budgets = {k: dict(v) for k, v in DEFAULT_BUDGETS.items()}
    raw = os.getenv("GALLERY_BUDGETS_JSON", "").strip()
    if raw:
        try:
            for cat, vals in json.loads(raw).items():
                budgets.setdefault(cat, dict(budgets["_default"])).update(vals)
        except (ValueError, AttributeError):
            pass
    return budgets


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_gallery_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gallery_assets (
                path TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                category TEXT NOT NULL,
                present INTEGER DEFAULT 1,
                latest_version_id INTEGER,
                updated_at REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS gallery_versions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                asset_path TEXT NOT NULL,
                sha TEXT NOT NULL,
                size_bytes INTEGER DEFAULT 0,
                stats_json TEXT DEFAULT '{}',
                views_json TEXT DEFAULT '{}',
                glb_url TEXT DEFAULT '',
                commit_json TEXT DEFAULT '{}',
                generator TEXT DEFAULT '',
                source_script TEXT DEFAULT '',
                render_error TEXT DEFAULT '',
                created_at REAL NOT NULL,
                UNIQUE(asset_path, sha)
            )
        """)


init_gallery_db()


def _category(path: str) -> str:
    parts = Path(path).parts
    if parts and parts[0] == "sandbox":
        return "sandbox"
    if len(parts) >= 4 and parts[0] == "assets" and parts[1] == "meshes":
        return parts[2]
    return parts[-2] if len(parts) >= 2 else "autres"


def _safe(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("_") or "asset"


def compute_warnings(
    category: str, stats: Dict[str, Any], render_error: str = "", size_bytes: int = 0
) -> List[Dict[str, str]]:
    warnings: List[Dict[str, str]] = []
    if render_error:
        warnings.append({"level": "error", "code": "render", "message": f"Rendu impossible : {render_error[:160]}"})
    if not stats:
        return warnings
    budgets = _budgets()
    budget = budgets.get(category, budgets["_default"])
    tris = int(stats.get("triangles") or 0)
    if tris > budget["triangles"]:
        warnings.append({
            "level": "warn",
            "code": "triangles",
            "message": f"{tris:,} triangles (budget {category} : {budget['triangles']:,})".replace(",", " "),
        })
    tex = int(stats.get("max_texture_px") or 0)
    if tex > budget["texture_px"]:
        warnings.append({
            "level": "warn",
            "code": "texture",
            "message": f"Texture {tex}px (max {category} : {budget['texture_px']}px)",
        })
    size_mb = (size_bytes or int(stats.get("size_bytes") or 0)) / (1024 * 1024)
    max_mb = budget.get("file_mb", budgets["_default"]["file_mb"])
    if size_mb > max_mb:
        warnings.append({
            "level": "warn",
            "code": "file_size",
            "message": f"Fichier de {size_mb:.0f} Mo (max {category} : {max_mb} Mo) : textures à compresser",
        })
    pivot = stats.get("pivot") or {}
    floor = float(pivot.get("floor_offset_m") or 0.0)
    if abs(floor) > PIVOT_TOLERANCE_M:
        where = "sous" if floor < 0 else "au-dessus du"
        warnings.append({
            "level": "info",
            "code": "pivot_floor",
            "message": f"Base {abs(floor) * 100:.1f} cm {where} sol (pivot)",
        })
    center = float(pivot.get("center_offset_m") or 0.0)
    if center > 0.05:
        warnings.append({
            "level": "info",
            "code": "pivot_center",
            "message": f"Pivot décentré de {center * 100:.1f} cm",
        })
    if not stats.get("materials"):
        warnings.append({"level": "warn", "code": "materials", "message": "Aucun matériau"})
    return warnings


def _serialize_version(row: sqlite3.Row, category: str) -> Dict[str, Any]:
    v = dict(row)
    v["stats"] = json.loads(v.pop("stats_json") or "{}")
    v["views"] = json.loads(v.pop("views_json") or "{}")
    v["commit"] = json.loads(v.pop("commit_json") or "{}")
    v["warnings"] = compute_warnings(
        category, v["stats"], v.get("render_error", ""), int(v.get("size_bytes") or 0)
    )
    return v


def _stamp(conn) -> Dict[str, Any]:
    r = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS t FROM gallery_assets"
    ).fetchone()
    vr = conn.execute("SELECT COUNT(*) AS n FROM gallery_versions").fetchone()
    return {"assets": r["n"], "versions": vr["n"], "updated_at": r["t"]}


def task_render_lookup():
    """Renvoie une fonction (chemin du .glb, source_key) -> URL du rendu 3/4 le plus adapté.

    Les tâches du flux créées par l'observer pour un .glb du jeu portent meta.file et une
    source_key "glb:<chemin>:<mtime>" : on retrouve la version de la galerie du même instant,
    sinon la plus récente.
    """
    with get_db() as conn:
        rows = conn.execute(
            "SELECT asset_path, created_at, views_json FROM gallery_versions ORDER BY id"
        ).fetchall()
    by_path: Dict[str, List[tuple]] = {}
    for r in rows:
        views = json.loads(r["views_json"] or "{}")
        url = views.get("three_quarter") or views.get("front") or ""
        if url:
            by_path.setdefault(r["asset_path"], []).append((int(r["created_at"]), url))

    def lookup(path: str, source_key: str = "") -> str:
        versions = by_path.get(path or "")
        if not versions:
            return ""
        m = re.match(r"^glb:.*:(\d+)$", source_key or "")
        if m:
            mtime = int(m.group(1))
            for ts, url in versions:
                if ts == mtime:
                    return url
        return versions[-1][1]

    return lookup


def count_open_alerts() -> int:
    """Nombre d'assets présents dont la dernière version a une alerte (hors simples infos)."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT a.category, v.stats_json, v.render_error, v.size_bytes
               FROM gallery_assets a JOIN gallery_versions v ON v.id = a.latest_version_id
               WHERE a.present = 1"""
        ).fetchall()
    n = 0
    for r in rows:
        ws = compute_warnings(
            r["category"], json.loads(r["stats_json"] or "{}"), r["render_error"], r["size_bytes"]
        )
        if any(w["level"] != "info" for w in ws):
            n += 1
    return n


def gallery_assets_index() -> Dict[str, Dict[str, Any]]:
    """Chemin -> {name, render, warnings} pour la dernière version de chaque asset."""
    with get_db() as conn:
        rows = conn.execute(
            """SELECT a.path, a.name, a.category, v.views_json, v.stats_json, v.render_error, v.size_bytes
               FROM gallery_assets a JOIN gallery_versions v ON v.id = a.latest_version_id"""
        ).fetchall()
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        views = json.loads(r["views_json"] or "{}")
        stats = json.loads(r["stats_json"] or "{}")
        out[r["path"]] = {
            "name": r["name"],
            "render": views.get("three_quarter") or views.get("front") or "",
            "triangles": stats.get("triangles", 0),
            "warnings": compute_warnings(r["category"], stats, r["render_error"], r["size_bytes"]),
        }
    return out


# --- Page ---
@router.get("/gallery", response_class=HTMLResponse)
async def gallery_page():
    html_path = Path(__file__).parent / "gallery.html"
    return HTMLResponse(
        content=html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


# --- API lecture ---
@router.get("/api/gallery/stamp")
async def gallery_stamp():
    with get_db() as conn:
        return _stamp(conn)


@router.get("/api/gallery")
async def gallery_list(include_removed: bool = False):
    with get_db() as conn:
        rows = conn.execute(
            """SELECT a.path, a.name, a.category, a.present, a.updated_at,
                      (SELECT COUNT(*) FROM gallery_versions v WHERE v.asset_path = a.path) AS version_count,
                      v.*
               FROM gallery_assets a
               JOIN gallery_versions v ON v.id = a.latest_version_id
               ORDER BY a.updated_at DESC"""
        ).fetchall()
        stamp = _stamp(conn)
    assets = []
    for r in rows:
        if not include_removed and not r["present"]:
            continue
        d = dict(r)
        latest = _serialize_version(r, d["category"])
        for k in ("path", "name", "category", "present", "updated_at", "version_count"):
            latest.pop(k, None)
        assets.append({
            "path": d["path"],
            "name": d["name"],
            "category": d["category"],
            "present": bool(d["present"]),
            "updated_at": d["updated_at"],
            "version_count": d["version_count"],
            "latest": latest,
        })
    return {"stamp": stamp, "budgets": _budgets(), "assets": assets}


@router.get("/api/gallery/asset")
async def gallery_asset(path: str):
    with get_db() as conn:
        a = conn.execute("SELECT * FROM gallery_assets WHERE path = ?", (path,)).fetchone()
        if not a:
            raise HTTPException(404, "Asset not found")
        rows = conn.execute(
            "SELECT * FROM gallery_versions WHERE asset_path = ? ORDER BY id DESC",
            (path,),
        ).fetchall()
    return {
        "path": a["path"],
        "name": a["name"],
        "category": a["category"],
        "present": bool(a["present"]),
        "versions": [_serialize_version(r, a["category"]) for r in rows],
    }


# --- API écriture (observer) ---
@router.get("/api/gallery/known")
async def gallery_known():
    """Empreintes déjà reçues, pour que l'observer ne renvoie pas ce qui existe."""
    with get_db() as conn:
        rows = conn.execute("SELECT asset_path, sha FROM gallery_versions").fetchall()
    known: Dict[str, List[str]] = {}
    for r in rows:
        known.setdefault(r["asset_path"], []).append(r["sha"])
    return {"known": known}


@router.post("/api/gallery/versions")
async def gallery_add_version(
    meta: str = Form(...),
    glb: Optional[UploadFile] = File(None),
    views: List[UploadFile] = File(default=[]),
):
    try:
        m = json.loads(meta)
    except ValueError as exc:
        raise HTTPException(400, "meta must be JSON") from exc
    path = str(m.get("path") or "").strip()
    sha = str(m.get("sha") or "").strip()
    if not path or not re.fullmatch(r"[0-9a-f]{8,64}", sha):
        raise HTTPException(400, "path and sha (hex) are required")
    if ".." in Path(path).parts:
        raise HTTPException(400, "invalid path")

    name = Path(path).stem
    category = _category(path)
    now = time.time()
    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM gallery_versions WHERE asset_path = ? AND sha = ?", (path, sha)
        ).fetchone()
        if existing:
            return {"ok": True, "id": existing["id"], "existing": True}

    dest = GALLERY_DIR / _safe(f"{category}__{name}") / sha[:12]
    dest.mkdir(parents=True, exist_ok=True)
    url_base = f"{GALLERY_URL_PREFIX}/{dest.parent.name}/{dest.name}"

    view_urls: Dict[str, str] = {}
    for up in views:
        view = Path(up.filename or "").stem
        if view not in VIEW_NAMES:
            continue
        (dest / f"{view}.png").write_bytes(await up.read())
        view_urls[view] = f"{url_base}/{view}.png"

    glb_url = ""
    size_bytes = int(m.get("size_bytes") or 0)
    if glb is not None and glb.filename:
        content = await glb.read()
        (dest / "model.glb").write_bytes(content)
        glb_url = f"{url_base}/model.glb"
        size_bytes = size_bytes or len(content)

    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO gallery_versions
               (asset_path, sha, size_bytes, stats_json, views_json, glb_url, commit_json,
                generator, source_script, render_error, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                path,
                sha,
                size_bytes,
                json.dumps(m.get("stats") or {}),
                json.dumps(view_urls),
                glb_url,
                json.dumps(m.get("commit") or {}),
                str(m.get("generator") or ""),
                str(m.get("source_script") or ""),
                str(m.get("render_error") or ""),
                float(m.get("modified_at") or now),
            ),
        )
        vid = cur.lastrowid
        conn.execute(
            """INSERT INTO gallery_assets (path, name, category, present, latest_version_id, updated_at)
               VALUES (?, ?, ?, 1, ?, ?)
               ON CONFLICT(path) DO UPDATE SET
                   present = 1, latest_version_id = excluded.latest_version_id,
                   updated_at = excluded.updated_at""",
            (path, name, category, vid, float(m.get("modified_at") or now)),
        )
    return {"ok": True, "id": vid}


class PresentPaths(BaseModel):
    paths: List[str]


@router.post("/api/gallery/present")
async def gallery_present(data: PresentPaths):
    """Marque comme retirés du jeu les assets qui ne sont plus sur le disque."""
    present = set(data.paths)
    with get_db() as conn:
        rows = conn.execute("SELECT path, present FROM gallery_assets").fetchall()
        changed = 0
        for r in rows:
            flag = 1 if r["path"] in present else 0
            if flag != r["present"]:
                conn.execute(
                    "UPDATE gallery_assets SET present = ?, updated_at = ? WHERE path = ?",
                    (flag, time.time(), r["path"]),
                )
                changed += 1
    return {"ok": True, "changed": changed}

"""Journal de bord du jeu : ce que l'agent a fait, regroupé en sessions de travail.

L'observer du PC GPU envoie des événements :
  - file     : un fichier du jeu modifié / créé / supprimé (date réelle du fichier)
  - note     : lignes ajoutées par l'agent dans STATE.md (son compte rendu de tâche)
  - commit   : un commit Git du jeu
  - smoke    : résultat de tools/smoke_test.sh, lancé quand l'agent a fini de travailler
et un état global (jalon, santé, avancement par rapport à la bible).

Les sessions sont calculées à la lecture : des événements séparés par moins de
JOURNAL_SESSION_GAP_MIN minutes appartiennent à la même session.
"""

import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .gallery import count_open_alerts, gallery_assets_index

DB_PATH = Path("data/mission_control.db")
SESSION_GAP_MIN = max(5, int(os.getenv("JOURNAL_SESSION_GAP_MIN", "45")))
EVENT_KINDS = ("file", "note", "commit", "smoke")
CATEGORY_ORDER = [
    "Code", "Scènes", "Shaders", "Données", "Assets 3D", "Textures",
    "Audio", "Tests", "Outils", "Docs", "Config", "Autres",
]

router = APIRouter()


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_journal_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS journal_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT UNIQUE NOT NULL,
                kind TEXT NOT NULL,
                ts REAL NOT NULL,
                data_json TEXT DEFAULT '{}',
                received_at REAL NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_journal_ts ON journal_events(ts)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS journal_status (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                data_json TEXT DEFAULT '{}',
                updated_at REAL NOT NULL
            )
        """)


init_journal_db()


# --- Écriture (observer) ---
class JournalEvent(BaseModel):
    key: str
    kind: str
    ts: float
    data: Dict[str, Any] = {}


class JournalEvents(BaseModel):
    events: List[JournalEvent]


class JournalStatus(BaseModel):
    status: Dict[str, Any]


@router.post("/api/journal/events")
async def journal_add_events(payload: JournalEvents):
    now = time.time()
    inserted = 0
    with get_db() as conn:
        for e in payload.events:
            if e.kind not in EVENT_KINDS or not e.key:
                continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO journal_events (key, kind, ts, data_json, received_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (e.key[:300], e.kind, e.ts, json.dumps(e.data), now),
            )
            inserted += cur.rowcount
    return {"ok": True, "inserted": inserted}


@router.post("/api/journal/status")
async def journal_set_status(payload: JournalStatus):
    with get_db() as conn:
        conn.execute(
            """INSERT INTO journal_status (id, data_json, updated_at) VALUES (1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET data_json = excluded.data_json, updated_at = excluded.updated_at""",
            (json.dumps(payload.status), time.time()),
        )
    return {"ok": True}


# --- Lecture ---
def _latest_smoke(conn) -> Optional[Dict[str, Any]]:
    r = conn.execute(
        "SELECT ts, data_json FROM journal_events WHERE kind = 'smoke' ORDER BY ts DESC LIMIT 1"
    ).fetchone()
    if not r:
        return None
    return {**json.loads(r["data_json"] or "{}"), "ts": r["ts"]}


@router.get("/api/journal/status")
async def journal_status():
    with get_db() as conn:
        row = conn.execute("SELECT data_json, updated_at FROM journal_status WHERE id = 1").fetchone()
        last = conn.execute(
            "SELECT MAX(ts) AS t FROM journal_events WHERE kind IN ('file', 'note', 'commit')"
        ).fetchone()
        smoke = _latest_smoke(conn)
    status = json.loads(row["data_json"]) if row else {}
    try:
        alerts = count_open_alerts()
    except Exception:
        alerts = None
    return {
        **status,
        "status_updated_at": row["updated_at"] if row else 0,
        "last_activity": last["t"] if last and last["t"] else 0,
        "smoke": smoke,
        "gallery_alerts": alerts,
    }


@router.get("/api/journal/stamp")
async def journal_stamp():
    with get_db() as conn:
        r = conn.execute("SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS m FROM journal_events").fetchone()
        s = conn.execute("SELECT updated_at FROM journal_status WHERE id = 1").fetchone()
    return {"events": r["n"], "last_id": r["m"], "status_at": s["updated_at"] if s else 0}


def _session_title(notes: List[Dict[str, Any]], commits: List[Dict[str, Any]], cats: Dict[str, int]) -> str:
    for c in commits:
        if c.get("subject"):
            return c["subject"]
    for n in notes:
        for line in n.get("added", []):
            if "jalon validé" in line.lower() or "jalon actif" in line.lower():
                continue
            bold = re.search(r"\*\*(.+?)\*\*", line)
            text = bold.group(1) if bold else line
            text = re.sub(r"[`*]", "", text).strip().lstrip("-# ").strip()
            text = text.split(" : ")[0].rstrip(" :;,.")
            if len(text) > 12:
                return text[:140]
    if cats:
        top = max(cats.items(), key=lambda kv: kv[1])
        return f"{sum(cats.values())} fichiers modifiés, surtout {top[0].lower()}"
    return "Session de travail"


def build_sessions(rows: List[sqlite3.Row], assets_index: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    gap = SESSION_GAP_MIN * 60
    work = [r for r in rows if r["kind"] != "smoke"]
    smokes = [r for r in rows if r["kind"] == "smoke"]

    groups: List[List[sqlite3.Row]] = []
    for r in work:
        if groups and r["ts"] - groups[-1][-1]["ts"] <= gap:
            groups[-1].append(r)
        else:
            groups.append([r])

    sessions: List[Dict[str, Any]] = []
    for g in groups:
        files: Dict[str, Dict[str, Any]] = {}
        notes: List[Dict[str, Any]] = []
        commits: List[Dict[str, Any]] = []
        for r in g:
            d = json.loads(r["data_json"] or "{}")
            if r["kind"] == "file":
                prev = files.get(d.get("path", ""))
                entry = {
                    "path": d.get("path", ""),
                    "category": d.get("category", "Autres"),
                    "status": d.get("status", "M"),
                    "adds": d.get("adds"),
                    "dels": d.get("dels"),
                    "ts": r["ts"],
                    "saves": (prev["saves"] + 1) if prev else 1,
                }
                files[entry["path"]] = entry
            elif r["kind"] == "note":
                notes.append({**d, "ts": r["ts"]})
            elif r["kind"] == "commit":
                commits.append({**d, "ts": r["ts"]})

        cats: Dict[str, int] = {}
        for f in files.values():
            cats[f["category"]] = cats.get(f["category"], 0) + 1
        ordered_cats = [
            {"name": c, "count": cats[c]}
            for c in sorted(cats, key=lambda c: CATEGORY_ORDER.index(c) if c in CATEGORY_ORDER else 99)
        ]
        assets = []
        for f in files.values():
            if f["category"] == "Assets 3D" and f["path"].endswith(".glb"):
                info = assets_index.get(f["path"], {})
                assets.append({
                    "path": f["path"],
                    "name": info.get("name") or Path(f["path"]).stem,
                    "render": info.get("render", ""),
                    "warnings": [w for w in info.get("warnings", []) if w["level"] != "info"],
                })
        start, end = g[0]["ts"], g[-1]["ts"]
        sessions.append({
            "start": start,
            "end": end,
            "duration_s": round(end - start),
            "title": _session_title(notes, commits, cats),
            "categories": ordered_cats,
            "files": sorted(files.values(), key=lambda f: (CATEGORY_ORDER.index(f["category"]) if f["category"] in CATEGORY_ORDER else 99, f["path"])),
            "notes": notes,
            "commits": commits,
            "assets": sorted(assets, key=lambda a: a["name"]),
            "smoke": None,
        })

    # Un smoke test vérifie l'état laissé par la dernière session commencée avant lui
    # (il n'est lancé qu'une fois l'agent arrêté, parfois longtemps après).
    for r in smokes:
        target = None
        for s in sessions:
            if s["start"] <= r["ts"]:
                target = s
        if target is not None:
            d = json.loads(r["data_json"] or "{}")
            if target["smoke"] is None or r["ts"] > target["smoke"]["ts"]:
                target["smoke"] = {**d, "ts": r["ts"]}

    sessions.reverse()  # plus récentes d'abord
    return sessions


@router.get("/api/journal")
async def journal_sessions(days: int = 30):
    since = time.time() - max(1, min(days, 365)) * 86400
    with get_db() as conn:
        rows = conn.execute(
            "SELECT kind, ts, data_json FROM journal_events WHERE ts >= ? ORDER BY ts, id",
            (since,),
        ).fetchall()
    try:
        assets_index = gallery_assets_index()
    except Exception:
        assets_index = {}
    return {"gap_min": SESSION_GAP_MIN, "sessions": build_sessions(rows, assets_index)}


@router.get("/journal", response_class=HTMLResponse)
async def journal_page():
    html_path = Path(__file__).parent / "journal.html"
    return HTMLResponse(
        content=html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )

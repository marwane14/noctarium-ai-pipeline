import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, File, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .gallery import router as gallery_router
from .gallery import task_render_lookup
from .journal import router as journal_router

app = FastAPI(title="Noctarium Mission Control")
app.include_router(gallery_router)
app.include_router(journal_router)

DB_PATH = Path("data/mission_control.db")
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
ASSETS_DIR = Path("data/assets")
ASSETS_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
N8N_WEBHOOK_URL = os.getenv("N8N_WEBHOOK_URL", "")
MISSION_CONTROL_PUBLIC_URL = os.getenv("MISSION_CONTROL_PUBLIC_URL", "http://192.168.10.11:8085").rstrip("/")

PIPELINE_STEPS = [
    "plan",
    "image_2d",
    "comfyui_3d",
    "godot_code",
    "headless_test",
]

TASK_TYPE_SKIPPED: Dict[str, List[str]] = {
    "asset_3d_scene": [],
    "asset_3d_only": ["plan", "godot_code", "headless_test"],
    "asset_3d_blender": ["plan", "comfyui_3d", "headless_test"],
    "godot_check": ["plan", "image_2d", "comfyui_3d", "godot_code"],
    "godot_plugin": ["image_2d", "comfyui_3d"],
    "illustration_2d": ["comfyui_3d", "godot_code", "headless_test"],
}

ONLINE_TIMEOUT_SECONDS = 60
# Une tâche "running" sans aucune nouvelle depuis ce délai est considérée comme interrompue
# (ComfyUI arrêté, génération abandonnée, observer redémarré...).
STALE_TASK_MINUTES = max(5, int(os.getenv("STALE_TASK_MINUTES", "30")))
agent_state: Dict[str, Any] = {
    "last_seen": 0.0,
    "worker_name": "PC GPU (ROCm)",
    "status": "offline",
    "gpu": "",
    "comfyui": "unknown",
}


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                task_type TEXT DEFAULT 'asset_3d_scene',
                prompt TEXT NOT NULL,
                raw_prompt TEXT DEFAULT '',
                meta_json TEXT DEFAULT '{}',
                status TEXT DEFAULT 'pending',
                plan TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                branch TEXT DEFAULT '',
                image_url TEXT DEFAULT '',
                glb_url TEXT DEFAULT '',
                glb_size_bytes INTEGER DEFAULT 0,
                headless_status TEXT DEFAULT '',
                headless_log TEXT DEFAULT '',
                review_feedback TEXT DEFAULT '',
                revision INTEGER DEFAULT 1,
                source_key TEXT DEFAULT '',
                steps_json TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                finished_at REAL,
                updated_at REAL
            )
        """)
        existing_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()
        }
        migrations = {
            "task_type": "TEXT DEFAULT 'asset_3d_scene'",
            "raw_prompt": "TEXT DEFAULT ''",
            "meta_json": "TEXT DEFAULT '{}'",
            "image_url": "TEXT DEFAULT ''",
            "glb_size_bytes": "INTEGER DEFAULT 0",
            "headless_status": "TEXT DEFAULT ''",
            "headless_log": "TEXT DEFAULT ''",
            "review_feedback": "TEXT DEFAULT ''",
            "revision": "INTEGER DEFAULT 1",
            "source_key": "TEXT DEFAULT ''",
            "updated_at": "REAL",
        }
        for col, col_def in migrations.items():
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")


init_db()


def touch_task(conn, task_id: int) -> None:
    conn.execute("UPDATE tasks SET updated_at = ? WHERE id = ?", (time.time(), task_id))


def reap_stale_tasks() -> int:
    """Passe en erreur les tâches restées "running" sans aucune activité."""
    now = time.time()
    cutoff = now - STALE_TASK_MINUTES * 60
    reaped = 0
    with get_db() as conn:
        rows = conn.execute(
            """SELECT id, steps_json, created_at, updated_at FROM tasks
               WHERE status = 'running' AND COALESCE(updated_at, created_at) < ?""",
            (cutoff,),
        ).fetchall()
        for r in rows:
            last = r["updated_at"] or r["created_at"]
            steps = json.loads(r["steps_json"] or "{}")
            for name, info in steps.items():
                if info.get("status") == "running":
                    start = info.get("start", last)
                    steps[name] = {
                        **info,
                        "status": "error",
                        "duration": round(max(0.0, last - start), 1),
                        "note": "Interrompu",
                    }
            idle_min = int((now - last) / 60)
            conn.execute(
                """UPDATE tasks SET status = 'error', steps_json = ?, finished_at = ?,
                       summary = CASE WHEN summary = '' THEN ? ELSE summary END
                   WHERE id = ?""",
                (
                    json.dumps(steps),
                    last,
                    f"Interrompu : aucune nouvelle depuis {idle_min} min "
                    "(génération abandonnée ou ComfyUI arrêté).",
                    r["id"],
                ),
            )
            reaped += 1
    return reaped


async def _reaper_loop():
    while True:
        try:
            if reap_stale_tasks():
                await notify_clients()
        except Exception:
            pass
        await asyncio.sleep(60)


@app.on_event("startup")
async def _start_background_jobs():
    reap_stale_tasks()
    asyncio.create_task(_reaper_loop())


class ConnectionManager:
    def __init__(self):
        self.active: List[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)

    async def broadcast(self, payload: dict):
        for ws in list(self.active):
            try:
                await ws.send_json(payload)
            except Exception:
                self.disconnect(ws)


manager = ConnectionManager()


def serialize_task(row: sqlite3.Row) -> dict:
    t = dict(row)
    t["steps"] = json.loads(t.pop("steps_json") or "{}")
    t["meta"] = json.loads(t.pop("meta_json") or "{}")
    return t


def get_full_state():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
    tasks = [serialize_task(r) for r in rows]
    try:
        lookup = task_render_lookup()
    except Exception:
        lookup = None
    if lookup:
        for t in tasks:
            t["render_url"] = lookup(t.get("meta", {}).get("file", ""), t.get("source_key", ""))
    now = time.time()
    last_seen = agent_state["last_seen"]
    online = last_seen > 0 and (now - last_seen) < ONLINE_TIMEOUT_SECONDS
    return {
        "mode": "observer",
        "server_time": now,
        "pipeline_steps": PIPELINE_STEPS,
        "agent": {**agent_state, "online": online},
        "tasks": tasks,
    }


async def notify_clients():
    await manager.broadcast(get_full_state())


# --- Modèles Pydantic ---
class AgentHeartbeat(BaseModel):
    worker_name: str = "PC GPU (ROCm)"
    status: str = "idle"
    gpu: str = ""
    comfyui: str = "unknown"


class TaskCreate(BaseModel):
    title: str
    prompt: Optional[str] = ""
    task_type: str = "asset_3d_only"
    raw_prompt: Optional[str] = ""
    status: str = "running"
    branch: Optional[str] = ""
    plan: Optional[str] = ""
    source_key: Optional[str] = ""
    meta: Optional[Dict[str, Any]] = None


class PlanUpdate(BaseModel):
    plan: str
    branch: Optional[str] = ""


class StepUpdate(BaseModel):
    step: str
    action: str  # "start", "end", "error" ou "skip"
    note: Optional[str] = ""
    duration: Optional[float] = None
    headless_status: Optional[str] = None
    headless_log: Optional[str] = None


class FinishUpdate(BaseModel):
    summary: str
    branch: Optional[str] = ""
    glb_url: Optional[str] = ""
    image_url: Optional[str] = ""
    status: str = "done"  # "done", "error" ou "review"
    headless_status: Optional[str] = ""
    headless_log: Optional[str] = ""


# --- Routes Frontend & WebSocket ---
@app.get("/", response_class=HTMLResponse)
async def dashboard():
    html_path = Path(__file__).parent / "index.html"
    return HTMLResponse(
        content=html_path.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    await ws.send_json(get_full_state())
    try:
        while True:
            await ws.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(ws)


# --- Routes API ---
@app.get("/api/health")
async def health():
    now = time.time()
    last_seen = agent_state["last_seen"]
    return {
        "status": "ok",
        "mode": "observer",
        "agent_online": last_seen > 0 and (now - last_seen) < ONLINE_TIMEOUT_SECONDS,
        "comfyui": agent_state["comfyui"],
    }


@app.post("/api/agent/heartbeat")
async def agent_heartbeat(data: AgentHeartbeat):
    agent_state.update({
        "last_seen": time.time(),
        "worker_name": data.worker_name,
        "status": data.status,
        "gpu": data.gpu,
        "comfyui": data.comfyui,
    })
    await notify_clients()
    return {"ok": True, "mode": "observer"}


@app.post("/api/system/test-webhook")
async def test_webhook():
    if not N8N_WEBHOOK_URL:
        raise HTTPException(400, "N8N_WEBHOOK_URL is not configured")
    payload = {
        "task_id": 0,
        "title": "Test alerte Noctarium",
        "task_type": "asset_3d_scene",
        "status": "done",
        "summary": "Alerte de test envoyée depuis Mission Control.",
        "branch": "feat/test-webhook",
        "headless_status": "PASS",
        "revision": 1,
        "dashboard_url": MISSION_CONTROL_PUBLIC_URL,
    }
    try:
        async with httpx.AsyncClient(timeout=8) as client:
            r = await client.post(N8N_WEBHOOK_URL, json=payload)
            r.raise_for_status()
            return {"ok": True, "webhook_url": N8N_WEBHOOK_URL, "status_code": r.status_code}
    except Exception as exc:
        raise HTTPException(502, f"Webhook call failed ({N8N_WEBHOOK_URL}): {exc}") from exc


@app.post("/api/tasks")
async def create_task(task: TaskCreate):
    task_type = task.task_type if task.task_type in TASK_TYPE_SKIPPED else "asset_3d_only"
    status = task.status if task.status in ("running", "done", "error", "pending") else "running"
    now = time.time()
    finished_at = now if status in ("done", "error") else None
    initial_steps = {
        step: {"status": "skipped", "duration": 0}
        for step in TASK_TYPE_SKIPPED[task_type]
    }
    prompt_val = task.prompt or ""
    raw_prompt_val = task.raw_prompt or prompt_val
    source_key = (task.source_key or "").strip()
    with get_db() as conn:
        if source_key:
            existing = conn.execute(
                "SELECT id, status FROM tasks WHERE source_key = ? LIMIT 1",
                (source_key,),
            ).fetchone()
            if existing:
                return {"id": existing["id"], "status": existing["status"], "existing": True}
        cur = conn.execute(
            """INSERT INTO tasks (title, task_type, prompt, raw_prompt, meta_json, status, plan, branch, source_key, steps_json, created_at, finished_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                task.title,
                task_type,
                prompt_val,
                raw_prompt_val,
                json.dumps(task.meta or {}),
                status,
                task.plan or "",
                task.branch or "",
                source_key,
                json.dumps(initial_steps),
                now,
                finished_at,
            ),
        )
        task_id = cur.lastrowid
        touch_task(conn, task_id)
    agent_state["last_seen"] = now
    if status == "running":
        agent_state["status"] = "busy"
    await notify_clients()
    return {"id": task_id, "status": status}


@app.post("/api/tasks/{task_id}/plan")
async def set_plan(task_id: int, data: PlanUpdate):
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE tasks SET plan = ?, branch = ? WHERE id = ?",
            (data.plan, data.branch, task_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Task not found")
        touch_task(conn, task_id)
    agent_state["last_seen"] = time.time()
    await notify_clients()
    return {"ok": True}


@app.post("/api/tasks/{task_id}/step")
async def update_step(task_id: int, data: StepUpdate):
    if data.step not in PIPELINE_STEPS:
        raise HTTPException(400, f"Invalid step: {data.step}")
    if data.action not in ("start", "progress", "end", "error", "skip"):
        raise HTTPException(400, f"Invalid action: {data.action}")
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT steps_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        start = steps.get(data.step, {}).get("start", now)
        if data.action == "start":
            steps[data.step] = {"status": "running", "start": now, "duration": 0, "note": data.note or ""}
        elif data.action == "progress":
            steps[data.step] = {"status": "running", "start": start, "duration": 0, "note": data.note or ""}
        elif data.action == "end":
            dur = round(data.duration, 1) if data.duration is not None else round(now - start, 1)
            steps[data.step] = {
                "status": "done",
                "start": start,
                "duration": dur,
                "note": data.note or "",
            }
        elif data.action == "error":
            dur = round(data.duration, 1) if data.duration is not None else round(now - start, 1)
            steps[data.step] = {
                "status": "error",
                "start": start,
                "duration": dur,
                "note": data.note or "",
            }
        elif data.action == "skip":
            steps[data.step] = {"status": "skipped", "duration": 0, "note": data.note or ""}
        conn.execute(
            """UPDATE tasks
               SET steps_json = ?,
                   headless_status = COALESCE(NULLIF(?, ''), headless_status),
                   headless_log = COALESCE(NULLIF(?, ''), headless_log)
               WHERE id = ?""",
            (json.dumps(steps), data.headless_status or "", data.headless_log or "", task_id),
        )
        touch_task(conn, task_id)
    agent_state["last_seen"] = now
    await notify_clients()
    return {"ok": True, "steps": steps}


@app.post("/api/tasks/{task_id}/image")
async def upload_image(task_id: int, file: UploadFile = File(...)):
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        raise HTTPException(400, "Only .png, .jpg, .jpeg, .webp files are supported")
    with get_db() as conn:
        row = conn.execute("SELECT revision FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        rev = row["revision"] or 1
        dest = ASSETS_DIR / f"task_{task_id}_r{rev}{ext}"
        dest.write_bytes(await file.read())
        image_url = f"/assets/task_{task_id}_r{rev}{ext}"
        conn.execute("UPDATE tasks SET image_url = ? WHERE id = ?", (image_url, task_id))
        touch_task(conn, task_id)
    agent_state["last_seen"] = time.time()
    await notify_clients()
    return {"ok": True, "image_url": image_url}


@app.post("/api/tasks/{task_id}/asset")
async def upload_asset(task_id: int, file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".glb"):
        raise HTTPException(400, "Only .glb files are supported")
    content = await file.read()
    with get_db() as conn:
        row = conn.execute("SELECT revision FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        rev = row["revision"] or 1
        dest = ASSETS_DIR / f"task_{task_id}_r{rev}.glb"
        dest.write_bytes(content)
        glb_url = f"/assets/task_{task_id}_r{rev}.glb"
        conn.execute(
            "UPDATE tasks SET glb_url = ?, glb_size_bytes = ? WHERE id = ?",
            (glb_url, len(content), task_id),
        )
        touch_task(conn, task_id)
    agent_state["last_seen"] = time.time()
    await notify_clients()
    return {"ok": True, "glb_url": glb_url, "size_bytes": len(content)}


@app.post("/api/tasks/{task_id}/finish")
async def finish_task(task_id: int, data: FinishUpdate):
    now = time.time()
    with get_db() as conn:
        row = conn.execute(
            "SELECT title, task_type, revision, branch, steps_json FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        final_branch = data.branch or row["branch"] or ""
        conn.execute(
            """UPDATE tasks
               SET status = ?, summary = ?,
                   branch = COALESCE(NULLIF(?, ''), branch),
                   glb_url = COALESCE(NULLIF(?, ''), glb_url),
                   image_url = COALESCE(NULLIF(?, ''), image_url),
                   headless_status = COALESCE(NULLIF(?, ''), headless_status),
                   headless_log = COALESCE(NULLIF(?, ''), headless_log),
                   steps_json = ?,
                   finished_at = ?
               WHERE id = ?""",
            (
                data.status,
                data.summary,
                data.branch,
                data.glb_url,
                data.image_url,
                data.headless_status,
                data.headless_log,
                json.dumps(steps),
                now,
                task_id,
            ),
        )
        touch_task(conn, task_id)
    agent_state["last_seen"] = now
    agent_state["status"] = "idle"
    await notify_clients()

    if N8N_WEBHOOK_URL:
        try:
            webhook_payload = {
                "task_id": task_id,
                "title": row["title"],
                "task_type": row["task_type"],
                "revision": row["revision"] or 1,
                "dashboard_url": MISSION_CONTROL_PUBLIC_URL,
                **data.model_dump(),
                "branch": final_branch,
            }
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(N8N_WEBHOOK_URL, json=webhook_payload)
        except Exception:
            pass

    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
async def delete_task(task_id: int):
    with get_db() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        if cur.rowcount == 0:
            raise HTTPException(404, "Task not found")
    for p in ASSETS_DIR.glob(f"task_{task_id}_*"):
        try:
            p.unlink()
        except OSError:
            pass
    await notify_clients()
    return {"ok": True}

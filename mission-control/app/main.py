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

app = FastAPI(title="Noctarium Mission Control")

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
    "review",
]

TASK_TYPE_SKIPPED: Dict[str, List[str]] = {
    "asset_3d_scene": [],
    "asset_3d_only": ["godot_code", "headless_test"],
    "godot_plugin": ["image_2d", "comfyui_3d"],
    "illustration_2d": ["comfyui_3d", "godot_code", "headless_test"],
}

system_paused = False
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
                steps_json TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                finished_at REAL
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
        }
        for col, col_def in migrations.items():
            if col not in existing_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {col_def}")


init_db()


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
    now = time.time()
    last_seen = agent_state["last_seen"]
    online = last_seen > 0 and (now - last_seen) < 30
    return {
        "paused": system_paused,
        "server_time": now,
        "pipeline_steps": PIPELINE_STEPS,
        "agent": {**agent_state, "online": online},
        "tasks": [serialize_task(r) for r in rows],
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
    prompt: str
    task_type: str = "asset_3d_scene"
    raw_prompt: Optional[str] = ""
    meta: Optional[Dict[str, Any]] = None


class PlanUpdate(BaseModel):
    plan: str
    branch: Optional[str] = ""


class StepUpdate(BaseModel):
    step: str
    action: str  # "start", "end", "error" ou "skip"
    note: Optional[str] = ""


class FinishUpdate(BaseModel):
    summary: str
    branch: Optional[str] = ""
    glb_url: Optional[str] = ""
    image_url: Optional[str] = ""
    status: str = "review"  # "review" ou "error"
    headless_status: Optional[str] = ""
    headless_log: Optional[str] = ""


class ReviewDecision(BaseModel):
    decision: str  # "approved" ou "changes_requested"
    feedback: Optional[str] = ""


# --- Routes Frontend & WebSocket ---
@app.get("/", response_class=HTMLResponse)
async def dashboard():
    html_path = Path(__file__).parent / "index.html"
    return html_path.read_text(encoding="utf-8")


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
        "paused": system_paused,
        "agent_online": last_seen > 0 and (now - last_seen) < 30,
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
    return {"ok": True, "paused": system_paused}


@app.post("/api/system/pause")
async def toggle_pause():
    global system_paused
    system_paused = not system_paused
    await notify_clients()
    return {"paused": system_paused}


@app.post("/api/system/test-webhook")
async def test_webhook():
    if not N8N_WEBHOOK_URL:
        raise HTTPException(400, "N8N_WEBHOOK_URL is not configured")
    payload = {
        "task_id": 0,
        "title": "Test alerte Noctarium",
        "task_type": "asset_3d_scene",
        "status": "review",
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
    task_type = task.task_type if task.task_type in TASK_TYPE_SKIPPED else "asset_3d_scene"
    initial_steps = {
        step: {"status": "skipped", "duration": 0}
        for step in TASK_TYPE_SKIPPED[task_type]
    }
    with get_db() as conn:
        cur = conn.execute(
            """INSERT INTO tasks (title, task_type, prompt, raw_prompt, meta_json, steps_json, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                task.title,
                task_type,
                task.prompt,
                task.raw_prompt or task.prompt,
                json.dumps(task.meta or {}),
                json.dumps(initial_steps),
                time.time(),
            ),
        )
        task_id = cur.lastrowid
    await notify_clients()
    return {"id": task_id, "status": "pending"}


@app.get("/api/tasks/next")
async def get_next_task():
    agent_state["last_seen"] = time.time()
    if system_paused:
        agent_state["status"] = "idle"
        await notify_clients()
        return {"task": None, "reason": "System is paused"}
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not row:
            agent_state["status"] = "idle"
            await notify_clients()
            return {"task": None}
        conn.execute(
            "UPDATE tasks SET status = 'running' WHERE id = ?", (row["id"],)
        )
    agent_state["status"] = "busy"
    task = serialize_task(row)
    task["status"] = "running"
    await notify_clients()
    return {"task": task}


@app.post("/api/tasks/{task_id}/plan")
async def set_plan(task_id: int, data: PlanUpdate):
    with get_db() as conn:
        cur = conn.execute(
            "UPDATE tasks SET plan = ?, branch = ? WHERE id = ?",
            (data.plan, data.branch, task_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Task not found")
    await notify_clients()
    return {"ok": True}


@app.post("/api/tasks/{task_id}/step")
async def update_step(task_id: int, data: StepUpdate):
    if data.step not in PIPELINE_STEPS:
        raise HTTPException(400, f"Invalid step: {data.step}")
    if data.action not in ("start", "end", "error", "skip"):
        raise HTTPException(400, f"Invalid action: {data.action}")
    with get_db() as conn:
        row = conn.execute(
            "SELECT steps_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        now = time.time()
        start = steps.get(data.step, {}).get("start", now)
        if data.action == "start":
            steps[data.step] = {"status": "running", "start": now, "duration": 0, "note": data.note or ""}
        elif data.action == "end":
            steps[data.step] = {
                "status": "done",
                "start": start,
                "duration": round(now - start, 1),
                "note": data.note or "",
            }
        elif data.action == "error":
            steps[data.step] = {
                "status": "error",
                "start": start,
                "duration": round(now - start, 1),
                "note": data.note or "",
            }
        elif data.action == "skip":
            steps[data.step] = {"status": "skipped", "duration": 0, "note": data.note or ""}
        conn.execute(
            "UPDATE tasks SET steps_json = ? WHERE id = ?",
            (json.dumps(steps), task_id),
        )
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
    await notify_clients()
    return {"ok": True, "glb_url": glb_url, "size_bytes": len(content)}


@app.post("/api/tasks/{task_id}/finish")
async def finish_task(task_id: int, data: FinishUpdate):
    with get_db() as conn:
        row = conn.execute(
            "SELECT title, task_type, revision, branch, steps_json FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        if data.status == "review":
            steps["review"] = {"status": "running", "start": time.time(), "duration": 0, "note": "En attente de validation"}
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
                time.time(),
                task_id,
            ),
        )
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


@app.post("/api/tasks/{task_id}/review")
async def review_task(task_id: int, data: ReviewDecision):
    if data.decision not in ("approved", "changes_requested"):
        raise HTTPException(400, "Invalid decision")
    with get_db() as conn:
        row = conn.execute(
            "SELECT task_type, revision, steps_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        now = time.time()
        if data.decision == "approved":
            rev_step = steps.get("review", {})
            start = rev_step.get("start", now)
            steps["review"] = {
                "status": "done",
                "start": start,
                "duration": round(now - start, 1),
                "note": "Approuvé",
            }
            conn.execute(
                """UPDATE tasks
                   SET status = 'approved', review_feedback = ?, steps_json = ?, finished_at = ?
                   WHERE id = ?""",
                (data.feedback or "", json.dumps(steps), now, task_id),
            )
        else:
            task_type = row["task_type"] if row["task_type"] in TASK_TYPE_SKIPPED else "asset_3d_scene"
            reset_steps = {
                step: {"status": "skipped", "duration": 0}
                for step in TASK_TYPE_SKIPPED[task_type]
            }
            conn.execute(
                """UPDATE tasks
                   SET status = 'pending', review_feedback = ?, revision = ?, steps_json = ?, finished_at = NULL
                   WHERE id = ?""",
                (data.feedback or "", (row["revision"] or 1) + 1, json.dumps(reset_steps), task_id),
            )
    await notify_clients()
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

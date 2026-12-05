import json
import os
import sqlite3
import time
from pathlib import Path
from typing import List, Optional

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

PIPELINE_STEPS = [
    "plan",
    "image_2d",
    "comfyui_3d",
    "godot_code",
    "headless_test",
    "review",
]

system_paused = False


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
                prompt TEXT NOT NULL,
                status TEXT DEFAULT 'pending',
                plan TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                branch TEXT DEFAULT '',
                glb_url TEXT DEFAULT '',
                steps_json TEXT DEFAULT '{}',
                created_at REAL NOT NULL,
                finished_at REAL
            )
        """)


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


def get_full_state():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
    tasks = []
    for r in rows:
        t = dict(r)
        t["steps"] = json.loads(t.pop("steps_json") or "{}")
        tasks.append(t)
    return {
        "paused": system_paused,
        "pipeline_steps": PIPELINE_STEPS,
        "tasks": tasks,
    }


async def notify_clients():
    await manager.broadcast(get_full_state())


# --- Modèles Pydantic ---
class TaskCreate(BaseModel):
    title: str
    prompt: str


class PlanUpdate(BaseModel):
    plan: str
    branch: Optional[str] = ""


class StepUpdate(BaseModel):
    step: str
    action: str  # "start" ou "end"


class FinishUpdate(BaseModel):
    summary: str
    branch: Optional[str] = ""
    glb_url: Optional[str] = ""
    status: str = "review"  # "review" ou "error"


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
    return {"status": "ok", "paused": system_paused}


@app.post("/api/system/pause")
async def toggle_pause():
    global system_paused
    system_paused = not system_paused
    await notify_clients()
    return {"paused": system_paused}


@app.post("/api/tasks")
async def create_task(task: TaskCreate):
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO tasks (title, prompt, created_at) VALUES (?, ?, ?)",
            (task.title, task.prompt, time.time()),
        )
        task_id = cur.lastrowid
    await notify_clients()
    return {"id": task_id, "status": "pending"}


@app.get("/api/tasks/next")
async def get_next_task():
    if system_paused:
        return {"task": None, "reason": "System is paused"}
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM tasks WHERE status = 'pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not row:
            return {"task": None}
        conn.execute(
            "UPDATE tasks SET status = 'running' WHERE id = ?", (row["id"],)
        )
    task = dict(row)
    task["status"] = "running"
    task["steps"] = json.loads(task.pop("steps_json") or "{}")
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
    if data.action not in ("start", "end"):
        raise HTTPException(400, f"Invalid action: {data.action}")
    with get_db() as conn:
        row = conn.execute(
            "SELECT steps_json FROM tasks WHERE id = ?", (task_id,)
        ).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        steps = json.loads(row["steps_json"] or "{}")
        now = time.time()
        if data.action == "start":
            steps[data.step] = {"status": "running", "start": now, "duration": 0}
        elif data.action == "end":
            start = steps.get(data.step, {}).get("start", now)
            steps[data.step] = {
                "status": "done",
                "start": start,
                "duration": round(now - start, 1),
            }
        conn.execute(
            "UPDATE tasks SET steps_json = ? WHERE id = ?",
            (json.dumps(steps), task_id),
        )
    await notify_clients()
    return {"ok": True, "steps": steps}


@app.post("/api/tasks/{task_id}/asset")
async def upload_asset(task_id: int, file: UploadFile = File(...)):
    if not file.filename or not file.filename.lower().endswith(".glb"):
        raise HTTPException(400, "Only .glb files are supported")
    with get_db() as conn:
        row = conn.execute("SELECT id FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Task not found")
        dest = ASSETS_DIR / f"task_{task_id}.glb"
        dest.write_bytes(await file.read())
        glb_url = f"/assets/task_{task_id}.glb"
        conn.execute("UPDATE tasks SET glb_url = ? WHERE id = ?", (glb_url, task_id))
    await notify_clients()
    return {"ok": True, "glb_url": glb_url}


@app.post("/api/tasks/{task_id}/finish")
async def finish_task(task_id: int, data: FinishUpdate):
    with get_db() as conn:
        cur = conn.execute(
            """UPDATE tasks
               SET status = ?, summary = ?, branch = COALESCE(NULLIF(?, ''), branch),
                   glb_url = ?, finished_at = ?
               WHERE id = ?""",
            (data.status, data.summary, data.branch, data.glb_url, time.time(), task_id),
        )
        if cur.rowcount == 0:
            raise HTTPException(404, "Task not found")
    await notify_clients()

    if N8N_WEBHOOK_URL:
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                await client.post(N8N_WEBHOOK_URL, json={"task_id": task_id, **data.model_dump()})
        except Exception:
            pass

    return {"ok": True}
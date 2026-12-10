#!/usr/bin/env python3
"""Passive real-time observer daemon for Noctarium Mission Control.

Observes:
1. ComfyUI (:8188) queue, history, and live WebSocket node/KSampler progress.
2. Noctarium Blender/Godot .glb exports in ~/noctarium/assets/meshes & sandbox/.
3. Continuous PC GPU + ComfyUI heartbeat to Mission Control (:8085).

100% Python 3 standard library, zero external dependencies, non-blocking.
"""

import base64
import hashlib
import json
import mimetypes
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

MISSION_CONTROL_URL = os.getenv("MISSION_CONTROL_URL", "http://192.168.10.11:8085").rstrip("/")
COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
COMFYUI_DIR = Path(os.getenv("COMFYUI_DIR", "~/ComfyUI")).expanduser().resolve()
NOCTARIUM_DIR = Path(os.getenv("NOCTARIUM_DIR", "~/noctarium")).expanduser().resolve()
STATE_FILE = Path(
    os.getenv("OBSERVER_STATE_FILE", "~/.local/state/noctarium-observer/state.json")
).expanduser().resolve()
HEARTBEAT_INTERVAL = max(5, int(os.getenv("OBSERVER_HEARTBEAT_INTERVAL", "10")))
BACKFILL_MAX = max(0, int(os.getenv("OBSERVER_BACKFILL_MAX", "10")))
BACKFILL_HOURS = max(1, int(os.getenv("OBSERVER_BACKFILL_HOURS", "24")))

_state_lock = threading.Lock()
_active_comfy: Dict[str, Dict[str, Any]] = {}  # prompt_id -> {task_id, start_time, graph, title}
_last_progress_ts: Dict[str, float] = {}
_pending_glbs: Dict[str, Tuple[int, float, int]] = {}  # rel_path -> (size, mtime, stable_count)


def _log(msg: str) -> None:
    ts = time.strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", file=sys.stderr, flush=True)


def _load_state() -> Dict[str, Any]:
    try:
        if STATE_FILE.is_file():
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        pass
    return {"comfyui_done": {}, "synced_glbs": {}}


def _save_state(st: Dict[str, Any]) -> None:
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)
    except Exception as exc:
        _log(f"State save warning: {exc}")


def _http_json(
    url: str,
    method: str = "GET",
    payload: Optional[Dict[str, Any]] = None,
    timeout: float = 4.0,
) -> Optional[Dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except Exception:
        return None


def _http_bytes(url: str, timeout: float = 15.0) -> Optional[bytes]:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return None


def _mc_post(path: str, payload: Dict[str, Any], timeout: float = 4.0) -> Optional[Dict[str, Any]]:
    return _http_json(f"{MISSION_CONTROL_URL}{path}", "POST", payload, timeout=timeout)


def _mc_upload_bytes(
    path: str, field_name: str, filename: str, content: bytes, mime: str, timeout: float = 30.0
) -> bool:
    boundary = f"----NoctariumObs{uuid.uuid4().hex}"
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = head + content + tail
    req = urllib.request.Request(
        f"{MISSION_CONTROL_URL}{path}",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status < 400
    except Exception:
        return False


def _mc_upload_file(path: str, field_name: str, file_path: Path, mime: Optional[str] = None) -> bool:
    if not file_path.is_file():
        return False
    m = mime or mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
    return _mc_upload_bytes(path, field_name, file_path.name, file_path.read_bytes(), m)


def _git_branch(repo_dir: Path) -> str:
    try:
        if not repo_dir.exists():
            return ""
        res = subprocess.run(
            ["git", "-C", str(repo_dir), "branch", "--show-current"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def _clean_gpu_name(raw: str) -> str:
    s = re.sub(r"^cuda:\d+\s*", "", raw or "").strip()
    s = re.sub(r"\s*:\s*native$", "", s).strip()
    return s or "AMD Radeon RX 6800 XT"


def _is_blender_running() -> bool:
    try:
        res = subprocess.run(["pgrep", "-x", "blender"], capture_output=True, timeout=1.5)
        return res.returncode == 0
    except Exception:
        return False


def _probe_comfyui() -> Tuple[str, str, bool]:
    stats = _http_json(f"{COMFYUI_URL}/system_stats", timeout=2.0)
    if not stats:
        return ("stopped", "AMD Radeon RX 6800 XT", False)
    dev = (stats.get("devices") or [{}])[0]
    gpu = _clean_gpu_name(dev.get("name", ""))
    q = _http_json(f"{COMFYUI_URL}/queue", timeout=2.0) or {}
    busy = bool(q.get("queue_running") or q.get("queue_pending"))
    return ("running", gpu, busy)


def _heartbeat_loop() -> None:
    while True:
        try:
            comfy_state, gpu_name, comfy_busy = _probe_comfyui()
            busy = comfy_busy or _is_blender_running()
            _mc_post(
                "/api/agent/heartbeat",
                {
                    "worker_name": "PC GPU (ROCm)",
                    "status": "busy" if busy else "idle",
                    "gpu": gpu_name,
                    "comfyui": comfy_state,
                },
                timeout=2.5,
            )
        except Exception:
            pass
        time.sleep(HEARTBEAT_INTERVAL)


def _extract_comfy_meta(graph: Dict[str, Any], prompt_id: str) -> Dict[str, Any]:
    img_name = ""
    title = ""
    seed = None
    steps = None
    for node in graph.values():
        if not isinstance(node, dict):
            continue
        ct = node.get("class_type", "")
        inp = node.get("inputs", {})
        if ct == "LoadImage" and not img_name:
            img_name = str(inp.get("image", ""))
        elif ct == "SaveGLB":
            prefix = str(inp.get("filename_prefix", ""))
            if prefix:
                cleaned = prefix.split("/")[-1]
                cleaned = re.sub(r"_(painted|shape)$", "", cleaned)
                if "_painted" in prefix or not title:
                    title = cleaned
        elif ct == "KSampler":
            seed = inp.get("seed")
            steps = inp.get("steps")
    if not title and img_name:
        title = Path(img_name).stem
    if not title:
        title = f"comfyui_{prompt_id[:8]}"
    return {
        "title": title,
        "image_name": img_name,
        "seed": seed,
        "steps": steps,
    }


def _find_comfy_input_image(img_name: str) -> Optional[Path]:
    if not img_name:
        return None
    p = COMFYUI_DIR / "input" / img_name
    if p.is_file():
        return p
    p2 = COMFYUI_DIR / "input" / Path(img_name).name
    return p2 if p2.is_file() else None


def _register_comfy_task(prompt_id: str, graph: Dict[str, Any]) -> Optional[int]:
    with _state_lock:
        if prompt_id in _active_comfy:
            return _active_comfy[prompt_id]["task_id"]

    meta = _extract_comfy_meta(graph, prompt_id)
    branch = _git_branch(NOCTARIUM_DIR)
    res = _mc_post(
        "/api/tasks",
        {
            "title": meta["title"],
            "task_type": "asset_3d_only",
            "status": "running",
            "branch": branch,
            "source_key": f"comfyui:{prompt_id}",
            "meta": {
                "source": "ComfyUI Hunyuan3D",
                "prompt_id": prompt_id,
                "seed": meta["seed"],
                "steps": meta["steps"],
                "image": meta["image_name"],
            },
        },
    )
    if not res or not res.get("id"):
        return None
    tid = int(res["id"])
    with _state_lock:
        _active_comfy[prompt_id] = {
            "task_id": tid,
            "start_time": time.time(),
            "graph": graph,
            "title": meta["title"],
        }

    if not res.get("existing"):
        img_path = _find_comfy_input_image(meta["image_name"])
        if img_path:
            _mc_upload_file(f"/api/tasks/{tid}/image", "file", img_path)
            _mc_post(
                f"/api/tasks/{tid}/step",
                {"step": "image_2d", "action": "end", "duration": 0.0, "note": img_path.name},
            )
        _mc_post(
            f"/api/tasks/{tid}/step",
            {
                "step": "comfyui_3d",
                "action": "start",
                "note": f"Hunyuan3D ({meta['steps'] or '?'} steps)",
            },
        )
        _log(f"Captured ComfyUI run #{tid}: {meta['title']} ({prompt_id[:8]})")
    return tid


def _extract_glb_output(outputs: Dict[str, Any]) -> Optional[Dict[str, str]]:
    candidates: List[Dict[str, str]] = []
    for nid, nout in outputs.items():
        if not isinstance(nout, dict):
            continue
        for items in nout.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and str(item.get("filename", "")).lower().endswith(".glb"):
                    candidates.append({
                        "node_id": str(nid),
                        "filename": item["filename"],
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                    })
    if not candidates:
        return None
    for c in candidates:
        if c["node_id"] == "23" or "painted" in c["filename"].lower():
            return c
    return candidates[-1]


def _finish_comfy_task(prompt_id: str, entry: Dict[str, Any], state: Dict[str, Any]) -> None:
    prompt_info = entry.get("prompt", [])
    graph = (
        prompt_info[2]
        if isinstance(prompt_info, list) and len(prompt_info) > 2 and isinstance(prompt_info[2], dict)
        else {}
    )
    tid = _register_comfy_task(prompt_id, graph)
    if not tid:
        return

    with _state_lock:
        info = _active_comfy.pop(prompt_id, None)
    start_t = info["start_time"] if info else time.time()
    dur = round(max(0.0, time.time() - start_t), 1)
    title = info["title"] if info else _extract_comfy_meta(graph, prompt_id)["title"]
    branch = _git_branch(NOCTARIUM_DIR)

    st = entry.get("status", {})
    if st.get("status_str") == "error":
        _mc_post(f"/api/tasks/{tid}/step", {"step": "comfyui_3d", "action": "error", "note": "ComfyUI error"})
        _mc_post(
            f"/api/tasks/{tid}/finish",
            {"summary": f"Erreur ComfyUI sur {title}", "status": "error", "branch": branch},
        )
        state["comfyui_done"][prompt_id] = tid
        _save_state(state)
        return

    glb = _extract_glb_output(entry.get("outputs", {}))
    size_mb = 0.0
    if glb:
        rel = Path(glb["subfolder"]) / glb["filename"] if glb["subfolder"] else Path(glb["filename"])
        local_glb = COMFYUI_DIR / "output" / rel
        glb_bytes: Optional[bytes] = None
        if local_glb.is_file():
            glb_bytes = local_glb.read_bytes()
        else:
            qs = urllib.parse.urlencode({
                "filename": glb["filename"],
                "subfolder": glb["subfolder"],
                "type": glb["type"],
            })
            glb_bytes = _http_bytes(f"{COMFYUI_URL}/view?{qs}")
        if glb_bytes:
            size_mb = round(len(glb_bytes) / (1024 * 1024), 2)
            _mc_upload_bytes(f"/api/tasks/{tid}/asset", "file", glb["filename"], glb_bytes, "model/gltf-binary")

    _mc_post(
        f"/api/tasks/{tid}/step",
        {"step": "comfyui_3d", "action": "end", "duration": dur, "note": f"{size_mb} Mo"},
    )
    _mc_post(
        f"/api/tasks/{tid}/finish",
        {
            "summary": f"{title}.glb ({size_mb} Mo) généré via ComfyUI",
            "status": "done",
            "branch": branch,
        },
    )
    state["comfyui_done"][prompt_id] = tid
    _save_state(state)
    _log(f"Finished ComfyUI run #{tid}: {title} ({size_mb} Mo)")


def _poll_comfyui(state: Dict[str, Any]) -> None:
    q = _http_json(f"{COMFYUI_URL}/queue", timeout=2.5)
    if q:
        for item in q.get("queue_running", []):
            if isinstance(item, list) and len(item) >= 3 and isinstance(item[2], dict):
                pid = str(item[1])
                if pid not in state["comfyui_done"]:
                    _register_comfy_task(pid, item[2])

    hist = _http_json(f"{COMFYUI_URL}/history", timeout=3.5)
    if hist and isinstance(hist, dict):
        for pid, entry in hist.items():
            if pid not in state["comfyui_done"] and isinstance(entry, dict):
                _finish_comfy_task(pid, entry, state)


def _ws_read_frame(sock: socket.socket) -> Optional[Tuple[int, bytes]]:
    def exact(n: int) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("EOF")
            buf.extend(chunk)
        return bytes(buf)

    hdr = exact(2)
    opcode = hdr[0] & 0x0F
    masked = (hdr[1] & 0x80) != 0
    length = hdr[1] & 0x7F
    if length == 126:
        length = struct.unpack("!H", exact(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", exact(8))[0]
    mask = exact(4) if masked else b""
    payload = exact(length)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return opcode, payload


def _comfy_ws_loop() -> None:
    parsed = urllib.parse.urlparse(COMFYUI_URL)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8188
    cid = f"noctarium-obs-{uuid.uuid4().hex[:8]}"

    while True:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.create_connection((host, port), timeout=5)
            key = base64.b64encode(os.urandom(16)).decode()
            req = (
                f"GET /ws?clientId={cid} HTTP/1.1\r\n"
                f"Host: {host}:{port}\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            )
            sock.sendall(req.encode())
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise ConnectionError("WS handshake failed")
                buf += chunk
            sock.settimeout(30)

            current_node = ""
            while True:
                frame = _ws_read_frame(sock)
                if not frame:
                    break
                opcode, payload = frame
                if opcode == 0x8:  # close
                    break
                if opcode == 0x9:  # ping -> pong
                    sock.sendall(b"\x8a\x00")
                    continue
                if opcode != 0x1:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except Exception:
                    continue
                mtype = msg.get("type")
                mdata = msg.get("data") or {}
                pid = mdata.get("prompt_id")
                if not pid:
                    continue
                with _state_lock:
                    info = _active_comfy.get(pid)
                if not info:
                    continue
                tid = info["task_id"]

                if mtype == "executing":
                    node_id = mdata.get("node")
                    if node_id:
                        node_ct = info["graph"].get(str(node_id), {}).get("class_type", f"Node {node_id}")
                        current_node = node_ct
                        _mc_post(
                            f"/api/tasks/{tid}/step",
                            {"step": "comfyui_3d", "action": "progress", "note": node_ct},
                            timeout=2.0,
                        )
                elif mtype == "progress":
                    val = mdata.get("value", 0)
                    mx = mdata.get("max", 0)
                    now = time.time()
                    if mx and (now - _last_progress_ts.get(pid, 0.0) >= 2.0 or val == mx):
                        _last_progress_ts[pid] = now
                        pct = int((val / mx) * 100)
                        label = f"{current_node} · {val}/{mx} ({pct}%)" if current_node else f"{val}/{mx} ({pct}%)"
                        _mc_post(
                            f"/api/tasks/{tid}/step",
                            {"step": "comfyui_3d", "action": "progress", "note": label},
                            timeout=2.0,
                        )
        except Exception:
            time.sleep(5)
        finally:
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass


def _read_glb_generator(glb_path: Path) -> str:
    try:
        with glb_path.open("rb") as f:
            hdr = f.read(20)
            if len(hdr) < 20:
                return ""
            magic, _, _, chunk_len, _ = struct.unpack("<4sIIII", hdr)
            if magic != b"glTF" or chunk_len > 2_000_000:
                return ""
            j = json.loads(f.read(chunk_len).decode("utf-8", errors="replace"))
            return str((j.get("asset") or {}).get("generator", ""))
    except Exception:
        return ""


def _find_companion_image(glb_path: Path) -> Optional[Path]:
    stem = glb_path.stem
    parent = glb_path.parent
    imgs = [
        p for p in parent.iterdir()
        if p.is_file()
        and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")
        and not any(bad in p.name.lower() for bad in ("_bump", "_normal", "_roughness", "_metallic"))
    ]
    for pattern in ("cover_front_albedo", "open_pages_albedo", "albedo"):
        for p in imgs:
            if p.name.startswith(stem) and pattern in p.name.lower():
                return p
    for p in imgs:
        if p.name.startswith(stem):
            return p

    base_id = re.sub(r"_(closed|open|raw)$", "", stem)
    tex_root = NOCTARIUM_DIR / "assets" / "textures"
    if tex_root.is_dir():
        for p in tex_root.rglob("*.png"):
            if p.name.startswith(f"{base_id}_glyph"):
                return p
        for p in tex_root.rglob("*.png"):
            if p.name.startswith(base_id):
                return p
    return None


def _sync_glb_file(glb_path: Path, rel_path: str, size: int, mtime: float, state: Dict[str, Any]) -> None:
    gen = _read_glb_generator(glb_path)
    is_blender = "blender" in gen.lower()
    task_type = "asset_3d_blender" if is_blender else "asset_3d_only"
    source_label = gen or "GLB Export"
    branch = _git_branch(NOCTARIUM_DIR)

    res = _mc_post(
        "/api/tasks",
        {
            "title": glb_path.stem,
            "task_type": task_type,
            "status": "running",
            "branch": branch,
            "source_key": f"glb:{rel_path}:{int(mtime)}",
            "meta": {"source": source_label, "file": rel_path},
        },
    )
    if not res or not res.get("id"):
        return
    tid = int(res["id"])
    if not res.get("existing"):
        img = _find_companion_image(glb_path)
        if img:
            _mc_upload_file(f"/api/tasks/{tid}/image", "file", img)
            _mc_post(f"/api/tasks/{tid}/step", {"step": "image_2d", "action": "end", "duration": 0.0, "note": img.name})
        else:
            _mc_post(f"/api/tasks/{tid}/step", {"step": "image_2d", "action": "skip"})

        _mc_upload_file(f"/api/tasks/{tid}/asset", "file", glb_path, "model/gltf-binary")
        step_name = "godot_code" if is_blender else "comfyui_3d"
        size_mb = round(size / (1024 * 1024), 2)
        _mc_post(f"/api/tasks/{tid}/step", {"step": step_name, "action": "end", "duration": 0.0, "note": f"{size_mb} Mo"})
        _mc_post(
            f"/api/tasks/{tid}/finish",
            {
                "summary": f"{glb_path.name} ({size_mb} Mo) · {source_label}",
                "status": "done",
                "branch": branch,
            },
        )
        _log(f"Synced GLB #{tid}: {rel_path} ({size_mb} Mo)")

    state["synced_glbs"][rel_path] = {"mtime": mtime, "size": size, "task_id": tid}
    _save_state(state)


def _poll_noctarium_glbs(state: Dict[str, Any]) -> None:
    roots = [NOCTARIUM_DIR / "assets" / "meshes", NOCTARIUM_DIR / "sandbox"]
    found: List[Tuple[Path, str, int, float]] = []
    for root in roots:
        if not root.is_dir():
            continue
        for p in root.rglob("*.glb"):
            try:
                st = p.stat()
                rel = str(p.relative_to(NOCTARIUM_DIR))
                found.append((p, rel, st.st_size, st.st_mtime))
            except OSError:
                continue

    if not found:
        return

    # Initial backfill on fresh state
    if not state["synced_glbs"]:
        cutoff = time.time() - (BACKFILL_HOURS * 3600)
        recent = sorted([x for x in found if x[3] >= cutoff], key=lambda x: x[3])
        to_backfill = recent[-BACKFILL_MAX:] if BACKFILL_MAX else []
        backfill_set = {x[1] for x in to_backfill}
        for _, rel, size, mtime in found:
            if rel not in backfill_set:
                state["synced_glbs"][rel] = {"mtime": mtime, "size": size, "task_id": 0}
        _save_state(state)
        for p, rel, size, mtime in to_backfill:
            _sync_glb_file(p, rel, size, mtime, state)
        return

    for p, rel, size, mtime in sorted(found, key=lambda x: x[3]):
        prev = state["synced_glbs"].get(rel)
        if prev and prev.get("mtime") == mtime and prev.get("size") == size:
            continue
        pend = _pending_glbs.get(rel)
        if pend and pend[0] == size and pend[1] == mtime:
            count = pend[2] + 1
            if count >= 2:
                _pending_glbs.pop(rel, None)
                _sync_glb_file(p, rel, size, mtime, state)
            else:
                _pending_glbs[rel] = (size, mtime, count)
        else:
            _pending_glbs[rel] = (size, mtime, 1)


# --- Galerie des assets : rendu Blender + stats de chaque .glb du jeu -------------------

GALLERY_ENABLED = os.getenv("GALLERY_ENABLED", "1") != "0"
GALLERY_INTERVAL = max(5, int(os.getenv("GALLERY_INTERVAL", "20")))
GALLERY_RENDER_SIZE = max(128, int(os.getenv("GALLERY_RENDER_SIZE", "512")))
GALLERY_UPLOAD_GLB = os.getenv("GALLERY_UPLOAD_GLB", "1") != "0"
BLENDER_BIN = os.getenv("BLENDER_BIN", "blender")
RENDER_SCRIPT = Path(__file__).resolve().parent / "render_glb.py"
GALLERY_WORK_DIR = STATE_FILE.parent / "gallery"
_sha_cache: Dict[str, Tuple[int, float, str]] = {}  # rel -> (size, mtime, sha)


def _mc_multipart(
    path: str,
    fields: Dict[str, str],
    files: List[Tuple[str, str, bytes, str]],
    timeout: float = 120.0,
) -> Optional[Dict[str, Any]]:
    boundary = f"----NoctariumObs{uuid.uuid4().hex}"
    parts: List[bytes] = []
    for name, value in fields.items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            + value.encode("utf-8")
            + b"\r\n"
        )
    for field, filename, content, mime in files:
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
                f"Content-Type: {mime}\r\n\r\n"
            ).encode()
            + content
            + b"\r\n"
        )
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{MISSION_CONTROL_URL}{path}",
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except Exception as exc:
        _log(f"Gallery upload failed ({path}): {exc}")
        return None


def _file_sha(path: Path, rel: str, size: int, mtime: float) -> str:
    cached = _sha_cache.get(rel)
    if cached and cached[0] == size and cached[1] == mtime:
        return cached[2]
    h = hashlib.sha1()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    sha = h.hexdigest()
    _sha_cache[rel] = (size, mtime, sha)
    return sha


def _git_file_info(rel: str) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    try:
        res = subprocess.run(
            ["git", "-C", str(NOCTARIUM_DIR), "log", "-1", "--format=%h%x1f%s%x1f%ct%x1f%an", "--", rel],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode == 0 and res.stdout.strip():
            h, subject, ts, author = res.stdout.strip().split("\x1f", 3)
            info = {"hash": h, "subject": subject, "timestamp": int(ts), "author": author}
        dirty = subprocess.run(
            ["git", "-C", str(NOCTARIUM_DIR), "status", "--porcelain", "--", rel],
            capture_output=True, text=True, timeout=5,
        )
        if dirty.returncode == 0 and dirty.stdout.strip():
            info["uncommitted"] = True
        info["branch"] = _git_branch(NOCTARIUM_DIR)
    except Exception:
        pass
    return info


def _find_source_script(glb_name: str) -> str:
    tools = NOCTARIUM_DIR / "tools"
    if not tools.is_dir():
        return ""
    for p in sorted(tools.glob("*.py")):
        try:
            if glb_name in p.read_text(encoding="utf-8", errors="ignore"):
                return str(p.relative_to(NOCTARIUM_DIR))
        except OSError:
            continue
    return ""


def _render_glb(glb_path: Path, out_dir: Path) -> Tuple[Dict[str, Any], str]:
    """Lance Blender en arrière-plan. Renvoie (stats, message d'erreur)."""
    if out_dir.exists():
        for p in out_dir.iterdir():
            p.unlink()
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        "nice", "-n", "10", BLENDER_BIN, "-b", "--factory-startup", "-P", str(RENDER_SCRIPT),
        "--", str(glb_path), str(out_dir), str(GALLERY_RENDER_SIZE),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {}, str(exc)
    stats_file = out_dir / "stats.json"
    if res.returncode != 0 or not stats_file.is_file():
        tail = (res.stderr or res.stdout or "").strip().splitlines()[-3:]
        return {}, " | ".join(tail) or f"blender exit {res.returncode}"
    return json.loads(stats_file.read_text(encoding="utf-8")), ""


def _publish_gallery_version(glb_path: Path, rel: str, sha: str, mtime: float) -> bool:
    out_dir = GALLERY_WORK_DIR / "render"
    stats, err = _render_glb(glb_path, out_dir)
    meta = {
        "path": rel,
        "sha": sha,
        "size_bytes": glb_path.stat().st_size,
        "modified_at": mtime,
        "stats": stats,
        "render_error": err,
        "generator": _read_glb_generator(glb_path),
        "source_script": _find_source_script(glb_path.name),
        "commit": _git_file_info(rel),
    }
    files: List[Tuple[str, str, bytes, str]] = []
    for view in stats.get("views", []):
        img = out_dir / f"{view}.png"
        if img.is_file():
            files.append(("views", f"{view}.png", img.read_bytes(), "image/png"))
    if GALLERY_UPLOAD_GLB:
        files.append(("glb", glb_path.name, glb_path.read_bytes(), "model/gltf-binary"))
    res = _mc_multipart("/api/gallery/versions", {"meta": json.dumps(meta)}, files)
    if res and res.get("ok"):
        status = "rendu KO" if err else f"{stats.get('triangles', 0)} tris"
        _log(f"Gallery: {rel} ({status})")
        return True
    return False


def _scan_game_glbs() -> List[Tuple[Path, str, int, float]]:
    found: List[Tuple[Path, str, int, float]] = []
    for root in (NOCTARIUM_DIR / "assets" / "meshes", NOCTARIUM_DIR / "sandbox"):
        if not root.is_dir():
            continue
        for p in root.rglob("*.glb"):
            try:
                st = p.stat()
                found.append((p, str(p.relative_to(NOCTARIUM_DIR)), st.st_size, st.st_mtime))
            except OSError:
                continue
    return found


def _gallery_loop() -> None:
    last_present: Optional[List[str]] = None
    while True:
        try:
            known_res = _http_json(f"{MISSION_CONTROL_URL}/api/gallery/known", timeout=10)
            if known_res is None:
                time.sleep(GALLERY_INTERVAL)
                continue
            known = {k: set(v) for k, v in (known_res.get("known") or {}).items()}
            found = _scan_game_glbs()
            now = time.time()
            # Plus récents d'abord : ce que l'agent vient de produire apparaît en premier.
            for p, rel, size, mtime in sorted(found, key=lambda x: -x[3]):
                if now - mtime < 5:  # fichier encore en cours d'écriture
                    continue
                sha = _file_sha(p, rel, size, mtime)
                if sha in known.get(rel, set()):
                    continue
                if _publish_gallery_version(p, rel, sha, mtime):
                    known.setdefault(rel, set()).add(sha)
            present = sorted(rel for _, rel, _, _ in found)
            if present != last_present and _mc_post("/api/gallery/present", {"paths": present}, timeout=10):
                last_present = present
        except Exception as exc:
            _log(f"Gallery loop warning: {exc}")
        time.sleep(GALLERY_INTERVAL)


# --- Journal de bord du jeu (voir noctarium_journal.py) -----------------------------------

JOURNAL_ENABLED = os.getenv("JOURNAL_ENABLED", "1") != "0"
JOURNAL_INTERVAL = max(10, int(os.getenv("JOURNAL_INTERVAL", "30")))
JOURNAL_STATE_FILE = STATE_FILE.parent / "journal.json"


def _start_journal() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import noctarium_journal

    try:
        jstate = json.loads(JOURNAL_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        jstate = {}

    def save(st: Dict[str, Any]) -> None:
        try:
            JOURNAL_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = JOURNAL_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(st), encoding="utf-8")
            tmp.replace(JOURNAL_STATE_FILE)
        except Exception as exc:
            _log(f"Journal state save warning: {exc}")

    def post(path: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        return _mc_post(path, payload, timeout=30)

    journal = noctarium_journal.GameJournal(NOCTARIUM_DIR, jstate, save, post, _log)
    noctarium_journal.run_journal_loops(journal, JOURNAL_INTERVAL, _log)


def main() -> None:
    _log(f"Starting Noctarium Observer -> {MISSION_CONTROL_URL}")
    state = _load_state()
    state.setdefault("comfyui_done", {})
    state.setdefault("synced_glbs", {})

    threading.Thread(target=_heartbeat_loop, name="obs-heartbeat", daemon=True).start()
    threading.Thread(target=_comfy_ws_loop, name="obs-comfy-ws", daemon=True).start()
    if GALLERY_ENABLED:
        threading.Thread(target=_gallery_loop, name="obs-gallery", daemon=True).start()
    if JOURNAL_ENABLED:
        _start_journal()

    while True:
        try:
            _poll_comfyui(state)
            _poll_noctarium_glbs(state)
        except Exception as exc:
            _log(f"Observer loop warning: {exc}")
        time.sleep(2.5)


if __name__ == "__main__":
    main()

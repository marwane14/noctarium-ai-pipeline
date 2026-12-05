import asyncio
import json
import mimetypes
import os
import random
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import httpx
from mcp.server.mcpserver import MCPServer

COMFYUI_URL = os.getenv("COMFYUI_URL", "http://127.0.0.1:8188").rstrip("/")
COMFYUI_DIR = Path(os.getenv("COMFYUI_DIR", "~/ComfyUI")).expanduser().resolve()
COMFYUI_START_SCRIPT = Path(
    os.getenv("COMFYUI_START_SCRIPT", str(COMFYUI_DIR / "run_rocm.sh"))
).expanduser().resolve()
WORKFLOW_PATH = Path(
    os.getenv(
        "COMFYUI_WORKFLOW_PATH",
        str(Path(__file__).parent / "workflows" / "hunyuan3d_api.json"),
    )
).expanduser().resolve()
MISSION_CONTROL_URL = os.getenv("MISSION_CONTROL_URL", "http://192.168.10.11:8085").rstrip("/")

mcp = MCPServer("noctarium-comfyui")


def _log(msg: str) -> None:
    print(f"[noctarium-comfyui] {msg}", file=sys.stderr, flush=True)


def _sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", name.strip()).strip("_")
    return cleaned or "noctarium_asset"


def _extract_glb_from_outputs(
    outputs: Dict[str, Any], preferred_node_id: str = "23"
) -> Optional[Dict[str, str]]:
    ordered_keys = [preferred_node_id] + [k for k in outputs.keys() if k != preferred_node_id]
    for node_id in ordered_keys:
        node_out = outputs.get(node_id)
        if not isinstance(node_out, dict):
            continue
        for items in node_out.values():
            if not isinstance(items, list):
                continue
            for item in items:
                if isinstance(item, dict) and str(item.get("filename", "")).lower().endswith(".glb"):
                    return {
                        "filename": item["filename"],
                        "subfolder": item.get("subfolder", ""),
                        "type": item.get("type", "output"),
                    }
    return None


async def ensure_comfyui_running(timeout_seconds: int = 120) -> Dict[str, Any]:
    """Ensure local ComfyUI is reachable; start run_rocm.sh if offline."""
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            r = await client.get(f"{COMFYUI_URL}/system_stats")
            if r.status_code == 200:
                return {"running": True, "started_now": False}
        except Exception:
            pass

    if not COMFYUI_START_SCRIPT.is_file():
        raise FileNotFoundError(f"ComfyUI start script not found: {COMFYUI_START_SCRIPT}")

    _log(f"ComfyUI offline — launching {COMFYUI_START_SCRIPT}")
    log_path = COMFYUI_DIR / "mcp_autostart.log"
    log_fp = open(log_path, "ab")
    subprocess.Popen(
        ["bash", str(COMFYUI_START_SCRIPT)],
        cwd=str(COMFYUI_DIR),
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    deadline = time.time() + timeout_seconds
    async with httpx.AsyncClient(timeout=5) as client:
        while time.time() < deadline:
            try:
                r = await client.get(f"{COMFYUI_URL}/system_stats")
                if r.status_code == 200:
                    _log("ComfyUI is now online.")
                    return {"running": True, "started_now": True}
            except Exception:
                pass
            await asyncio.sleep(2)

    raise RuntimeError(f"ComfyUI did not become ready within {timeout_seconds}s (see {log_path})")


@mcp.tool()
async def check_comfyui_status() -> Dict[str, Any]:
    """Check ComfyUI availability, GPU/VRAM stats, queue state, and workflow presence."""
    status: Dict[str, Any] = {
        "online": False,
        "comfyui_url": COMFYUI_URL,
        "workflow_exists": WORKFLOW_PATH.is_file(),
        "workflow_path": str(WORKFLOW_PATH),
    }
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            stats_r = await client.get(f"{COMFYUI_URL}/system_stats")
            stats_r.raise_for_status()
            stats = stats_r.json()
            dev = (stats.get("devices") or [{}])[0]
            vram_total = dev.get("vram_total", 0)
            vram_free = dev.get("vram_free", 0)
            status.update({
                "online": True,
                "gpu_name": dev.get("name", "unknown"),
                "vram_total_gb": round(vram_total / (1024**3), 2) if vram_total else 0,
                "vram_free_gb": round(vram_free / (1024**3), 2) if vram_free else 0,
            })
            q_r = await client.get(f"{COMFYUI_URL}/queue")
            if q_r.status_code == 200:
                q = q_r.json()
                status["queue_running"] = len(q.get("queue_running", []))
                status["queue_pending"] = len(q.get("queue_pending", []))
        except Exception as exc:
            status["error"] = str(exc)
    return status


@mcp.tool()
async def generate_3d_asset(
    image_path: str,
    output_dir: str,
    asset_name: str = "noctarium_asset",
    steps: int = 40,
    threshold: float = 0.8,
    seed: Optional[int] = None,
    task_id: Optional[int] = None,
    timeout_seconds: int = 900,
) -> Dict[str, Any]:
    """Generate a textured 3D .glb asset from a 2D image via ComfyUI Hunyuan3D 2.1."""
    src = Path(image_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"Input image not found: {src}")
    if not WORKFLOW_PATH.is_file():
        raise FileNotFoundError(f"Workflow JSON not found: {WORKFLOW_PATH}")

    safe_name = _sanitize_name(asset_name)
    out_dir = Path(output_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    dest_path = out_dir / f"{safe_name}.glb"

    start_time = time.time()
    await ensure_comfyui_running()

    mime, _ = mimetypes.guess_type(str(src))
    mime = mime or "image/png"
    used_seed = seed if seed is not None else random.randint(1, 2_147_483_647)

    async with httpx.AsyncClient(timeout=60) as client:
        up_r = await client.post(
            f"{COMFYUI_URL}/upload/image",
            files={"image": (src.name, src.read_bytes(), mime)},
            data={"overwrite": "true"},
        )
        up_r.raise_for_status()
        up_data = up_r.json()
        uploaded_name = up_data["name"]
        if up_data.get("subfolder"):
            uploaded_name = f"{up_data['subfolder']}/{uploaded_name}"

        workflow = json.loads(WORKFLOW_PATH.read_text(encoding="utf-8"))
        workflow["2"]["inputs"]["image"] = uploaded_name
        workflow["7"]["inputs"]["seed"] = used_seed
        workflow["7"]["inputs"]["steps"] = int(steps)
        workflow["9"]["inputs"]["threshold"] = float(threshold)
        workflow["10"]["inputs"]["filename_prefix"] = f"3d/{safe_name}_shape"
        workflow["23"]["inputs"]["filename_prefix"] = f"3d/{safe_name}_painted"

        prompt_r = await client.post(
            f"{COMFYUI_URL}/prompt",
            json={"prompt": workflow, "client_id": str(uuid.uuid4())},
        )
        if prompt_r.status_code != 200:
            raise RuntimeError(f"ComfyUI /prompt error {prompt_r.status_code}: {prompt_r.text}")
        prompt_json = prompt_r.json()
        if prompt_json.get("node_errors"):
            raise RuntimeError(f"ComfyUI node_errors: {json.dumps(prompt_json['node_errors'])}")
        prompt_id = prompt_json["prompt_id"]
        _log(f"Queued prompt_id={prompt_id} seed={used_seed} asset={safe_name}")

        history_entry: Optional[Dict[str, Any]] = None
        deadline = time.time() + timeout_seconds
        while time.time() < deadline:
            hist_r = await client.get(f"{COMFYUI_URL}/history/{prompt_id}")
            if hist_r.status_code == 200:
                hist = hist_r.json()
                if prompt_id in hist:
                    history_entry = hist[prompt_id]
                    break
            await asyncio.sleep(3)

        if history_entry is None:
            raise TimeoutError(f"ComfyUI prompt {prompt_id} timed out after {timeout_seconds}s")

        st = history_entry.get("status", {})
        if st.get("status_str") == "error":
            raise RuntimeError(f"ComfyUI execution failed: {json.dumps(st.get('messages', []))}")

        outputs = history_entry.get("outputs", {})
        glb_info = _extract_glb_from_outputs(outputs, preferred_node_id="23")

        copied = False
        if glb_info:
            rel = Path(glb_info["subfolder"]) / glb_info["filename"] if glb_info["subfolder"] else Path(glb_info["filename"])
            local_glb = COMFYUI_DIR / "output" / rel
            if local_glb.is_file():
                shutil.copy2(local_glb, dest_path)
                copied = True
            else:
                view_r = await client.get(
                    f"{COMFYUI_URL}/view",
                    params={
                        "filename": glb_info["filename"],
                        "subfolder": glb_info["subfolder"],
                        "type": glb_info["type"],
                    },
                )
                if view_r.status_code == 200:
                    dest_path.write_bytes(view_r.content)
                    copied = True

        if not copied:
            candidates = sorted(
                (COMFYUI_DIR / "output" / "3d").glob(f"{safe_name}_painted*.glb"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            recent = [p for p in candidates if p.stat().st_mtime >= start_time - 2]
            if not recent:
                raise FileNotFoundError(f"No painted .glb output found for prompt_id={prompt_id}")
            shutil.copy2(recent[0], dest_path)

    synced = False
    if task_id is not None and MISSION_CONTROL_URL:
        try:
            async with httpx.AsyncClient(timeout=30) as mc:
                await mc.post(
                    f"{MISSION_CONTROL_URL}/api/tasks/{task_id}/image",
                    files={"file": (src.name, src.read_bytes(), mime)},
                )
                glb_r = await mc.post(
                    f"{MISSION_CONTROL_URL}/api/tasks/{task_id}/asset",
                    files={"file": (dest_path.name, dest_path.read_bytes(), "model/gltf-binary")},
                )
                synced = glb_r.status_code == 200
        except Exception as exc:
            _log(f"Mission Control sync warning: {exc}")

    return {
        "ok": True,
        "glb_path": str(dest_path),
        "size_bytes": dest_path.stat().st_size,
        "duration_sec": round(time.time() - start_time, 1),
        "prompt_id": prompt_id,
        "seed": used_seed,
        "mission_control_synced": synced,
    }


if __name__ == "__main__":
    mcp.run()

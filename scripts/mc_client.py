#!/usr/bin/env python3
"""Zero-dependency CLI client for Noctarium Mission Control v2."""

import argparse
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_URL = os.getenv("MISSION_CONTROL_URL", "http://192.168.10.11:8085").rstrip("/")


def _request_json(
    base_url: str, method: str, path: str, payload: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code} on {method} {url}: {body}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Connection error on {method} {url}: {exc.reason}") from exc


def _upload_file(base_url: str, path: str, field_name: str, file_path: Path) -> Dict[str, Any]:
    if not file_path.is_file():
        raise SystemExit(f"File not found: {file_path}")
    boundary = f"----NoctariumBoundary{uuid.uuid4().hex}"
    mime, _ = mimetypes.guess_type(str(file_path))
    mime = mime or "application/octet-stream"
    file_bytes = file_path.read_bytes()

    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field_name}"; filename="{file_path.name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = head + file_bytes + tail

    url = f"{base_url.rstrip('/')}{path}"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        err = exc.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {exc.code} on POST {url}: {err}") from exc
    except urllib.error.URLError as exc:
        raise SystemExit(f"Connection error on POST {url}: {exc.reason}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description="Noctarium Mission Control CLI")
    parser.add_argument("--url", default=DEFAULT_URL, help="Mission Control base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check Mission Control health")

    hb = sub.add_parser("heartbeat", help="Send PC GPU heartbeat")
    hb.add_argument("--status", default="idle", choices=["idle", "busy"])
    hb.add_argument("--worker-name", default="PC GPU (ROCm)")
    hb.add_argument("--gpu", default="AMD Radeon RX 6800 XT")
    hb.add_argument("--comfyui", default="unknown", choices=["unknown", "running", "stopped"])
    hb.add_argument("--loop", action="store_true")
    hb.add_argument("--interval", type=int, default=15)

    st_cmd = sub.add_parser("start", help="Start a new observed run")
    st_cmd.add_argument("--title", required=True)
    st_cmd.add_argument(
        "--type",
        dest="task_type",
        default="asset_3d_scene",
        choices=["asset_3d_scene", "asset_3d_only", "godot_check", "godot_plugin", "illustration_2d"],
    )
    st_cmd.add_argument("--branch", default="")
    st_cmd.add_argument("--plan", default="")
    st_cmd.add_argument("--prompt", default="")

    pl = sub.add_parser("plan", help="Submit plan and branch for task")
    pl.add_argument("task_id", type=int)
    pl.add_argument("--branch", default="")
    pl_grp = pl.add_mutually_exclusive_group(required=True)
    pl_grp.add_argument("--plan", default=None)
    pl_grp.add_argument("--plan-file", default=None)

    st = sub.add_parser("step", help="Update pipeline step status")
    st.add_argument("task_id", type=int)
    st.add_argument(
        "step",
        choices=["plan", "image_2d", "comfyui_3d", "godot_code", "headless_test"],
    )
    st.add_argument("action", choices=["start", "end", "error", "skip"])
    st.add_argument("--note", default="")

    ui = sub.add_parser("upload-image", help="Upload 2D preview image")
    ui.add_argument("task_id", type=int)
    ui.add_argument("file_path")

    ug = sub.add_parser("upload-glb", help="Upload 3D .glb asset")
    ug.add_argument("task_id", type=int)
    ug.add_argument("file_path")

    fn = sub.add_parser("finish", help="Finish task and submit for review")
    fn.add_argument("task_id", type=int)
    fn.add_argument("--summary", required=True)
    fn.add_argument("--status", default="done", choices=["done", "error", "review"])
    fn.add_argument("--branch", default="")
    fn.add_argument("--headless-status", default="", choices=["", "PASS", "FAIL"])
    fn.add_argument("--headless-log", default="")
    fn.add_argument("--headless-log-file", default="")

    dl = sub.add_parser("delete", help="Delete task")
    dl.add_argument("task_id", type=int)

    args = parser.parse_args()

    if args.cmd == "status":
        print(json.dumps(_request_json(args.url, "GET", "/api/health"), indent=2))
    elif args.cmd == "heartbeat":
        payload = {
            "worker_name": args.worker_name,
            "status": args.status,
            "gpu": args.gpu,
            "comfyui": args.comfyui,
        }
        if not args.loop:
            print(json.dumps(_request_json(args.url, "POST", "/api/agent/heartbeat", payload), indent=2))
        else:
            try:
                while True:
                    res = _request_json(args.url, "POST", "/api/agent/heartbeat", payload)
                    print(json.dumps(res), flush=True)
                    time.sleep(max(3, args.interval))
            except KeyboardInterrupt:
                pass
    elif args.cmd == "start":
        res = _request_json(
            args.url,
            "POST",
            "/api/tasks",
            {
                "title": args.title,
                "task_type": args.task_type,
                "status": "running",
                "branch": args.branch,
                "plan": args.plan,
                "prompt": args.prompt,
                "raw_prompt": args.prompt,
            },
        )
        print(json.dumps(res, indent=2))
    elif args.cmd == "plan":
        plan_text = (
            Path(args.plan_file).read_text(encoding="utf-8")
            if args.plan_file
            else args.plan
        )
        res = _request_json(
            args.url,
            "POST",
            f"/api/tasks/{args.task_id}/plan",
            {"plan": plan_text, "branch": args.branch},
        )
        print(json.dumps(res, indent=2))
    elif args.cmd == "step":
        res = _request_json(
            args.url,
            "POST",
            f"/api/tasks/{args.task_id}/step",
            {"step": args.step, "action": args.action, "note": args.note},
        )
        print(json.dumps(res, indent=2))
    elif args.cmd == "upload-image":
        res = _upload_file(args.url, f"/api/tasks/{args.task_id}/image", "file", Path(args.file_path))
        print(json.dumps(res, indent=2))
    elif args.cmd == "upload-glb":
        res = _upload_file(args.url, f"/api/tasks/{args.task_id}/asset", "file", Path(args.file_path))
        print(json.dumps(res, indent=2))
    elif args.cmd == "finish":
        h_log = args.headless_log
        if args.headless_log_file:
            h_log = Path(args.headless_log_file).read_text(encoding="utf-8", errors="replace")
        res = _request_json(
            args.url,
            "POST",
            f"/api/tasks/{args.task_id}/finish",
            {
                "summary": args.summary,
                "status": args.status,
                "branch": args.branch,
                "headless_status": args.headless_status,
                "headless_log": h_log,
            },
        )
        print(json.dumps(res, indent=2))
    elif args.cmd == "delete":
        print(json.dumps(_request_json(args.url, "DELETE", f"/api/tasks/{args.task_id}"), indent=2))


if __name__ == "__main__":
    main()

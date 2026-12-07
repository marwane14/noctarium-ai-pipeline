#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <godot_project_dir> [--enforce-branch] [--enforce-sandbox] [--with-smoke] [--script res://...] [--task-id <id>] [--no-telemetry]" >&2
  exit 2
fi

PROJECT_DIR="$(cd "$1" && pwd)"
shift

ENFORCE_BRANCH=0
ENFORCE_SANDBOX=0
WITH_SMOKE=0
TARGET_SCRIPT=""
TASK_ID=""
NO_TELEMETRY=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enforce-branch) ENFORCE_BRANCH=1; shift ;;
    --enforce-sandbox) ENFORCE_SANDBOX=1; shift ;;
    --with-smoke) WITH_SMOKE=1; shift ;;
    --script)
      TARGET_SCRIPT="${2:-}"
      shift 2
      ;;
    --task-id)
      TASK_ID="${2:-}"
      shift 2
      ;;
    --no-telemetry)
      NO_TELEMETRY=1
      shift
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

GODOT_BIN="${GODOT_BIN:-godot}"
MC_URL="${MISSION_CONTROL_URL:-http://192.168.10.11:8085}"
MC_TELEMETRY="${MISSION_CONTROL_TELEMETRY:-1}"
START_TS="$(date +%s)"
LOG_FILE="$(mktemp)"
trap 'rm -f "${LOG_FILE}"' EXIT

BRANCH="$(git -C "${PROJECT_DIR}" branch --show-current 2>/dev/null || true)"
PROJECT_NAME="$(basename "${PROJECT_DIR}")"

out_line() {
  printf '%s\n' "$1"
  printf '%s\n' "$1" >> "${LOG_FILE}"
}

err_line() {
  printf '%s\n' "$1" >&2
  printf '%s\n' "$1" >> "${LOG_FILE}"
}

send_telemetry() {
  local status_str="$1"
  if [[ ${NO_TELEMETRY} -eq 1 || "${MC_TELEMETRY}" == "0" || -z "${MC_URL}" ]]; then
    return 0
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    return 0
  fi
  local end_ts duration
  end_ts="$(date +%s)"
  duration="$((end_ts - START_TS))"
  MC_URL="${MC_URL}" \
  MC_TASK_ID="${TASK_ID}" \
  MC_STATUS="${status_str}" \
  MC_DURATION="${duration}" \
  MC_PROJECT_NAME="${PROJECT_NAME}" \
  MC_PROJECT_DIR="${PROJECT_DIR}" \
  MC_BRANCH="${BRANCH}" \
  MC_LOG_FILE="${LOG_FILE}" \
  python3 - <<'PY' >/dev/null 2>&1 || true
import json, os, urllib.request
from pathlib import Path

base = os.environ["MC_URL"].rstrip("/")
task_id = os.environ.get("MC_TASK_ID", "").strip()
status_str = os.environ["MC_STATUS"]
duration = float(os.environ.get("MC_DURATION", "0") or 0)
proj_name = os.environ.get("MC_PROJECT_NAME", "godot")
proj_dir = os.environ.get("MC_PROJECT_DIR", "")
branch = os.environ.get("MC_BRANCH", "")
log_path = os.environ.get("MC_LOG_FILE", "")
log_text = Path(log_path).read_text(encoding="utf-8", errors="replace") if log_path and Path(log_path).is_file() else ""

def post(path, payload):
    req = urllib.request.Request(
        f"{base}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=3) as resp:
        raw = resp.read().decode("utf-8")
        return json.loads(raw) if raw else {}

action = "end" if status_str == "PASS" else "error"
note = f"Godot {status_str}"

if task_id:
    post(f"/api/tasks/{task_id}/step", {
        "step": "headless_test",
        "action": action,
        "duration": duration,
        "note": note,
        "headless_status": status_str,
        "headless_log": log_text,
    })
else:
    title_branch = f" ({branch})" if branch else ""
    created = post("/api/tasks", {
        "title": f"Godot Check — {proj_name}{title_branch}",
        "task_type": "godot_check",
        "status": "running",
        "branch": branch,
        "meta": {"project_dir": proj_dir},
    })
    tid = created.get("id")
    if tid:
        post(f"/api/tasks/{tid}/step", {
            "step": "headless_test",
            "action": action,
            "duration": duration,
            "note": note,
        })
        post(f"/api/tasks/{tid}/finish", {
            "summary": f"Godot headless {status_str} ({duration:.0f}s)" + (f" sur {branch}" if branch else ""),
            "status": "done" if status_str == "PASS" else "error",
            "branch": branch,
            "headless_status": status_str,
            "headless_log": log_text,
        })
PY
}

finish_and_exit() {
  local rc="$1"
  local status_str="$2"
  out_line "GODOT_GUARDRAIL=${status_str}"
  send_telemetry "${status_str}"
  exit "${rc}"
}

if [[ ! -f "${PROJECT_DIR}/project.godot" ]]; then
  err_line "[FAIL] project.godot not found in ${PROJECT_DIR}"
  finish_and_exit 1 "FAIL"
fi

if ! command -v "${GODOT_BIN}" >/dev/null 2>&1; then
  err_line "[FAIL] Godot binary not found: ${GODOT_BIN}"
  finish_and_exit 1 "FAIL"
fi

out_line "[INFO] Godot version: $("${GODOT_BIN}" --version)"

if [[ ${ENFORCE_BRANCH} -eq 1 ]]; then
  if [[ -z "${BRANCH}" || "${BRANCH}" == "main" || "${BRANCH}" == "master" ]]; then
    err_line "[FAIL] Branch guardrail: current branch is '${BRANCH:-detached}'. Expected feat/*, fix/*, or sandbox/*."
    finish_and_exit 1 "FAIL"
  fi
  out_line "[PASS] Branch guardrail: ${BRANCH}"
fi

if [[ ${ENFORCE_SANDBOX} -eq 1 ]]; then
  BAD_PATHS="$(git -C "${PROJECT_DIR}" status --porcelain | awk '{print $NF}' | grep -vE '^(sandbox/|addons/)' || true)"
  if [[ -n "${BAD_PATHS}" ]]; then
    err_line "[FAIL] Sandbox isolation guardrail: changes outside sandbox/ or addons/:"
    err_line "${BAD_PATHS}"
    finish_and_exit 1 "FAIL"
  fi
  out_line "[PASS] Sandbox isolation guardrail: all changes confined to sandbox/ or addons/"
fi

if [[ -d "${PROJECT_DIR}/addons" ]]; then
  COUPLED="$(grep -rnE '\b(GameEvents|RunState|NetworkManager|AudioDirector|ProfileSaveManager|AchievementManager)\b' "${PROJECT_DIR}/addons" --include='*.gd' || true)"
  if [[ -n "${COUPLED}" ]]; then
    err_line "[FAIL] Addon independence guardrail: forbidden host-game singleton reference in addons/:"
    err_line "${COUPLED}"
    finish_and_exit 1 "FAIL"
  fi
  out_line "[PASS] Addon independence guardrail"
fi

check_gd_script() {
  local res_path="$1"
  local out
  local rc=0
  out="$("${GODOT_BIN}" --headless --path "${PROJECT_DIR}" --check-only --script "${res_path}" 2>&1)" || rc=$?
  if [[ ${rc} -ne 0 ]] || echo "${out}" | grep -qE '(ERROR:|SCRIPT ERROR:|Parse Error:)'; then
    err_line "[FAIL] Headless check failed for ${res_path}:"
    err_line "${out}"
    return 1
  fi
  out_line "[PASS] Headless check: ${res_path}"
}

if [[ -n "${TARGET_SCRIPT}" ]]; then
  if ! check_gd_script "${TARGET_SCRIPT}"; then
    finish_and_exit 1 "FAIL"
  fi
else
  FOUND_SCRIPTS=0
  for dir in sandbox addons; do
    if [[ -d "${PROJECT_DIR}/${dir}" ]]; then
      while IFS= read -r -d '' gd_file; do
        FOUND_SCRIPTS=1
        rel="${gd_file#${PROJECT_DIR}/}"
        if ! check_gd_script "res://${rel}"; then
          finish_and_exit 1 "FAIL"
        fi
      done < <(find "${PROJECT_DIR}/${dir}" -type f -name '*.gd' -print0 | sort -z)
    fi
  done
  if [[ ${FOUND_SCRIPTS} -eq 0 ]]; then
    out_line "[INFO] No .gd scripts found in sandbox/ or addons/."
  fi
fi

if [[ ${WITH_SMOKE} -eq 1 && -x "${PROJECT_DIR}/tools/smoke_test.sh" ]]; then
  if ! "${PROJECT_DIR}/tools/smoke_test.sh" >> "${LOG_FILE}" 2>&1; then
    err_line "[FAIL] Project smoke_test.sh failed"
    finish_and_exit 1 "FAIL"
  fi
  out_line "[PASS] Project smoke_test.sh"
fi

finish_and_exit 0 "PASS"

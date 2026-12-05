#!/usr/bin/env bash
set -euo pipefail

if [[ $# -lt 1 ]]; then
  echo "Usage: $0 <godot_project_dir> [--enforce-branch] [--enforce-sandbox] [--with-smoke] [--script res://...]" >&2
  exit 2
fi

PROJECT_DIR="$(cd "$1" && pwd)"
shift

ENFORCE_BRANCH=0
ENFORCE_SANDBOX=0
WITH_SMOKE=0
TARGET_SCRIPT=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enforce-branch) ENFORCE_BRANCH=1; shift ;;
    --enforce-sandbox) ENFORCE_SANDBOX=1; shift ;;
    --with-smoke) WITH_SMOKE=1; shift ;;
    --script)
      TARGET_SCRIPT="${2:-}"
      shift 2
      ;;
    *)
      echo "Unknown option: $1" >&2
      exit 2
      ;;
  esac
done

GODOT_BIN="${GODOT_BIN:-godot}"

if [[ ! -f "${PROJECT_DIR}/project.godot" ]]; then
  echo "[FAIL] project.godot not found in ${PROJECT_DIR}" >&2
  echo "GODOT_GUARDRAIL=FAIL"
  exit 1
fi

if ! command -v "${GODOT_BIN}" >/dev/null 2>&1; then
  echo "[FAIL] Godot binary not found: ${GODOT_BIN}" >&2
  echo "GODOT_GUARDRAIL=FAIL"
  exit 1
fi

echo "[INFO] Godot version: $("${GODOT_BIN}" --version)"

if [[ ${ENFORCE_BRANCH} -eq 1 ]]; then
  BRANCH="$(git -C "${PROJECT_DIR}" branch --show-current)"
  if [[ -z "${BRANCH}" || "${BRANCH}" == "main" || "${BRANCH}" == "master" ]]; then
    echo "[FAIL] Branch guardrail: current branch is '${BRANCH:-detached}'. Expected feat/*, fix/*, or sandbox/*." >&2
    echo "GODOT_GUARDRAIL=FAIL"
    exit 1
  fi
  echo "[PASS] Branch guardrail: ${BRANCH}"
fi

if [[ ${ENFORCE_SANDBOX} -eq 1 ]]; then
  BAD_PATHS="$(git -C "${PROJECT_DIR}" status --porcelain | awk '{print $NF}' | grep -vE '^(sandbox/|addons/)' || true)"
  if [[ -n "${BAD_PATHS}" ]]; then
    echo "[FAIL] Sandbox isolation guardrail: changes outside sandbox/ or addons/:" >&2
    echo "${BAD_PATHS}" >&2
    echo "GODOT_GUARDRAIL=FAIL"
    exit 1
  fi
  echo "[PASS] Sandbox isolation guardrail: all changes confined to sandbox/ or addons/"
fi

if [[ -d "${PROJECT_DIR}/addons" ]]; then
  COUPLED="$(grep -rnE '\b(GameEvents|RunState|NetworkManager|AudioDirector|ProfileSaveManager|AchievementManager)\b' "${PROJECT_DIR}/addons" --include='*.gd' || true)"
  if [[ -n "${COUPLED}" ]]; then
    echo "[FAIL] Addon independence guardrail: forbidden host-game singleton reference in addons/:" >&2
    echo "${COUPLED}" >&2
    echo "GODOT_GUARDRAIL=FAIL"
    exit 1
  fi
  echo "[PASS] Addon independence guardrail"
fi

check_gd_script() {
  local res_path="$1"
  local out
  local rc=0
  out="$("${GODOT_BIN}" --headless --path "${PROJECT_DIR}" --check-only --script "${res_path}" 2>&1)" || rc=$?
  if [[ ${rc} -ne 0 ]] || echo "${out}" | grep -qE '(ERROR:|SCRIPT ERROR:|Parse Error:)'; then
    echo "[FAIL] Headless check failed for ${res_path}:" >&2
    echo "${out}" >&2
    return 1
  fi
  echo "[PASS] Headless check: ${res_path}"
}

if [[ -n "${TARGET_SCRIPT}" ]]; then
  if ! check_gd_script "${TARGET_SCRIPT}"; then
    echo "GODOT_GUARDRAIL=FAIL"
    exit 1
  fi
else
  FOUND_SCRIPTS=0
  for dir in sandbox addons; do
    if [[ -d "${PROJECT_DIR}/${dir}" ]]; then
      while IFS= read -r -d '' gd_file; do
        FOUND_SCRIPTS=1
        rel="${gd_file#${PROJECT_DIR}/}"
        if ! check_gd_script "res://${rel}"; then
          echo "GODOT_GUARDRAIL=FAIL"
          exit 1
        fi
      done < <(find "${PROJECT_DIR}/${dir}" -type f -name '*.gd' -print0 | sort -z)
    fi
  done
  if [[ ${FOUND_SCRIPTS} -eq 0 ]]; then
    echo "[INFO] No .gd scripts found in sandbox/ or addons/."
  fi
fi

if [[ ${WITH_SMOKE} -eq 1 && -x "${PROJECT_DIR}/tools/smoke_test.sh" ]]; then
  if ! "${PROJECT_DIR}/tools/smoke_test.sh"; then
    echo "[FAIL] Project smoke_test.sh failed" >&2
    echo "GODOT_GUARDRAIL=FAIL"
    exit 1
  fi
  echo "[PASS] Project smoke_test.sh"
fi

echo "GODOT_GUARDRAIL=PASS"

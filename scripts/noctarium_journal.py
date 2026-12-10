"""Journal de bord du jeu Noctarium, côté PC GPU (utilisé par noctarium_observer.py).

Observe le dépôt du jeu sans jamais le modifier :
  - fichiers modifiés / créés / supprimés (git status + date réelle de chaque fichier) ;
  - lignes ajoutées par l'agent dans STATE.md (son compte rendu de fin de tâche) ;
  - commits Git ;
  - état global : jalon, santé déclarée, avancement par rapport au périmètre de la bible ;
  - tools/smoke_test.sh, lancé automatiquement quand l'agent a fini de travailler
    (aucun fichier modifié depuis JOURNAL_SMOKE_QUIET secondes, aucun Godot headless en cours).

100 % bibliothèque standard Python.
"""

import difflib
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

SMOKE_ENABLED = os.getenv("JOURNAL_SMOKE_ENABLED", "1") != "0"
SMOKE_QUIET = max(60, int(os.getenv("JOURNAL_SMOKE_QUIET", "300")))
SMOKE_TIMEOUT = max(60, int(os.getenv("JOURNAL_SMOKE_TIMEOUT", "1200")))
SMOKE_CMD = os.getenv("JOURNAL_SMOKE_CMD", "tools/smoke_test.sh")
COMMITS_BACKFILL = max(1, int(os.getenv("JOURNAL_COMMITS_BACKFILL", "30")))

IGNORED_PREFIXES = (".godot/", ".git/", "builds/", ".vscode/", ".import/")
IGNORED_SUFFIXES = (".import", ".uid", ".tmp", "~", ".swp", ".gitkeep")
TEXT_SUFFIXES = {
    ".gd", ".cs", ".tscn", ".tres", ".gdshader", ".gdshaderinc", ".json", ".md", ".py",
    ".sh", ".cfg", ".txt", ".godot", ".yml", ".yaml", ".toml", ".csv",
}


def categorize(path: str) -> str:
    p = path.lower()
    name = Path(p).name
    suffix = Path(p).suffix
    if p.startswith("tests/") or name.startswith("test_"):
        return "Tests"
    if p.startswith("tools/"):
        return "Outils"
    if suffix in (".glb", ".gltf", ".blend", ".fbx", ".obj"):
        return "Assets 3D"
    if suffix in (".png", ".jpg", ".jpeg", ".webp", ".exr", ".hdr", ".svg"):
        return "Textures"
    if suffix in (".ogg", ".wav", ".mp3", ".flac"):
        return "Audio"
    if suffix in (".gdshader", ".gdshaderinc") or p.startswith("shaders/"):
        return "Shaders"
    if suffix in (".tscn", ".scn"):
        return "Scènes"
    if suffix in (".gd", ".cs"):
        return "Code"
    if p.startswith("data/") or suffix in (".tres", ".res", ".json"):
        return "Données"
    if suffix == ".md":
        return "Docs"
    if p.startswith(".agents/") or name in ("project.godot", "export_presets.cfg", "default_bus_layout.tres") or suffix == ".cfg":
        return "Config"
    return "Autres"


def _ignored(path: str) -> bool:
    return path.startswith(IGNORED_PREFIXES) or path.endswith(IGNORED_SUFFIXES)


def _clean_md(text: str) -> str:
    return re.sub(r"[`*]", "", text).strip()


def parse_state_md(text: str) -> Dict[str, Any]:
    """Extrait le jalon, la santé déclarée, les bugs et le périmètre cible de STATE.md."""
    out: Dict[str, Any] = {}
    try:
        m = re.search(r"\*\*Jalon validé\*\*\s*:\s*\*\*(.+?)\*\*\s*(\((.+?)\))?\.?\s*$", text, re.M)
        if m:
            items = [_clean_md(x) for x in m.group(1).split(" + ") if x.strip()]
            out["jalon_items"] = items
            out["jalon_latest"] = items[-1] if items else ""
            if m.group(3):
                out["health"] = [_clean_md(x) for x in m.group(3).split(", ") if x.strip()]
    except re.error:
        pass

    bugs_section = re.search(r"^## 6\..*?$(.*?)(^## |\Z)", text, re.M | re.S)
    if bugs_section:
        bullets = [b.strip() for b in re.findall(r"^- (.+)$", bugs_section.group(1), re.M)]
        no_bug = any("aucun bug" in b.lower() for b in bullets)
        bugs = [_clean_md(b) for b in bullets if "point d'attention" not in b.lower() and "aucun bug" not in b.lower()]
        out["bugs"] = [] if no_bug and not bugs else bugs[:10]

    scope = re.search(r"\*\*Périmètre cible\*\*\s*:\s*(.+)$", text, re.M)
    if scope:
        line = scope.group(1)
        targets = {}
        for key, pat in (
            ("grimoires", r"(\d+)\s+grimoires"),
            ("pouvoirs", r"(\d+)\s+pouvoirs"),
            ("recettes", r"(\d+)\s+recettes"),
            ("succes", r"(\d+)\s+Succès"),
            ("fins", r"(\d+)\s+Fins"),
        ):
            mm = re.search(pat, line, re.I)
            if mm:
                targets[key] = int(mm.group(1))
        out["targets"] = targets
    return out


def _json_len(path: Path, key: str) -> Optional[int]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        val = data.get(key) if isinstance(data, dict) else data
        return len(val) if isinstance(val, (list, dict)) else None
    except Exception:
        return None


def compute_progress(root: Path, targets: Dict[str, int]) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    t_grim = targets.get("grimoires", 24)

    grim_data = len([p for p in (root / "data" / "grimoires").glob("*.tres") if "stub" not in p.name])
    grim_data += len(list((root / "data" / "sins").glob("*.tres")))
    items.append({"label": "Grimoires (données)", "done": grim_data, "target": t_grim})

    sides: Dict[str, set] = {}
    for p in (root / "assets" / "meshes" / "grimoires").glob("*.glb"):
        m = re.match(r"^(grim_t\d_[a-z0-9]+)_(closed|open)\.glb$", p.name)
        if m:
            sides.setdefault(m.group(1), set()).add(m.group(2))
    items.append({
        "label": "Grimoires (modèles 3D ouvert + fermé)",
        "done": sum(1 for s in sides.values() if s == {"closed", "open"}),
        "target": t_grim,
    })

    for label, rel, key, tkey in (
        ("Pouvoirs occultes", "data/puzzles/occult_powers.json", "powers", "pouvoirs"),
        ("Recettes d'alchimie", "data/recipes/alchemy_recipes.json", "recipes", "recettes"),
        ("Succès", "data/achievements/achievements_catalog.json", "achievements", "succes"),
    ):
        n = _json_len(root / rel, key)
        if n is not None:
            items.append({"label": label, "done": n, "target": targets.get(tkey)})
    return items


def code_stats(root: Path) -> Dict[str, int]:
    gd_files = 0
    gd_lines = 0
    for p in root.rglob("*.gd"):
        rel = p.relative_to(root).as_posix()
        if rel.startswith((".godot/", "addons/")):
            continue
        gd_files += 1
        try:
            with p.open("rb") as f:
                gd_lines += sum(1 for _ in f)
        except OSError:
            pass
    tests = len([p for p in (root / "tests").rglob("test_*.gd")]) if (root / "tests").is_dir() else 0
    return {"gd_files": gd_files, "gd_lines": gd_lines, "test_suites": tests}


class GameJournal:
    def __init__(
        self,
        root: Path,
        state: Dict[str, Any],
        save_state: Callable[[Dict[str, Any]], None],
        post: Callable[[str, Dict[str, Any]], Optional[Dict[str, Any]]],
        log: Callable[[str], None],
    ):
        self.root = root
        self.state = state
        self.save_state = save_state
        self.post = post
        self.log = log
        self.js: Dict[str, Any] = state.setdefault("journal", {})
        self.js.setdefault("files", {})
        self.js.setdefault("commits_seen", [])
        self.lock = threading.Lock()
        self.fingerprint = ""
        self.last_change_ts = 0.0
        self.smoke_running = False
        self._last_status_hash = ""
        self._last_status_post = 0.0

    # --- Git ---
    def _git(self, *args: str, timeout: float = 15.0) -> Optional[str]:
        try:
            res = subprocess.run(
                ["git", "-C", str(self.root), *args], capture_output=True, text=True, timeout=timeout
            )
            return res.stdout if res.returncode == 0 else None
        except Exception:
            return None

    def _porcelain(self) -> List[Tuple[str, str]]:
        out = self._git("status", "--porcelain=v1", "-z", "-uall")
        if out is None:
            return []
        entries: List[Tuple[str, str]] = []
        parts = out.split("\0")
        i = 0
        while i < len(parts):
            item = parts[i]
            i += 1
            if len(item) < 4:
                continue
            code, path = item[:2], item[3:]
            if code[0] in "RC":
                i += 1  # le chemin d'origine suit
            if not _ignored(path):
                entries.append((code.strip() or "M", path))
        return entries

    def _numstat(self) -> Dict[str, Tuple[Optional[int], Optional[int]]]:
        out = self._git("diff", "--numstat", "HEAD") or ""
        stats: Dict[str, Tuple[Optional[int], Optional[int]]] = {}
        for line in out.splitlines():
            bits = line.split("\t")
            if len(bits) == 3:
                a, d, path = bits
                stats[path] = (int(a) if a.isdigit() else None, int(d) if d.isdigit() else None)
        return stats

    def _send(self, events: List[Dict[str, Any]]) -> bool:
        for i in range(0, len(events), 200):
            if not self.post("/api/journal/events", {"events": events[i:i + 200]}):
                return False
        return True

    # --- Collecte ---
    def _collect_commits(self) -> List[Dict[str, Any]]:
        out = self._git("log", f"-n{COMMITS_BACKFILL}", "--format=%H%x1f%ct%x1f%an%x1f%s")
        if not out:
            return []
        seen = set(self.js["commits_seen"])
        events = []
        for line in reversed(out.strip().splitlines()):
            h, ts, author, subject = (line.split("\x1f", 3) + ["", "", "", ""])[:4]
            if not h or h in seen:
                continue
            numstat = self._git("show", "--numstat", "--format=", h) or ""
            adds = dels = files = 0
            cats: Dict[str, int] = {}
            for row in numstat.splitlines():
                bits = row.split("\t")
                if len(bits) != 3 or _ignored(bits[2]):
                    continue
                files += 1
                adds += int(bits[0]) if bits[0].isdigit() else 0
                dels += int(bits[1]) if bits[1].isdigit() else 0
                c = categorize(bits[2])
                cats[c] = cats.get(c, 0) + 1
            events.append({
                "key": f"commit:{h}",
                "kind": "commit",
                "ts": float(ts or time.time()),
                "data": {
                    "hash": h[:7], "subject": subject, "author": author,
                    "files": files, "adds": adds, "dels": dels, "categories": cats,
                },
            })
        return events

    def _collect_files(self, entries: List[Tuple[str, str]]) -> Tuple[List[Dict[str, Any]], float]:
        known: Dict[str, float] = self.js["files"]
        first_run = not self.js.get("initialized")
        numstat: Optional[Dict[str, Tuple[Optional[int], Optional[int]]]] = None
        events = []
        current: Dict[str, float] = {}
        latest = 0.0
        now = time.time()
        for code, path in entries:
            full = self.root / path
            deleted = "D" in code
            if deleted:
                prev = known.get(path)
                if prev is not None and prev < 0:  # suppression déjà signalée
                    current[path] = prev
                    continue
                mtime = now
                current[path] = -mtime
                if first_run:
                    continue  # date de suppression inconnue : on ne l'invente pas
            else:
                try:
                    st = full.stat()
                except OSError:
                    continue
                mtime = st.st_mtime
                current[path] = mtime
                if known.get(path) == mtime:
                    latest = max(latest, mtime)
                    continue
            latest = max(latest, mtime)
            if numstat is None:
                numstat = self._numstat()
            adds, dels = numstat.get(path, (None, None))
            status = "D" if deleted else ("A" if code in ("??", "A") else "M")
            if status == "A" and adds is None and full.suffix.lower() in TEXT_SUFFIXES:
                try:
                    if full.stat().st_size < 2_000_000:
                        with full.open("rb") as f:
                            adds = sum(1 for _ in f)
                except OSError:
                    pass
            events.append({
                "key": f"file:{path}:{int(mtime)}:{status}",
                "kind": "file",
                "ts": mtime,
                "data": {
                    "path": path, "status": status, "category": categorize(path),
                    "adds": adds, "dels": dels,
                },
            })
        self._pending_files = current
        return events, latest

    def _collect_note(self) -> List[Dict[str, Any]]:
        path = self.root / "STATE.md"
        try:
            mtime = path.stat().st_mtime
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return []
        if self.js.get("state_md_mtime") == mtime:
            return []
        prev = self.js.get("state_md_text")
        if prev is None:
            prev = self._git("show", "HEAD:STATE.md") or ""
        added: List[str] = []
        removed = 0
        for line in difflib.unified_diff(prev.splitlines(), text.splitlines(), lineterm="", n=0):
            if line.startswith("+++") or line.startswith("---") or line.startswith("@@"):
                continue
            if line.startswith("+") and line[1:].strip():
                added.append(line[1:].rstrip()[:700])
            elif line.startswith("-") and line[1:].strip():
                removed += 1
        self._pending_state = (mtime, text)
        if not added:
            return []
        return [{
            "key": f"note:{int(mtime)}",
            "kind": "note",
            "ts": mtime,
            "data": {"added": added[:60], "more": max(0, len(added) - 60), "removed": removed},
        }]

    def _build_status(self, entries: List[Tuple[str, str]]) -> Dict[str, Any]:
        text = ""
        try:
            text = (self.root / "STATE.md").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        parsed = parse_state_md(text)
        last = (self._git("log", "-1", "--format=%h%x1f%ct%x1f%s") or "").strip().split("\x1f")
        try:
            progress = compute_progress(self.root, parsed.get("targets", {}))
        except Exception:
            progress = []
        return {
            "game": self.root.name,
            "jalon_latest": parsed.get("jalon_latest", ""),
            "jalon_items": parsed.get("jalon_items", []),
            "health": parsed.get("health", []),
            "bugs": parsed.get("bugs"),
            "progress": progress,
            "code": code_stats(self.root),
            "repo": {
                "branch": (self._git("branch", "--show-current") or "").strip(),
                "last_commit": {
                    "hash": last[0] if len(last) > 0 else "",
                    "ts": float(last[1]) if len(last) > 1 and last[1] else 0,
                    "subject": last[2] if len(last) > 2 else "",
                },
                "uncommitted": len(entries),
            },
            "smoke_running": self.smoke_running,
            "smoke_quiet_s": SMOKE_QUIET,
        }

    def push_status(self, force: bool = False) -> None:
        status = self._build_status(self._porcelain())
        digest = hashlib.sha1(json.dumps(status, sort_keys=True).encode()).hexdigest()
        if force or digest != self._last_status_hash or time.time() - self._last_status_post > 600:
            if self.post("/api/journal/status", {"status": status}):
                self._last_status_hash = digest
                self._last_status_post = time.time()

    def tick(self) -> None:
        with self.lock:
            self._pending_files: Dict[str, float] = {}
            self._pending_state: Optional[Tuple[float, str]] = None
            entries = self._porcelain()
            commits = self._collect_commits()
            files, latest = self._collect_files(entries)
            notes = self._collect_note()
            events = commits + files + notes
            if events and not self._send(events):
                return  # Mission Control injoignable : on réessaiera au prochain tour
            if events:
                self.log(f"Journal: {len(files)} fichier(s), {len(notes)} note(s), {len(commits)} commit(s)")
            self.js["commits_seen"] = (self.js["commits_seen"] + [e["key"][7:] for e in commits])[-300:]
            self.js["files"] = self._pending_files
            self.js["initialized"] = True
            if self._pending_state:
                self.js["state_md_mtime"], self.js["state_md_text"] = self._pending_state
            self.save_state(self.state)

            head = (self._git("rev-parse", "HEAD") or "").strip()
            fp_src = head + "|" + "|".join(f"{p}:{m}" for p, m in sorted(self._pending_files.items()))
            self.fingerprint = hashlib.sha1(fp_src.encode()).hexdigest()
            try:
                state_mtime = (self.root / "STATE.md").stat().st_mtime
            except OSError:
                state_mtime = 0.0
            self.last_change_ts = max(latest, state_mtime)
        self.push_status()

    # --- Smoke test ---
    def _godot_busy(self) -> bool:
        try:
            out = subprocess.run(["pgrep", "-af", "godot|smoke_test"], capture_output=True, text=True, timeout=3).stdout
        except Exception:
            return False
        for line in out.splitlines():
            if "smoke_test" in line or "--headless" in line:
                return True
        return False

    def maybe_run_smoke(self) -> None:
        if not SMOKE_ENABLED or not self.fingerprint:
            return
        if self.js.get("smoke_fp") == self.fingerprint:
            return
        if time.time() - self.last_change_ts < SMOKE_QUIET or self._godot_busy():
            return
        fp = self.fingerprint
        cmd = self.root / SMOKE_CMD
        if not cmd.is_file():
            return
        self.smoke_running = True
        self.push_status(force=True)
        self.log("Journal: smoke test lancé")
        t0 = time.time()
        try:
            res = subprocess.run(
                ["nice", "-n", "10", str(cmd)], cwd=str(self.root),
                capture_output=True, text=True, timeout=SMOKE_TIMEOUT,
            )
            output = (res.stdout or "") + "\n" + (res.stderr or "")
            code = res.returncode
        except subprocess.TimeoutExpired as exc:
            output = f"{exc.stdout or ''}\nTimeout après {SMOKE_TIMEOUT}s"
            code = -1
        except OSError as exc:
            output, code = str(exc), -1
        duration = round(time.time() - t0)
        lines = output.splitlines()
        passed = sum(1 for l in lines if l.startswith("[PASS]"))
        fails = [l[7:].strip() for l in lines if l.startswith("[FAIL]")]
        skipped = sum(1 for l in lines if l.startswith("[SKIP]"))
        suites = None
        for l in lines:
            m = re.search(r"(\d+) suite\(s\)", l)
            if m and l.startswith("[PASS]"):
                suites = int(m.group(1))
        ok = code == 0 and not fails
        data = {
            "ok": ok, "exit_code": code, "passed": passed, "failed": len(fails), "skipped": skipped,
            "suites": suites, "duration_s": duration, "fails": fails[:20],
            "tail": "" if ok else "\n".join(lines[-60:]),
            "fingerprint": fp[:12],
        }
        now = time.time()
        self.smoke_running = False
        if self._send([{"key": f"smoke:{fp[:16]}:{int(now)}", "kind": "smoke", "ts": now, "data": data}]):
            with self.lock:
                self.js["smoke_fp"] = fp
                self.save_state(self.state)
        self.log(f"Journal: smoke test {'OK' if ok else 'KO'} ({passed} PASS, {len(fails)} FAIL, {duration}s)")
        self.push_status(force=True)


def run_journal_loops(journal: GameJournal, interval: int, log: Callable[[str], None]) -> None:
    def files_loop():
        while True:
            try:
                journal.tick()
            except Exception as exc:
                log(f"Journal loop warning: {exc}")
            time.sleep(interval)

    def smoke_loop():
        time.sleep(interval * 2)
        while True:
            try:
                journal.maybe_run_smoke()
            except Exception as exc:
                journal.smoke_running = False
                log(f"Journal smoke warning: {exc}")
            time.sleep(30)

    threading.Thread(target=files_loop, name="obs-journal", daemon=True).start()
    threading.Thread(target=smoke_loop, name="obs-journal-smoke", daemon=True).start()

# Noctarium AI Pipeline — Mission Control & 3D Asset Orchestration

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-WebSockets-009688?logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Model_Context_Protocol-6366F1)
![ComfyUI](https://img.shields.io/badge/ComfyUI-Hunyuan3D_2.1_ROCm-EE4C2C)
![Godot](https://img.shields.io/badge/Godot-4.7_Headless-478CBF?logo=godotengine&logoColor=white)
![n8n](https://img.shields.io/badge/n8n-Alerts_SMTP-EA4B71?logo=n8n&logoColor=white)

Pipeline d'orchestration et de **télémétrie temps réel** qui observe automatiquement la création d'assets 3D (`.glb`), de scènes Godot (`res://sandbox/`) et les vérifications headless (`godot_check.sh`), sans jamais interférer avec le workflow de l'agent.

![Noctarium Mission Control — Comparateur 2D → 3D & Human-in-the-Loop](docs/mission-control.jpg)

![Noctarium — Journal de bord (sessions de travail de l'agent, avancement, smoke test)](docs/journal.jpg)

![Noctarium — Galerie des assets du jeu (rendus Blender automatiques, versions et alertes de budget)](docs/gallery.jpg)

---

## Architecture distribuée

L'infrastructure sépare le **plan de contrôle** (auto-hébergé sur un HomeLab Docker) du **plan d'exécution** (PC fixe Linux équipé d'un GPU AMD ROCm).

```mermaid
flowchart LR
  subgraph HomeLab["🏠 HomeLab (Docker Compose)"]
    MissionControl["Mission Control<br/>FastAPI + SQLite + WS (:8085)"]
    n8n["n8n<br/>Webhook → Email SMTP (:5678)"]
  end

  subgraph PCGPU["💻 PC GPU (Linux + AMD ROCm)"]
    Agent["Agent IA + Skills"]
    MCPComfyUI["Serveur MCP ComfyUI<br/>(Hunyuan3D 2.1)"]
    Godot["Godot 4.7<br/>Headless + Sandbox"]
  end

  Agent -->|"Flux sortant uniquement (HTTP)"| MissionControl
  Agent <-->|"MCP stdio"| MCPComfyUI
  Agent <-->|"feat/* + --check-only"| Godot
  MissionControl -->|"Webhook fin de tâche"| n8n
```

---

## Flux observé automatiquement

1. **Observateur local (`scripts/noctarium_observer.py` + `noctarium-observer.service`)** : daemon passif qui envoie le heartbeat PC GPU/ComfyUI, écoute le WebSocket ComfyUI (`:8188`) en temps réel et surveille les exports `.glb` Blender/Godot dans `~/noctarium/`.
2. **Génération 2D → 3D (`comfyui_3d`)** : chaque appel à `generate_3d_asset` crée automatiquement une entrée dans Mission Control, uploade l'image 2D source, suit l'exécution **Hunyuan3D 2.1 (Shape + Paint)** et synchronise le `.glb`.
3. **Garde-fous Headless (`headless_test`)** : `scripts/godot_check.sh` remonte automatiquement le statut `PASS`/`FAIL` et les logs `godot --headless --check-only` (100% non-bloquant si Mission Control est coupé).
4. **Galerie des assets (`/gallery`)** : à chaque `.glb` ajouté ou modifié dans le jeu (`assets/meshes/`, `sandbox/`), l'observer lance `scripts/render_glb.py` dans Blender en arrière-plan (4 vues + stats : triangles, textures, dimensions, pivot) et publie une nouvelle version. La galerie affiche toutes les versions avec comparaison avant / après, une planche par catégorie pour juger la cohérence de style, et des alertes de budget reprises de `assets/AGENTS.md` du jeu (triangles, textures, poids du fichier ; surchargeables via `GALLERY_BUDGETS_JSON`). Variables de l'observer : `GALLERY_ENABLED`, `GALLERY_INTERVAL`, `GALLERY_RENDER_SIZE`, `GALLERY_UPLOAD_GLB`, `BLENDER_BIN`.
5. **Journal de bord (`/journal`)** : `scripts/noctarium_journal.py` (lancé par l'observer) suit le dépôt du jeu sans jamais le modifier : fichiers modifiés avec leur date réelle, lignes ajoutées par l'agent dans `STATE.md` (son compte rendu), commits Git. Mission Control les regroupe en **sessions de travail** (catégories, rendus des assets touchés, compte rendu, fichiers). Le journal affiche aussi l'état du jeu (dernière étape validée, avancement par rapport au périmètre de la bible, statistiques de code) et lance `tools/smoke_test.sh` du jeu quand l'agent a fini de travailler (aucune modification depuis 5 min, aucun Godot headless en cours). Variables : `JOURNAL_ENABLED`, `JOURNAL_INTERVAL`, `JOURNAL_SMOKE_ENABLED`, `JOURNAL_SMOKE_QUIET`, `JOURNAL_SMOKE_TIMEOUT`, `JOURNAL_SMOKE_CMD` (observer) et `JOURNAL_SESSION_GAP_MIN`, `STALE_TASK_MINUTES` (Mission Control : les tâches « en cours » sans nouvelles depuis 30 min passent en « interrompu »).
6. **Comparateur & Alertes** : visualisation côte à côte `2D → 3D` (`<model-viewer>`) dans Mission Control et notification Email optionnelle via **n8n**.

---

## Choix techniques & Garde-fous

- **Flux sortant uniquement** : aucun port ouvert sur le PC GPU ; l'agent interroge le HomeLab via `scripts/mc_client.py` (stdlib Python, zéro dépendance).
- **Isolation stricte** : interdiction d'écrire sur `main`, zone tampon `res://sandbox/` et plugins `res://addons/` sans couplage aux singletons du jeu hôte (voir [docs/GUARDRAILS.md](docs/GUARDRAILS.md)).
- **MCP Stdio (`mcp>=2`)** : `mcp-comfyui/server.py` gère `ensure_comfyui_running()`, l'upload d'image, le polling `/history` et l'envoi automatique vers Mission Control.
- **Dashboard temps réel** : FastAPI + WebSockets + `<model-viewer>` 3D + heartbeat PC GPU + Kill Switch global.

---

## Arborescence

```text
noctarium-ai-pipeline/
├── docker-compose.yml                # Stack HomeLab : Mission Control (:8085) + n8n (:5678)
├── .env.example                      # Variables d'environnement (webhook n8n, URLs)
├── mission-control/
│   ├── Dockerfile
│   ├── requirements.txt
│   └── app/
│       ├── main.py                   # API REST, WebSockets, SQLite, upload 2D/GLB & review
│       ├── index.html                # Dashboard v2, comparateur 2D→3D & optimiseur de prompts
│       ├── gallery.py / gallery.html # Galerie des assets du jeu (/gallery)
│       └── journal.py / journal.html # Journal de bord du jeu (/journal)
├── mcp-comfyui/
│   ├── server.py                     # Serveur MCP (check_comfyui_status, generate_3d_asset)
│   ├── mcp_config.example.json       # Exemple de configuration Antigravity
│   └── workflows/
│       └── hunyuan3d_api.json        # Workflow API ComfyUI Hunyuan3D 2.1 (Shape + Paint ROCm)
├── scripts/
│   ├── mc_client.py                  # Client CLI Mission Control (heartbeat, next, step, finish)
│   ├── noctarium_observer.py         # Observer passif (ComfyUI, .glb, galerie, journal)
│   ├── noctarium_journal.py          # Journal de bord : fichiers, STATE.md, commits, smoke test
│   ├── render_glb.py                 # Rendus Blender + stats d'un .glb pour la galerie
│   └── godot_check.sh                # Garde-fous Git + Godot --headless --check-only
├── skills/
│   └── noctarium-pipeline-runner/    # Skill d'orchestration bout en bout pour l'agent
├── n8n/
│   ├── noctarium_alerts_workflow.json# Workflow Webhook → Format HTML → Email SMTP
│   └── README.md
└── docs/
    └── GUARDRAILS.md                 # Documentation de l'architecture de sécurité
```

---

## Démarrage rapide

### 1. HomeLab (Mission Control + n8n)
```bash
git clone https://github.com/marwane14/noctarium-ai-pipeline.git
cd noctarium-ai-pipeline
cp .env.example .env
docker compose up -d --build
```
- **Mission Control** : `http://<ip-homelab>:8085`
- **n8n** : `http://<ip-homelab>:5678` (importer `n8n/noctarium_alerts_workflow.json` — voir [n8n/README.md](n8n/README.md))

### 2. PC GPU (Serveur MCP ComfyUI)
```bash
cd mcp-comfyui
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
```
Enregistrer `mcp_config.example.json` dans votre client MCP, puis piloter le pipeline avec `scripts/mc_client.py` et le skill `noctarium-pipeline-runner`.

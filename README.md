# Noctarium AI Pipeline — Mission Control & 3D Asset Orchestration

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-WebSockets-009688?logo=fastapi&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?logo=docker&logoColor=white)
![MCP](https://img.shields.io/badge/MCP-Model_Context_Protocol-6366F1)
![ComfyUI](https://img.shields.io/badge/ComfyUI-Hunyuan3D_2.1_ROCm-EE4C2C)
![Godot](https://img.shields.io/badge/Godot-4.7_Headless-478CBF?logo=godotengine&logoColor=white)
![n8n](https://img.shields.io/badge/n8n-Alerts_SMTP-EA4B71?logo=n8n&logoColor=white)

Pipeline d'orchestration distribué **Human-in-the-Loop** qui automatise la création d'assets 3D (`.glb`), de scènes Godot (`res://sandbox/`) et de plugins réutilisables (`res://addons/`), tout en gardant un contrôle humain strict et sans jamais exposer le projet principal à une dérive architecturale.

![Noctarium Mission Control — Comparateur 2D → 3D & Human-in-the-Loop](docs/mission-control.jpg)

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

## Workflow en 6 étapes

1. **Planification & Branche (`plan`)** : l'agent pioche la tâche, crée une branche dédiée `feat/<tache>` et publie son plan dans Mission Control.
2. **Image 2D (`image_2d`)** : génération 2D guidée par l'optimiseur de prompts (avec **linter anti-pièges Hunyuan3D** en temps réel) et upload vers Mission Control.
3. **Conversion 3D (`comfyui_3d`)** : appel du serveur MCP `noctarium-comfyui` qui démarre ComfyUI ROCm à la demande, exécute **Hunyuan3D 2.1 (Shape + Paint)** et synchronise le `.glb`.
4. **Scène / Plugin Godot (`godot_code`)** : intégration typée Godot 4.7 dans `res://sandbox/` ou plugin autonome dans `res://addons/`.
5. **Garde-fous Headless (`headless_test`)** : exécution de `scripts/godot_check.sh` (`--enforce-branch`, isolation, `godot --headless --check-only`).
6. **Review Humaine & Alerte (`review`)** : notification Email via **n8n**, comparaison `2D → 3D` dans Mission Control, puis décision humaine (**Approuver** ou **Demander une retouche** avec feedback).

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
│       └── index.html                # Dashboard v2, comparateur 2D→3D & optimiseur de prompts
├── mcp-comfyui/
│   ├── server.py                     # Serveur MCP (check_comfyui_status, generate_3d_asset)
│   ├── mcp_config.example.json       # Exemple de configuration Antigravity
│   └── workflows/
│       └── hunyuan3d_api.json        # Workflow API ComfyUI Hunyuan3D 2.1 (Shape + Paint ROCm)
├── scripts/
│   ├── mc_client.py                  # Client CLI Mission Control (heartbeat, next, step, finish)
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

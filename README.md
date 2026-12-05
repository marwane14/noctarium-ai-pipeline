# Noctarium AI Pipeline — Mission Control & 3D Asset Orchestration

Pipeline d'orchestration distribué pour automatiser la création d'assets 3D, de scènes et de scripts GDScript dans **Godot Engine**, tout en gardant un contrôle humain strict (Human-in-the-Loop).

> **Objectif :** Transformer un workflow d'agent IA en une véritable chaîne de production observable, sécurisée et isolée par Git — sans jamais exposer le projet principal à la dérive architecturale.

---

## Architecture distribuée

L'infrastructure sépare le **plan de contrôle** (auto-hébergé sur un HomeLab) du **plan d'exécution** (PC fixe équipé du GPU local).

```mermaid
---
config:
  theme: mc
---
flowchart LR
 subgraph HomeLab["🏠 HomeLab"]
        MissionControl["Mission Control"]
        n8n["n8n"]
  end
 subgraph PCGPU["💻 PC GPU"]
        Agent["Agent"]
        MCPComfyUI["MCP ComfyUI"]
        Godot["Godot"]
  end
    MissionControl <--> n8n
    Agent <--> Godot
    HomeLab <--> PCGPU
    Agent <--> MCPComfyUI

     MissionControl:::component
     n8n:::component
     Agent:::component
     MCPComfyUI:::component
     Godot:::component
     HomeLab:::homeLab
     PCGPU:::pcGpu
    classDef homeLab stroke:#818cf8,fill:#eef2ff
    classDef pcGpu stroke:#2dd4bf,fill:#f0fdfa
    classDef component stroke:#a78bfa,fill:#f5f3ff
```

---

## Démarrage rapide — Mission Control

```bash
git clone https://github.com/marwane14/noctarium-ai-pipeline.git
cd noctarium-ai-pipeline
cp .env.example .env  # optionnel (webhook n8n)
docker compose up -d --build
```

Le tableau de bord est ensuite accessible sur `http://<ip-homelab>:8085`.


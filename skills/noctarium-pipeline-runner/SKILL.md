---
name: noctarium-pipeline-runner
description: >-
  Orchestre de bout en bout une tâche piochée depuis Mission Control
  (heartbeat PC GPU, branche feat/*, génération 2D, conversion 3D Hunyuan3D via MCP ComfyUI,
  scène/plugin Godot dans sandbox/ ou addons/, garde-fous headless et soumission en review humaine).
---

# Pipeline Runner — Mission Control

Ce skill connecte l'agent local (PC GPU) au tableau de bord **Mission Control** (`$MISSION_CONTROL_URL`).

## Variables & Outils
- Client Mission Control : `$PIPELINE_DIR/scripts/mc_client.py`
- Garde-fous Godot : `$PIPELINE_DIR/scripts/godot_check.sh`
- Projet Godot cible : `$GODOT_PROJECT_DIR`
- Serveur MCP 3D : `noctarium-comfyui` (`generate_3d_asset`, `check_comfyui_status`)

## Procédure obligatoire en 6 étapes

### Étape 0 — Pioche & Heartbeat
1. Envoyer un heartbeat : `python3 "$PIPELINE_DIR/scripts/mc_client.py" heartbeat --status busy`
2. Piocher la prochaine tâche : `python3 "$PIPELINE_DIR/scripts/mc_client.py" next`
3. Si `task` est `null` (file vide ou pause), repasser en `--status idle` et s'arrêter.
4. Lire `task.id`, `task.task_type`, `task.prompt`, `task.revision` et `task.review_feedback`.

### Étape 1 — Planification & Branche Git (`plan`)
1. `mc_client.py step <id> plan start`
2. Vérifier `git -C "$GODOT_PROJECT_DIR" status -s` (ne jamais écraser du travail non commité sur `main`) et basculer sur `feat/<slug>`.
3. Envoyer le plan et la branche : `mc_client.py plan <id> --branch "feat/<slug>" --plan "..."`
4. `mc_client.py step <id> plan end`

### Étape 2 — Image 2D (`image_2d`) *(sauf `godot_plugin`)*
1. `mc_client.py step <id> image_2d start`
2. Générer l'image 2D conforme au cahier des charges (et intégrer `task.review_feedback` si `revision > 1`).
3. Uploader l'image : `mc_client.py upload-image <id> /chemin/vers/image.png`
4. `mc_client.py step <id> image_2d end`

### Étape 3 — 3D ComfyUI (`comfyui_3d`) *(sauf `godot_plugin` et `illustration_2d`)*
1. `mc_client.py step <id> comfyui_3d start`
2. Appeler l'outil MCP `noctarium-comfyui / generate_3d_asset` avec `output_dir="$GODOT_PROJECT_DIR/sandbox/<slug>"` et `task_id=<id>`.
3. `mc_client.py step <id> comfyui_3d end`

### Étape 4 — Scène / Code Godot (`godot_code`) *(sauf `asset_3d_only` et `illustration_2d`)*
1. `mc_client.py step <id> godot_code start`
2. Créer les scènes/scripts typés Godot 4 dans `res://sandbox/<slug>/` ou `res://addons/<slug>/` (zéro couplage aux singletons du jeu hôte).
3. `mc_client.py step <id> godot_code end`

### Étape 5 — Garde-fous & Test Headless (`headless_test`) *(sauf `asset_3d_only` et `illustration_2d`)*
1. `mc_client.py step <id> headless_test start`
2. Exécuter `"$PIPELINE_DIR/scripts/godot_check.sh" "$GODOT_PROJECT_DIR" --enforce-branch > /tmp/mc_headless_<id>.log 2>&1`
3. Si échec persistant après 1 tentative de correction : marquer `headless_test error`, `finish --status error --headless-status FAIL`, repasser `idle` et stopper.
4. Sinon : `mc_client.py step <id> headless_test end`

### Étape 6 — Clôture Human-in-the-Loop (`review`)
1. `mc_client.py finish <id> --summary "<résumé en 1 phrase>" --status review --headless-status PASS --headless-log-file /tmp/mc_headless_<id>.log`
2. `mc_client.py heartbeat --status idle`
3. **Ne jamais merger dans `main`** : rendre la main à l'humain pour validation dans Mission Control.

---
name: noctarium-pipeline-runner
description: >-
  Orchestre de bout en bout une tâche Noctarium avec télémétrie passive vers
  Mission Control (branche feat/*, génération 2D, conversion 3D Hunyuan3D via MCP ComfyUI,
  scène/plugin Godot dans sandbox/ ou addons/, et garde-fous headless).
---

# Pipeline Runner — Noctarium (Mode Observateur)

Mission Control (`http://192.168.10.11:8085`) fonctionne en **observateur temps réel passif** : il suit automatiquement l'activité du PC GPU sans jamais imposer de prompt ni bloquer le flux.

## Chemins & Outils
- Client Mission Control (optionnel pour runs multi-étapes) : `/home/marwane/Documents/noctarium-ai-pipeline/scripts/mc_client.py`
- Garde-fous Godot : `/home/marwane/Documents/noctarium-ai-pipeline/scripts/godot_check.sh`
- Projet Godot cible : `/home/marwane/noctarium`
- Serveur MCP 3D : `noctarium-comfyui` (`generate_3d_asset`, `check_comfyui_status`)

## Télémétrie automatique
- `noctarium-comfyui` envoie automatiquement le heartbeat PC GPU/ComfyUI et crée/met à jour le flux dans Mission Control à chaque appel à `generate_3d_asset` (image 2D, progression, `.glb`, durée, branche).
- `godot_check.sh` remonte automatiquement le résultat `PASS`/`FAIL` et les logs headless vers Mission Control (non-bloquant si le serveur est injoignable).

## Procédure pour un run multi-étapes complet (optionnel)
1. **Démarrer le suivi** (si vous voulez regrouper plusieurs étapes sous un même ID) :
   ```bash
   python3 /home/marwane/Documents/noctarium-ai-pipeline/scripts/mc_client.py start --title "<titre>" --type asset_3d_scene --branch "feat/<slug>"
   ```
2. **Branche Git** : vérifier `git -C /home/marwane/noctarium status -s` et travailler sur `feat/<slug>` (ne jamais écraser `main`).
3. **Image 2D** : appliquer `noctarium-prompt-engineer-2d3d` puis générer l'image.
4. **3D ComfyUI** : appeler `noctarium-comfyui / generate_3d_asset` (passer `task_id` si un run a été ouvert à l'étape 1, sinon un flux est créé automatiquement).
5. **Scène / Code Godot** : créer les scènes/scripts strictement typés Godot 4.7 (`untyped_declaration=2`) dans `res://sandbox/<slug>/` ou `res://addons/<slug>/` (zéro couplage aux autoloads du jeu hôte).
6. **Garde-fous Headless** :
   ```bash
   /home/marwane/Documents/noctarium-ai-pipeline/scripts/godot_check.sh /home/marwane/noctarium --enforce-branch [--task-id <id>]
   ```
7. **Clôture** (si un run a été ouvert à l'étape 1) :
   ```bash
   python3 /home/marwane/Documents/noctarium-ai-pipeline/scripts/mc_client.py finish <id> --summary "<résumé en 1 phrase>" --status done --headless-status PASS
   ```
   Ne jamais merger dans `main` sans validation de l'utilisateur.

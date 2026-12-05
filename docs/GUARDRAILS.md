# Garde-fous Git & Godot (Human-in-the-Loop)

Pour éviter toute dérive architecturale ou régression sur le jeu principal, l'agent IA opère derrière 4 garde-fous techniques :

1. **Isolation par branche (`--enforce-branch`)** : aucune modification directe sur `main` ou `master`. Chaque tâche s'exécute sur une branche dédiée (`feat/<tache>` ou `sandbox/<tache>`).
2. **Zone tampon (`res://sandbox/`) vs Plugins autonomes (`res://addons/`)** :
   - `res://sandbox/` reçoit les `.glb`, scènes de test et prototypes générés par l'IA avant validation humaine.
   - `res://addons/` héberge des plugins Godot réutilisables, sans aucun couplage aux singletons du jeu hôte.
3. **Validation statique headless (`godot --headless --check-only`)** : chaque script GDScript généré est parsé et vérifié en mode headless avec typage strict avant d'être proposé en review.
4. **Validation humaine (Mission Control)** : les résultats (`headless_status` / `headless_log`) sont remontés dans Mission Control v2 pour approbation (`Approuver` / `Demander une retouche`) avant tout merge.

## Utilisation

```bash
# Vérification standard des scripts dans sandbox/ et addons/
./scripts/godot_check.sh /chemin/vers/projet-godot

# Vérification stricte (branche feat/* + isolation sandbox/addons + smoke test)
./scripts/godot_check.sh /chemin/vers/projet-godot --enforce-branch --enforce-sandbox --with-smoke
```

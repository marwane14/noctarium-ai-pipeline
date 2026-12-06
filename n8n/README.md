# Alertes n8n (Webhook → Email SMTP)

Le service `n8n` tourne directement dans le `docker-compose.yml` du HomeLab (`http://192.168.10.11:5678`) et communique avec `mission-control` via le réseau Docker interne (`http://n8n:5678/webhook/noctarium-task-finished`).

## Mise en route (3 étapes)

1. **Ouvrir n8n** sur `http://192.168.10.11:5678` et créer le compte admin local au premier lancement.
2. **Importer le workflow** :
   - Menu **Workflows → Add Workflow → Import from File**
   - Sélectionner `n8n/noctarium_alerts_workflow.json`.
3. **Configurer l'envoi Email (SMTP)** :
   - Ouvrir le nœud **Send Email (SMTP)**.
   - Ajouter un credential **SMTP** (ex. Gmail avec mot de passe d'application : `smtp.gmail.com`, port `465`, `SSL/TLS` activé).
   - Renseigner `From Email` et `To Email`.
   - **Activer** le workflow (interrupteur **Active** en haut à droite).

## Tester l'alerte en direct

```bash
curl -X POST http://192.168.10.11:8085/api/system/test-webhook
```

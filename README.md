# agendint-mcp

Serveur MCP Python (géré avec [`uv`](https://docs.astral.sh/uv/)) pour consulter intelligemment l'emploi du temps **SI-Écoles** (IMT-BS / Télécom SudParis) via [`agendint`](https://github.com/INT-Scripts/int-libraries/tree/main/packages/agendint).

Conçu spécialement pour un portail fragile :
- **Anti-spam strict** : *token-bucket* global + sémaphore de concurrence appliqués à **toutes** les requêtes HTTP (SI-Écoles **et** CAS/Shibboleth). Par défaut : **2 req/s max**, burst de 2, concurrence 1.
- **Résilience aux pannes et changements de réseau** : détection des sessions expirées/redirections/pages d'erreur/`OPErreur`/`MajDet` manquant, reset du pool HTTP en cas de coupure Wi-Fi/4G/VPN, retries avec backoff exponentiel + jitter, et *circuit breaker* (3 échecs consécutifs → pause de 30 s).
- **Sécurité compte CAS** : les erreurs d'identifiants ne sont **jamais** retentées automatiquement pour éviter de bloquer votre compte.
- **Cache persistant avec secours hors-ligne (*stale-on-error*)** : si SI-Écoles est down, les outils retournent la dernière version en cache avec un avertissement clair.

---

## Installation

```bash
uv sync
```

> Les paquets `agendint` et `casint` sont récupérés automatiquement depuis le dépôt privé `INT-Scripts/int-libraries` via vos identifiants Git / GitHub.

## Configuration (`.env`)

Copiez `.env.example` vers `.env` (déjà ignoré par `.gitignore`) et remplissez vos identifiants CAS :

```env
CAS_USERNAME=votre_login
CAS_PASSWORD=votre_mot_de_passe
```

> ⚠️ **Ne commitez jamais `.env` !** Le fichier est déjà listé dans `.gitignore`. Les alias `LOGIN` et `PASSWORD` sont également supportés.

Variables optionnelles (valeurs bornées en interne pour protéger SI-Écoles) :

| Variable | Défaut | Bornes | Rôle |
| --- | --- | --- | --- |
| `AGENDINT_CALENDAR_ID` | *(auto)* | — | ID d'agenda par défaut (ex: `USR12345`) |
| `AGENDINT_MAX_RPS` | `2.0` | `0.2 – 5.0` | Débit maximal (requêtes / seconde) |
| `AGENDINT_RATE_BURST` | `2` | `1 – 3` | Rafale maximale autorisée |
| `AGENDINT_MAX_CONCURRENCY` | `1` | `1 – 2` | Requêtes HTTP simultanées max |
| `AGENDINT_TIMEOUT` | `25` | `5 – 120` | Timeout HTTP (secondes) |
| `AGENDINT_MAX_RETRIES` | `3` | `1 – 5` | Tentatives max sur erreur réseau/5xx |
| `AGENDINT_CACHE_TTL` | `900` | `0 – 86400` | Durée de fraîcheur du cache EDT (s) |
| `AGENDINT_CACHE_DIR` | `.cache` | — | Dossier du cache JSON persistant |
| `AGENDINT_MAX_HYDRATE` | `20` | `1 – 50` | Plafond d'événements hydratés par appel |

## Intégration dans un client MCP

Exemple de configuration JSON (Antigravity, Claude Desktop, Cursor, etc.) :

```json
{
  "mcpServers": {
    "agendint": {
      "command": "uv",
      "args": [
        "--directory",
        "/chemin/vers/agendintMCP",
        "run",
        "agendint-mcp"
      ]
    }
  }
}
```

## Outils exposés (9 outils)

| Outil | Description |
| --- | --- |
| `get_my_schedule` | EDT sur une période (`today`, `tomorrow`, `this_week`, `next_week`, `this_month`, `next_7_days`, `next_14_days` ou dates custom) avec résumés par jour et par type. |
| `get_now_and_next` | Cours en cours, prochain cours et fin de journée (fuseau `Europe/Paris`), avec hydratation légère ciblée. |
| `search_schedule` | Recherche insensible aux accents et à la casse (titre, salle, type, profs, cours annulés). |
| `find_free_slots` | Créneaux libres sur une période (cours annulés ignorés). |
| `get_event_details` | Détails complets d'un cours (formateurs, groupes, salle, auteur, apprenants optionnels). |
| `list_calendars` | Liste et recherche les agendas accessibles + indique l'agenda auto-détecté. |
| `get_resource_details` | Détails d'une ressource SI-Écoles (salle, matériel). |
| `export_schedule_ical` | Export RFC 5545 `.ics` (retourné en texte ou écrit dans un fichier). |
| `get_connection_status` | Diagnostics (auth, rate limiter, circuit breaker, cache, test live optionnel). |

## Tests

```bash
uv run pytest -v
```

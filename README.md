# Siggi-Cockpit

Desktop-Cockpit für Siggi (Hermes auf CT 400, `hermes-engine`): Live-Daten, Chat mit Hermes, Sprache (STT/TTS über Wyoming auf `siggi`), Kanban-Board, 3D-Avatar.

- Live-Stand: CT 400 `~/cockpit` ist selbst der git-Arbeitsstand (Branch `main`), Dienst `hermes-cockpit` (systemd-User), Port 9120 hinter Caddy.
- Notebook: Klon `~/siggi-cockpit`.
- Projektwissen und Regeln: Repo `cyphylax/siggi` (`wissen/`, `projekte/`).

## Konfiguration
`cockpit.env` (nicht im Repo): `COCKPIT_BIND`, `COCKPIT_PORT`, `HERMES_API_URL`, `HERMES_MODEL`, `COCKPIT_TOKEN`, `STT_HOST`, `HERMES_DASHBOARD_URL`.
Im Code stehen nur Hostnamen als Vorgabe, echte Adressen nur in `cockpit.env` bzw. im Vault (`inventar/`).
`data/` enthält Laufzeitdaten (Status, Meldungen) und bleibt ebenfalls draußen.

## Ändern
1. Änderung in `~/cockpit` auf CT 400 (oder im Klon auf dem Notebook und dort pullen).
2. `systemctl --user restart hermes-cockpit`, im Browser prüfen.
3. `git commit` mit Beschreibung, `git push`. Keine `.bak`-Kopien mehr anlegen, frühere Stände holt `git log` / `git checkout <commit> -- datei`.

## Regeln
- Keine Secrets, Tokens oder IPs ins Repo.
- GitHub-Zugriff nur über Deploy-Keys (SSH-Alias `github-cockpit`), Schlüssel im Vault `netz/siggi-cockpit/`.

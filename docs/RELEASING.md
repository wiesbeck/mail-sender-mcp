# Docker-Release vorbereiten

Der Workflow **Docker release** baut `linux/amd64` und `linux/arm64`. Pull Requests und manuelle Läufe mit `publish=false` prüfen beide Varianten ohne Veröffentlichung. [Docker Multi-Platform Builds](https://docs.docker.com/build/ci/github-actions/multi-platform/)

1. Prüfe den Quellstand und die Weitergaberechte. Übernimm den geprüften Commit auf den Standard-Branch. Lege in GitHub einen Tag wie `v0.1.0` oder `v0.1.0-rc.1` für diesen Commit an.
2. Starte **Actions → Docker release → Run workflow** vom Standard-Branch. Gib den vorhandenen Tag an und lass `publish` ausgeschaltet.
3. Starte nach der Prüfung mit demselben Tag und `publish=true`. Der Workflow stellt das Image als `ghcr.io/<github-owner>/mail-sender-mcp:<tag>` bereit, inklusive SBOM und Provenance. Er prüft beide Varianten anhand desselben Image-Digests und legt einen GitHub-Release-Entwurf mit fertiger Compose-Datei und YAML-Beispielen an.
4. Prüfe vor dem öffentlichen Release die Bereitstellung und den Neustart auf einer DS218+ im Synology Container Manager. Lege die Sichtbarkeit des GHCR-Pakets fest und prüfe vor Veröffentlichung des Release-Entwurfs den anonymen Pull. Ein bereits öffentliches Paket liefert neue Tags ab dem Push. [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)

## Wenn das Image bereits in GHCR liegt

Wenn der Push erfolgreich war und der Release-Entwurf fehlt, ermittle den Digest aus dem Lauf. Prüfe die Plattformen und die Startprüfung für diesen Digest. Erstelle dann den Entwurf manuell mit den Dateien des geprüften Tags. Setze in der beigefügten `compose.example.yaml` die passende Image-Adresse ein. Für einen geänderten Build verwende einen neuen Versions-Tag.

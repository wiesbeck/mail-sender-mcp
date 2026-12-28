# Docker-Release vorbereiten

Der Workflow **Docker release** baut `linux/amd64` und `linux/arm64`. Pull Requests und manuelle Läufe mit `publish=false` prüfen beide Varianten ohne Veröffentlichung. [Docker Multi-Platform Builds](https://docs.docker.com/build/ci/github-actions/multi-platform/)

1. Prüfe den Quellstand und die Weitergaberechte. Übernimm den geprüften Commit auf den Standard-Branch. Lege in GitHub einen Tag wie `v0.1.0` oder `v0.1.0-rc.1` für diesen Commit an.
2. Starte **Actions → Docker release → Run workflow** vom Standard-Branch. Gib den vorhandenen Tag an und lass `publish` ausgeschaltet.
3. Starte nach der Prüfung mit demselben Tag und `publish=true`. Der Workflow stellt das Image als `ghcr.io/<github-owner>/mail-sender-mcp:<tag>` bereit, inklusive SBOM und Provenance. Er prüft beide Varianten anhand desselben Image-Digests und legt einen GitHub-Release-Entwurf mit fertiger Compose-Datei und YAML-Beispielen an.
4. Prüfe vor dem öffentlichen Release die Bereitstellung und den Neustart auf einer DS218+ im Synology Container Manager. Lege die Sichtbarkeit des GHCR-Pakets fest und prüfe vor Veröffentlichung des Release-Entwurfs den anonymen Pull. Ein bereits öffentliches Paket liefert neue Tags ab dem Push. [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
5. Veröffentliche den Release-Entwurf. Der Workflow **Update latest image** setzt danach den Tag `latest` auf dieses Image. Installationen mit `latest` erhalten die Version beim nächsten Update. Vorabversionen ändern `latest` nicht. Bei Bedarf startest du den Workflow mit dem Tag des aktuellen Releases erneut.

## Wenn das Image bereits in GHCR liegt

Wenn der Push erfolgreich war und der Release-Entwurf fehlt, ermittle den Image-Index-Digest aus dem Lauf. Starte **Docker release** erneut mit demselben Tag, `publish=true` und dem Index-Digest in `existing_digest`. Der Workflow prüft den Digest gegen den vorhandenen GHCR-Tag und testet beide Plattform-Images. Danach legt er den Entwurf an. Für einen geänderten Build verwende einen neuen Versions-Tag.

# Docker-Release vorbereiten

Der Workflow **Docker release** baut `linux/amd64` und `linux/arm64`. Pull Requests und manuelle Läufe mit `publish=false` prüfen beide Varianten ohne Veröffentlichung. [Docker Multi-Platform Builds](https://docs.docker.com/build/ci/github-actions/multi-platform/)

1. Prüfe den Quellstand und die Weitergaberechte. Übernimm den geprüften Commit auf den Standard-Branch. Lege in GitHub einen Tag wie `v0.1.0` oder `v0.1.0-rc.1` für diesen Commit an.
2. Starte **Actions → Docker release → Run workflow** vom Standard-Branch. Gib den vorhandenen Tag an und lass `publish` ausgeschaltet.
3. Starte nach der Prüfung mit demselben Tag und `publish=true`. Der Workflow stellt das Image als `ghcr.io/<github-owner>/mail-sender-mcp:<tag>` bereit, inklusive SBOM und Provenance. Er prüft beide Varianten anhand desselben Image-Digests und legt einen GitHub-Release-Entwurf mit fertiger Compose-Datei und YAML-Beispielen an.
4. Prüfe vor dem öffentlichen Release die Bereitstellung und den Neustart auf einer DS218+ im Synology Container Manager. Lege die Sichtbarkeit des GHCR-Pakets fest und prüfe vor Veröffentlichung des Release-Entwurfs den anonymen Pull. Ein bereits öffentliches Paket liefert neue Tags ab dem Push. [GitHub Container Registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
5. Veröffentliche den Release-Entwurf. Der Workflow **Update latest image** setzt danach den Tag `latest` auf dieses Image. Installationen mit `latest` erhalten die Version beim nächsten Update. Vorabversionen ändern `latest` nicht. Bei Bedarf startest du den Workflow mit dem Tag des aktuellen Releases erneut.

## Pakete und Basis-Image aktualisieren

Alle Python-Pakete stehen mit Version und Prüfsummen in `app/requirements.txt`, das Basis-Image steht mit seinem Digest im `Dockerfile`. Sicherheitsupdates kommen deshalb nicht von selbst. Prüfe beides vor jedem Release und nach Meldungen über eine ernste Lücke. `ca-certificates` und `openssl` stammen beim Build aus dem aktuellen Debian-Stand.

1. Trage direkt benötigte Pakete und ihre erlaubten Versionen in `app/requirements.in` ein. Erzeuge die Liste neu mit [uv](https://docs.astral.sh/uv/):

   ```sh
   uv pip compile app/requirements.in --upgrade --universal --python-version 3.13 --generate-hashes --no-header -o app/requirements.txt
   ```

2. Suche nach bekannten Lücken: `uvx pip-audit --require-hashes --disable-pip -r app/requirements.txt`.
3. Lies den aktuellen Index-Digest mit `docker buildx imagetools inspect python:3.13-slim` und trage ihn im `Dockerfile` ein. Nimm den Digest des gesamten Index, nicht den einer einzelnen Plattform.
4. Führe die Tests aus. Der Pull Request baut und startet das Image für beide Plattformen.

## Wenn das Image bereits in GHCR liegt

Wenn der Push erfolgreich war und der Release-Entwurf fehlt, ermittle den Image-Index-Digest aus dem Lauf. Starte **Docker release** erneut mit demselben Tag, `publish=true` und dem Index-Digest in `existing_digest`. Der Workflow prüft den Digest gegen den vorhandenen GHCR-Tag und testet beide Plattform-Images. Danach legt er den Entwurf an. Für einen geänderten Build verwende einen neuen Versions-Tag.

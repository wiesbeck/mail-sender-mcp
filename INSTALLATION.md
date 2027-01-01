# Mail Sender MCP installieren

Du brauchst ein Docker-Compose-Projekt und ein IMAP-Konto mit Zugriff auf den Entwurfsordner. Die Installation verwendet das fertige Image aus dem GitHub-Release.

## Docker-Projekt einrichten

1. Lege in Docker ein Projekt an. Kopiere [`compose.example.yaml`](compose.example.yaml) von GitHub als `compose.yaml` in das Projekt. Die Vorlage aus den Release-Downloads enthält bereits die Image-Adresse. Wenn du die Vorlage aus dem Quellcode kopierst, trage unter `services.mail-sender.image` die Image-Adresse aus dem Release ein.
2. Lege im Projektordner auf dem Docker-Host `config/` und `secrets/` an. Kopiere [`config.example.yaml`](config.example.yaml) nach `config/settings.yaml`. Trage IMAP-Host, Benutzer, Ordner und Absender ein. Verwende IMAP über TLS. Lege das IMAP-Passwort in `secrets/imap-password` ab.
3. Konfiguriere unten den gewünschten MCP-Zugang. Speichere die Einstellungen und Secret-Dateien im Projektordner auf dem Docker-Host. Unter Linux müssen die eingebundenen Dateien für die UID oder GID 10001 lesbar sein, etwa mit Eigentümer 10001 und Dateimodus 0400.
4. Stelle das Projekt in Docker bereit oder starte es im Projektordner mit `docker compose up -d`. Docker zieht das Image und legt das Volume `mail_sender_data` für die SQLite-Vorgangsdaten an. Erhalte dieses Volume bei Updates.

Nach Änderungen an Einstellungen oder Secret-Dateien erstelle die betroffenen Container neu. Mit der Kommandozeile geht das über `docker compose up -d --force-recreate`. [Docker Compose](https://docs.docker.com/compose/intro/compose-application-model/)

## Aktualisieren

Der Tag `latest` zeigt auf das neueste veröffentlichte Release. Entwürfe und Vorabversionen sind ausgenommen. Trage ihn als Image ein, wenn du Updates über die Oberfläche deiner Docker-App einspielen möchtest:

```yaml
services:
  mail-sender:
    image: ghcr.io/wiesbeck/mail-sender-mcp:latest
    pull_policy: always
```

Zum Aktualisieren stellst du das **gesamte Projekt** neu bereit oder rufst `docker compose up -d` auf. Mit `pull_policy: always` wird dabei das neueste Image geladen. Aktualisiere nicht nur den Container `mail-sender`: Der Tunnel nutzt dessen Netzwerk und muss mit ihm neu erstellt werden.

Lies vorher die Release-Notizen und sichere das Datenverzeichnis oder Volume. Für einen Rückweg trägst du statt `latest` wieder eine feste Version wie `v0.1.1` ein.

## Synology DiskStation DS218+

Auf der DS218+ installierst du **Container Manager** aus dem Paket-Zentrum. Verwende DSM 7.2.1 oder neuer und eine dafür angebotene Container-Manager-Version. Das Image für die DS218+ verwendet `linux/amd64`. [Synology Container Manager](https://www.synology.com/de-de/dsm/packages/ContainerManager) · [Paket-Release-Notes](https://www.synology.com/en-global/releaseNote/ContainerManager)

Wähle **Container Manager → Projekt → Erstellen**. Wähle als Pfad den vorbereiteten Ordner auf der DiskStation und füge die angepasste Compose-Datei im YAML-Editor ein oder lade sie hoch. `./config`, `./secrets` und bei Tunnelbetrieb `./tunnel.yaml` beziehen sich auf diesen Projektpfad. Starte das Projekt nach dem Speichern. [Synology Container Manager – Projekt](https://kb.synology.com/en-global/DSM/help/ContainerManager/docker_project)

## Direktzugriff

Der Direktzugriff ist in der Compose-Vorlage ausgewählt. Setze in `config/settings.yaml` den Eintrag `access.direct_token_file` auf `/run/secrets/direct-token`. Lege in `secrets/direct-token` einen zufälligen Token aus mindestens 32 sichtbaren ASCII-Zeichen ab.

Ein MCP-Client auf dem Docker-Host verbindet sich mit `http://127.0.0.1:8000/mcp` und verwendet den Direkt-Token als Bearer-Token. Für einen Client auf einem anderen Rechner kannst du einen TLS-Reverse-Proxy auf dem Docker-Host einrichten. Trage dessen Host und gegebenenfalls den erwarteten Origin in `access.allowed_hosts` und `access.allowed_origins` ein. Bei Docker Engine vor 28, etwa bei Synologys Container Manager mit Docker 24, kann der Loopback-Port im selben Layer-2-Netz erreichbar sein. [Docker-Portfreigaben](https://docs.docker.com/engine/network/port-publishing/)

## OpenAI-Tunnel

1. Kopiere [`tunnel.example.yaml`](tunnel.example.yaml) als `tunnel.yaml` in den Projektordner. Trage die eigene Tunnel-ID ein und hinterlege den OpenAI-Runtime-Key mit der Berechtigung `Tunnels Read + Use` in `secrets/openai-control-plane-api-key`.
2. Erzeuge für `secrets/tunnel-token` einen eigenen zufälligen Token aus mindestens 32 sichtbaren ASCII-Zeichen. Setze `access.tunnel_token_file` in `config/settings.yaml` auf `/run/secrets/tunnel-token`.
3. Aktiviere in `compose.yaml` den Dienst `tunnel-client: *tunnel-client` und die Secret-Einträge für `tunnel_token` und `openai_control_plane_api_key`. Aktiviere auch den `tunnel_token`-Eintrag unter `services.mail-sender.secrets`.
4. Wähle beim Einrichten des privaten MCP-Servers in ChatGPT **Tunnel** und verwende dieselbe Tunnel-ID. [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)

Für Parallelbetrieb behältst du die Direktzugriff-Einträge bei. Beide Zugänge nutzen dieselbe Instanz und unterschiedliche Tokens. Für reinen Tunnelbetrieb entfernst du den `ports`-Block und die beiden `direct_token`-Einträge in `compose.yaml`. Setze in `config/settings.yaml` dann `access.direct_token_file` auf `null`.

## SMTP-Versand und Signaturen

Für SMTP verwende [`config.send.example.yaml`](config.send.example.yaml) als Ausgangspunkt für `config/settings.yaml`. Trage den IMAP-Ordner für gesendete Nachrichten und die SMTP-Einstellungen für TLS ein. Lege das SMTP-Passwort in `secrets/smtp-password` ab und aktiviere beide `smtp_password`-Einträge in `compose.yaml`.

Mit `identities.<id>.signature` hinterlegst du pro Absender eine Textsignatur für Entwürfe und gesendete Nachrichten. In HTML-Nachrichten wird sie als Text eingebettet.

Für S/MIME legst du im privaten Unterordner `signing/` die PKCS#12-Datei und die Passwortdatei ab. Aktiviere den zugehörigen Mount in `compose.yaml` und setze `identities.<id>.signing` in `config/settings.yaml`. Optional sind ein Zwischenzertifikat und ein abweichendes CA-Bundle. Schlägt die konfigurierte Signatur fehl, stoppt der Versandversuch.

Standardmäßig verlangt der Versand eine separate lokale Freigabe. Prüfe zuerst die Vorschau aus `prepare_email`. Rufe für die Vorgangs-ID `docker compose exec mail-sender python /app/container_server.py approve <Vorgangs-ID>` auf und bestätige den angezeigten Inhalt mit `APPROVE`. Erst der anschließende Aufruf von `send_email` sendet die freigegebene Nachricht. Bequemer geht das in der [Web-Konsole](#web-konsole). Mit `security.operator_approval: false` entfällt dieser separate Schritt. Empfängerregeln, Versandlimits und die Bestätigung im MCP-Client gelten weiterhin.

`check_status` prüft die SMTP-Anmeldung, `list_certificates` meldet die Signierbereitschaft und `get_audit_report` liefert die Versandstatistik. `get_send_status` zeigt den gespeicherten Zustand eines Vorgangs. Bei unklarer Zustellung prüfe diesen Status und den IMAP-Ordner für gesendete Nachrichten, bevor du über einen weiteren Versand entscheidest.

## Web-Konsole

In der Konsole gibst du wartende Mails frei oder lehnst sie ab und verwaltest Server, Passwörter, Identitäten, Signaturen, S/MIME-Zertifikate und Regeln. Sie ist standardmäßig aus. Schalte sie in der Compose-Datei unter `services.mail-sender` ein und stelle das gesamte Projekt neu bereit:

```yaml
    ports:
      - "8443:8443"
    environment:
      MAIL_SENDER_CONSOLE: "on"
      TZ: Europe/Berlin
```

1. Suche im Log des Containers `mail-sender` die Zeile `Mail Sender console setup code`.
2. Öffne `https://<Adresse des Docker-Hosts>:8443`. Das Zertifikat erzeugt der Server selbst, deshalb warnt der Browser einmalig. Vergleiche den Fingerabdruck mit der Zeile im Log, bevor du fortfährst.
3. Gib den Code ein und vergib ein eigenes Passwort. Teile es keinem Agent mit: Wer es kennt, kann Mails freigeben.

Gib Port 8443 nur im Heimnetz frei, nicht im Internet. Verwendest du einen Reverse-Proxy, muss er per HTTPS erreichbar sein und den ursprünglichen `Host`-Header weitergeben.

**Einstellungen:** Mit der ersten Änderung speichert die Konsole eine eigene Fassung unter `/data/console`. Ab dann haben Änderungen an der eingebundenen `settings.yaml` keine Wirkung mehr. Unter **Zugang** kannst du auf die eingebundene Datei zurücksetzen. Neue Einstellungen prüft der Server zuerst und übernimmt sie dann ohne Neustart. Auch Passwörter und private Schlüssel aus der Konsole liegen in `/data/console`. Schütze Sicherungen dieses Verzeichnisses entsprechend.

**Statusabfrage für ein Dashboard:** Unter **Zugang** schaltest du `GET /status/v1` ein und erhältst einmalig ein eigenes Token. Ein Dashboard wie Home Assistant schickt es als `Authorization: Bearer <Token>` und bekommt Zustand, einen Satz und Zahlen:

```json
{"schema": 1, "state": "warning", "text": "1 Mail wartet auf Freigabe", "values": {"awaiting_approval": 1, "sent_24h": 3, "unclear_24h": 0, "certificate_days": 211}, "updated": "2027-01-01T12:00:00Z"}
```

`state` ist `ok`, `warning` oder `error`. Im Entwurfsmodus ist `values` leer, `certificate_days` erscheint nur mit S/MIME-Zertifikat. Das Token kann nichts freigeben, senden oder ändern. Ohne Token gibt es die Abfrage nicht.

**Nicht in der Konsole:** OpenAI-Key, Tunnel-ID und Tunnel-Token gehören auch zum Container `tunnel-client`. Du änderst sie weiterhin in dessen Dateien.

**Passwort vergessen:** Rufe `docker compose exec mail-sender python /app/container_server.py reset-console-password` auf und öffne die Konsole. Der neue Einrichtungscode steht im Log.

**Rückweg auf eine ältere Version:** v0.1.1 und älter lesen nur die eingebundene Datei. Übertrage Änderungen aus der Konsole vorher dorthin.

## Weiterleiten aus dem Posteingang

Füge im Versandmodus den Abschnitt `forwarding` in `config/settings.yaml` hinzu:

```yaml
forwarding:
  folder: INBOX
  max_age_hours: 24
```

Der Server startet damit nur, wenn `security.operator_approval` und `security.approval_for_untrusted` auf `true` stehen. Trage Empfänger, an die der Agent ohne separate Freigabe weiterleiten darf, in `security.trusted_recipients` ein und setze `security.approval_for_all` auf `false`. Diese Einstellungen gelten auch für normale Mails aus `prepare_email`.

Der Agent sieht Absender und Betreff aller Mails, die im eingestellten Zeitraum in diesem Ordner eingegangen sind. Von einer vorbereiteten Mail sieht er zusätzlich einen Textauszug. Das kann auch Mails mit Login-Codes betreffen. Enger wird der Zugriff mit einem eigenen Ordner, in den eine Regel deines Mailanbieters die gewünschten Mails verschiebt. Verwende für Ordnernamen mit Umlauten die IMAP-Schreibweise deines Anbieters, zum Beispiel `Best&AOQ-tigungen` für „Bestätigungen“.

Vor einem Rückweg auf v0.1.0 entfernst du den Abschnitt `forwarding`, weil diese Version ihn nicht kennt. Lass vorbereitete Weiterleitungen vorher ablaufen.

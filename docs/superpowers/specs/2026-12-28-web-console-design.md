# v0.1.2: Web-Konsole für Konfiguration und Freigaben

Stand: 28.12.2026. Status: vom Nutzer beauftragt („Plane das, und starte die Umsetzung“). Die Entscheidungen unten hat der Entwickler in Abwesenheit des Nutzers getroffen.

## Ziel

Konfiguration (Server, Passwörter, Identitäten, Signaturen, Zertifikate, Regeln, Zugangstoken) und Verwaltung (Warteliste, Freigaben, Verlauf) im Browser statt über Dateien und Kommandozeile. Bestehende Installationen verhalten sich nach dem Update ohne weitere Einstellung unverändert.

**Darf nicht passieren**
- Der Agent gibt seine eigenen Mails frei oder ändert die Konfiguration.
- Eine fehlerhafte Eingabe legt den laufenden Mail Sender lahm.
- Passwörter oder private Schlüssel erscheinen in Seiten, Logs oder Werkzeugantworten.
- Freigegeben wird etwas anderes als angezeigt.

**Nicht enthalten**
- OpenAI-Key und Tunnel-ID. Sie gehören dem separaten Container `tunnel-client`. Die Konsole erhält keinen Zugriff auf Docker. Der Tunnel-Token muss auf beiden Seiten gleich sein und wird deshalb nur angezeigt, nicht geändert.
- Ersteinrichtung ohne vorhandene Einstellungsdatei, mehrere Benutzer, Versand aus der Konsole.

## Betrachtete Wege

| Weg | Abwägung |
|---|---|
| **Konsole im selben Prozess, eigener Port, Änderungen unter `/data` (gewählt)** | Kein zweiter Container, keine geänderten Mounts. `/data` ist überall beschreibbar. |
| Eigener Container | Stärkere Trennung, braucht aber gemeinsamen Schreibzugriff und einen Weg, den Sender neu zu laden. |
| Mounts beschreibbar machen | Eine einzige Datenquelle, erfordert aber in jeder Installation geänderte Compose-Dateien. Einzeln eingebundene Dateien lassen sich nicht atomar ersetzen. |

## Aufbau

- `MAIL_SENDER_CONSOLE=on` schaltet die Konsole auf Port 8443 ein. Standard ist aus.
- Sie läuft in einem eigenen Thread, weil Mailwerkzeuge die Ereignisschleife des MCP-Servers blockieren.
- **Übernahme ohne Neustart:** Ein Neustart des Containers trennt den Tunnel, der dessen Netzwerk nutzt. `runtime.py` baut die MCP-Anwendung mit den neuen Einstellungen, startet sie, speichert und tauscht dann. Laufende Anfragen enden mit der alten Anwendung.
- **Ablage:** `/data/console/settings.yaml` hat Vorrang vor der eingebundenen Datei. Passwörter und Zertifikate erhalten bei jeder Änderung einen neuen Dateinamen. Das atomare Ersetzen der Einstellungsdatei ist der einzige Umschaltpunkt. „Zurücksetzen“ entfernt sie.
- **Fehlerhafte Einstellungen beim Start:** Mit Konsole antwortet `/mcp` mit 503, die Konsole bleibt erreichbar. Ohne Konsole beendet sich der Server wie bisher.

## Sicherheit

- HTTPS mit selbst erzeugtem Zertifikat. Ohne Verschlüsselung gingen Passwörter und Schlüssel offen durchs Netz.
- Einrichtungscode im Container-Log, danach eigenes Passwort (mindestens 12 Zeichen, scrypt). Nach fünf Fehlversuchen wächst die Wartezeit.
- Sitzungen nur im Speicher, 30 Minuten Leerlauf, höchstens 12 Stunden. Cookie `__Host-`, `Secure`, `HttpOnly`, `SameSite=Strict`.
- Jede Änderung braucht einen Sitzungs-Token im Formular und einen passenden `Origin`. `SameSite` allein genügt nicht, weil andere Dienste auf demselben NAS als gleiche Site gelten.
- Kein JavaScript, strikte Content Security Policy. HTML-Mails erscheinen in einem isolierten Rahmen und zusätzlich als Quelltext.
- Geheimnisse lassen sich setzen, aber nicht anzeigen. Ausnahme ist ein neu erzeugter Direkt-Token, einmalig.
- Wer Mailserver oder Benutzernamen ändert, muss das Passwort neu eingeben. So lässt sich ein gespeichertes Passwort nicht an einen fremden Server schicken.
- Die Freigabe ist an die angezeigte Prüfsumme gebunden. Neu ist „Ablehnen“ (Status `rejected`, Inhalt wird gelöscht).

## Umsetzung

1. `config_store.py`, `runtime.py`: Ablage und Austausch, mit Tests für fehlerhafte Einstellungen und laufende Anfragen.
2. `gate.py`: Warteliste und Ablehnen.
3. `console_auth.py`: Einrichtung, Anmeldung, Sitzungen, TLS.
4. `console.py`, `console_templates/`: Seiten.
5. Image, Compose-Vorlage, Start-Test, Anleitung.

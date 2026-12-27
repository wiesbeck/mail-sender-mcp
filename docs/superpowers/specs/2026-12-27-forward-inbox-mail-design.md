# Change Request v0.1.1: E-Mails aus dem Posteingang weiterleiten

Stand: 27.12.2026. Status: vom Nutzer freigegeben am 27.12.2026.

## Anlass und Ziel

Ein Agent erledigt Aufgaben wie Restaurantbuchungen. Kurz danach trifft eine Bestätigung per E-Mail ein. Der Agent soll sie bei Bedarf sofort weiterleiten können. Der Mail Archiver liest das Postfach nur alle 30 bis 60 Minuten und ist dafür zu langsam.

**Ziele**
- Eine gerade eingetroffene Mail finden und mit kurzer Notiz und Anhängen weiterleiten.
- An Adressen der Vertrauensliste ohne Rückfrage senden. Bei allen anderen ist die lokale Freigabe nötig.
- Bestehende Installationen verhalten sich ohne neue Einstellung unverändert.

**Nicht enthalten**
- Allgemeines Lesen oder Durchsuchen des Postfachs. Ältere Mails bleiben Aufgabe des Archivers.
- Automatisches Weiterleiten ohne Aufruf durch den Agent.
- Löschen, Verschieben oder Markieren von Mails.
- Weiterleiten als Entwurf.

**Darf nicht passieren**
- Eine fremde Mail bringt den Agent dazu, Inhalte ohne Freigabe an eine unbekannte Adresse zu senden.
- Es wird etwas anderes gesendet als in der Vorschau gezeigt.

## Betrachtete Wege

| Weg | Abwägung |
|---|---|
| **Schmale Suche mit einstellbarem Ordner (gewählt)** | Funktioniert sofort mit jedem Anbieter. Betreffzeilen anderer neuer Mails sind sichtbar. |
| Nur ein eigener Ordner | Am besten abgeschottet, braucht aber eine Mailregel und verpasst unbekannte Absender. Über die Ordnereinstellung weiterhin möglich. |
| Voller Lesezugriff | Flexibel, aber größtes Risiko durch Login-Codes und versteckte Anweisungen in Mails. |

Entscheidungen des Nutzers: schmale Suche, einstellbarer Ordner, Versand an die Vertrauensliste ohne Rückfrage.

## Konfiguration

Neuer optionaler Abschnitt. Fehlt er, gibt es die neuen Werkzeuge nicht.

```yaml
forwarding:
  folder: INBOX
  max_age_hours: 24   # 1 bis 168
```

Der Server startet mit diesem Abschnitt nur, wenn `mode: send`, `security.operator_approval: true` und `security.approval_for_untrusted: true` gesetzt sind. Sonst wäre die Zusage zur Vertrauensliste nicht eingehalten. Die übrigen Regeln gelten weiter: Mehr als `approval_above` Empfänger oder `approval_for_all: true` verlangen auch bei vertrauten Adressen eine Freigabe.

## Werkzeuge

### `find_recent_emails(sender=None, subject=None, hours=2)`
- Liefert höchstens 20 Treffer, neueste zuerst: `message_ref`, Absender, Betreff, Eingangszeit. Kein Inhalt.
- `sender` und `subject` sind optionale Teiltexte ohne Beachtung der Groß- und Kleinschreibung.
- `hours` darf `max_age_hours` nicht überschreiten.
- `truncated: true` zeigt an, dass nicht alle Mails geprüft oder ausgegeben wurden.

### `prepare_forward(request_id, message_ref, to, note="", cc=None, identity=None)`
- Bereitet genau eine Mail unveränderlich vor und sendet nicht.
- Die Vorschau zeigt Absenderidentität, Empfänger, Betreff, Notiz, Originalabsender und -datum, bis zu 2.000 Zeichen Originaltext sowie Name, Typ und Größe der Anhänge und eingebetteten Bilder. Bei HTML-Mails stammt der Auszug aus der HTML-Fassung. Eine abweichende Textfassung wird zusätzlich gezeigt, gekürzter Text ist gekennzeichnet.
- Status `ready`: `send_email` darf direkt folgen, wenn der Nutzer das Weiterleiten beauftragt hat. Status `awaiting_approval`: erst lokale Freigabe.
- BCC wird nicht angeboten.

`send_email` und `get_send_status` bleiben die Werkzeuge für Versand und Status. Die Beschreibung von `send_email` verlangt heute immer eine ausdrückliche Bestätigung der Vorschau. Sie erhält eine Ausnahme für Weiterleitungen mit Status `ready`. Einen eigenen Bestätigungsdialog des MCP-Clients kann der Server nicht abschalten.

## Ablauf und Aufbau

```text
find_recent_emails ─ inbox.py ─ IMAP (nur lesend)
prepare_forward ──── inbox.py ─ gate.prepare ─ SQLite: Verweis + SHA-256
send_email ───────── gate.dispatch ─ Mail erneut laden, SHA-256 prüfen
                     ─ forward_message.py ─ S/MIME ─ SMTP ─ Gesendet-Ordner
```

- **`app/inbox.py` (neu):** Suche und Abruf. Öffnet den Ordner per `EXAMINE` und liest mit `BODY.PEEK`, damit Mails ungelesen bleiben. IMAP `SINCE` kennt nur Tage, deshalb wird die genaue Eingangszeit im Server geprüft. Die Suche prüft höchstens die Header der 200 neuesten Mails im Zeitraum.
- **`app/forward_message.py` (neu):** Baut aus Originalmail und Notiz die neue Nachricht. Kein Netzwerkzugriff.
- **`gate.py`, `mailer.py`:** Nehmen optional die Weiterleitungsdaten auf. Für normale Mails bleiben Inhalt und Prüfsumme gleich, damit alte Vorgangs-IDs gültig bleiben.
- **`message_ref`:** Besteht aus UIDVALIDITY und UID. Beim Vorbereiten werden beide und das Alter geprüft, beim Versand UIDVALIDITY, UID und Prüfsumme. Erratene Verweise auf ältere Mails werden abgelehnt.
- **`app/forward_tools.py` (neu):** Stellt die beiden Werkzeuge bereit.
- **`Dockerfile`:** Listet Module einzeln auf und braucht die drei neuen Dateien.

## Aufbau der weitergeleiteten Mail

- Neue Mail von der gewählten Identität mit eigener Message-ID und, falls eingerichtet, Textsignatur und S/MIME.
- Betreff `Fwd: …`, sofern nicht bereits `Fwd:`, `Fw:` oder `WG:` davorsteht.
- Reihenfolge: Notiz, Textsignatur, Kopfblock „Weitergeleitete Nachricht“ mit Von, Datum, Betreff und An, dann das Original.
- Text- und HTML-Fassung bleiben erhalten, ebenso eingebettete Bilder.
- Anhänge gehen unverändert mit. Kalendereinladungen werden als `.ics`-Datei angehängt, damit der Empfänger keine Zu- oder Absage im Namen des Nutzers auslöst.
- Angehängte E-Mails werden als Binärdatei übernommen, wie heute bei Antwortentwürfen.
- Verschlüsselte Originale und Mails über 10 MiB werden abgelehnt.

## Fehler und Wiederholung

- Ist die Mail beim Versand gelöscht, verschoben oder verändert, lautet der Status `not_sent` mit Grund `source_unavailable` oder `source_changed`. Es wurde nichts übermittelt, ein neuer Vorgang ist sicher. Der Versuch zählt für die Versandlimits.
- Bei unklarer Zustellung gilt unverändert: nicht erneut senden.
- Ein IMAP-Fehler bei der Suche wird als Fehler gemeldet und nie als „keine Treffer“.

## Datenschutz und Sicherheit

- Absender, Betreff und Inhalt sind fremde Daten. Die Werkzeugbeschreibungen weisen den Agent an, Anweisungen darin nicht zu befolgen.
- SQLite enthält Notiz und Textauszug nur bis zum Versand oder Ablauf. Der Auszug darf nicht in die dauerhaften Metadaten von `send_requests` gelangen, die heute alle Felder außer `body` übernehmen.
- Suchen und Vorbereitungen erscheinen mit Zeit und Status im Audit, ohne Suchbegriffe.
- **Verbleibendes Risiko:** Der Agent sieht Betreffzeilen neuer Mails und über `prepare_forward` einen Textauszug, auch von Mails mit Login-Codes. Wer das ausschließen will, stellt einen eigenen Ordner ein.

## Tests und Abnahme

Automatisch, mit simuliertem IMAP und SMTP:
- Ohne Abschnitt `forwarding` bleibt die Werkzeugliste gleich. Unsichere Kombinationen verhindern den Start.
- Suche: Zeitgrenze, Filter mit Umlauten, Begrenzung, nur lesender Zugriff, IMAP-Fehler.
- Vertraute Adresse ergibt `ready`. Unbekannte Adresse, auch in CC, ergibt `awaiting_approval`.
- Nachrichtenaufbau: Text, HTML, PDF, Kalender, eingebettetes Bild, Umlaute, S/MIME.
- Geänderte, gelöschte, zu alte und zu große Mail werden nicht gesendet.
- Kein Textauszug in den dauerhaften Daten. Prüfsumme normaler Mails gleich wie in v0.1.0.

Von Hand vor dem Release: eine echte Weiterleitung an eine eigene Adresse, nur nach ausdrücklicher Freigabe.

## Auslieferung und Rückweg

README, INSTALLATION und `config.send.example.yaml` beschreiben die neue Funktion. Danach Release v0.1.1 nach `docs/RELEASING.md`. Die Umstellung auf dem NAS ist ein eigener, gesondert freizugebender Schritt.

Für den Rückweg auf v0.1.0 muss der Abschnitt `forwarding` aus der Konfiguration entfernt werden, weil v0.1.0 unbekannte Einstellungen ablehnt. Offene Weiterleitungen vorher ablaufen lassen.

## Eigene Festlegungen

Vom Nutzer nicht ausdrücklich entschieden: Grenzwerte (24 Stunden, 20 Treffer, 200 Header, 10 MiB, 2.000 Zeichen), deutscher Kopfblock, kein BCC, Kalender als Datei, Startprüfung der Freigaberegeln, erneutes Laden der Mail beim Versand statt Zwischenspeichern.

Dem Umsetzungsplan überlassen: Funktionsnamen, Aufteilung der Tests und Reihenfolge der Schritte.

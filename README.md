# Mail Sender MCP

Mail Sender MCP erstellt Antwortentwürfe mit Absenderwahl, „Allen antworten“ und Anhängen im IMAP-Postfach. Standardmäßig startet er im Entwurfsmodus. Optional sind SMTP-Versand über TLS, separate lokale Freigaben, Textsignaturen und S/MIME verfügbar.

Direkte MCP-Verbindungen und OpenAI-Tunnel können einzeln oder parallel dieselbe Instanz nutzen.

Kopiere die [Compose-Vorlage](compose.example.yaml) in dein Docker-Projekt und folge der [Installationsanleitung](INSTALLATION.md).

## Antwortentwurf erstellen

`create_reply_draft` legt eine Antwort im bestehenden IMAP-Entwurfsordner ab. Verwende den decodierten Betreff und die Header der Originalnachricht aus deinem Mailprogramm oder Archiv. Übergib `Reply-To` nur, wenn der Header vorhanden ist. Bei einer unerwarteten Antwortadresse lass sie vor dem Anlegen des Entwurfs bestätigen.

```json
{
  "request_id": "56f816ac-005e-4895-96b4-be772abc10f5",
  "original_subject": "Termin",
  "body": "Danke, der Termin passt.",
  "original_from": ["Kontakt <contact@example.invalid>"],
  "original_message_id": "<parent@example.invalid>",
  "reply_to": ["replies@example.invalid"],
  "references": ["<root@example.invalid>"]
}
```

Der Entwurf enthält `In-Reply-To` mit der originalen Message-ID und `References` mit der bisherigen Kette und der direkt beantworteten ID am Ende. Die Antwort erhält eine eigene Message-ID. Das Ergebnis nennt gewählte Empfänger, Absender und Speicherstatus.

## Absender vorschlagen

Rufe vor dem Speichern `suggest_reply_identity` mit den beobachteten Empfängerheadern `original_to` und `original_cc` auf. Ein Beispiel für `original_to` ist `["Shop <shop@example.invalid>"]`.

Bei genau einem eingerichteten Treffer liefert das Werkzeug `suggested` und die ID der Absenderidentität. Übernimm diese ID als `identity` in `create_reply_draft`. Die Empfehlung allein legt keinen Entwurf an. Der Adressvergleich ignoriert Groß- und Kleinschreibung und berücksichtigt die vollständige Adresse einschließlich eines möglichen Plus-Zusatzes.

Bei `ambiguous` stehen die passenden Identitäten in `candidates`. Bei `no_match` gibt es keine Empfehlung. Für eine dedizierte Adresse ohne passende Identität bleibt die Absenderwahl beim Nutzer.

## Allen antworten

Rufe zuerst `preview_reply_all` mit den beobachteten Headern `original_from`, `reply_to`, `original_to` und `original_cc` auf. Die Vorschau zeigt **An** als `to` und **CC** als `cc`, jeweils als eigene Liste.

**An** enthält `Reply-To` oder ersatzweise `From`, gefolgt von den ursprünglichen An-Empfängern. **CC** übernimmt die ursprünglichen CC-Empfänger. Eingerichtete eigene Absenderadressen und Duplikate werden entfernt. Kommt eine Adresse in beiden Listen vor, bleibt sie in An. BCC wird nicht übernommen.

Prüfe beide Listen vor dem Speichern. Verwende dann dieselben Header mit `reply_all: true` in `create_reply_draft`. Das Ergebnis und `get_reply_draft_status` zeigen erneut die getrennten Listen. Die Vorgangs-ID bindet auch die CC-Empfänger an den Entwurf.

## Anhänge hinzufügen

Übergib in `create_reply_draft` das optionale Feld `attachments`, zum Beispiel:

```json
[
  {
    "filename": "Notiz.txt",
    "content_type": "text/plain",
    "base64_data": "SGFsbG8K"
  }
]
```

Der Entwurf enthält die angegebenen Dateien als MIME-Anhänge. Verwende reine Dateinamen und Standard-Base64 ohne Zeilenumbrüche. Das Limit liegt bei fünf Dateien und insgesamt 5 MiB decodierten Daten. Ohne `content_type` verwendet der Server `application/octet-stream`. Komplette MIME-Nachrichten und Multipart-Dateien werden ebenfalls als Binärdateien angehängt.

Das Ergebnis und die Statusabfrage nennen Dateiname, MIME-Typ und Byte-Größe. Für dieselbe Vorgangs-ID müssen auch die Anhänge übereinstimmen. SQLite speichert die Anhangsmetadaten und den Fingerabdruck der Anfrage. Die Dateiinhalte liegen im IMAP-Entwurf.

## E-Mails weiterleiten

Im Versandmodus kann ein Agent eine gerade eingetroffene Mail weiterleiten, etwa eine Buchungsbestätigung. Die Funktion ist standardmäßig aus. Wie du sie einschaltest, steht in der [Installationsanleitung](INSTALLATION.md#weiterleiten-aus-dem-posteingang).

1. `find_recent_emails` listet Absender, Betreff und Eingangszeit neuer Mails. `sender` und `subject` grenzen die Suche ein, `hours` den Zeitraum (Standard: 2 Stunden).
2. `prepare_forward` bereitet eine Mail aus der Liste mit Empfängern und optionaler Notiz vor. Die Vorschau zeigt einen Textauszug und die Anhänge.
3. `send_email` verschickt sie. Adressen aus `security.trusted_recipients` brauchen keine separate Freigabe, solange die übrigen Freigaberegeln erfüllt sind. Für alle anderen gilt die lokale Freigabe.

Die weitergeleitete Mail enthält deine Notiz, einen Kopfblock und das Original mit Text, HTML, eingebetteten Bildern und Anhängen. Kalendereinladungen gehen als `.ics`-Datei mit. Verschlüsselte Mails und Mails über 10 MiB werden abgelehnt. Der Zugriff auf den Posteingang ist rein lesend, Mails bleiben ungelesen.

Vor dem Versand lädt der Server das Original erneut. Wurde es verschoben oder gelöscht, lautet der Status `not_sent` mit `source_unavailable`, bei geändertem Inhalt `source_changed`. In beiden Fällen wurde nichts verschickt, und du kannst einen neuen Vorgang vorbereiten.

## Web-Konsole

Freigaben, Verlauf und Einstellungen lassen sich im Browser verwalten, auch am Handy. Die Konsole hat einen eigenen Port und ein eigenes Passwort, über den MCP-Zugang ist sie nicht erreichbar. Sie ist standardmäßig aus. Wie du sie einschaltest, steht in der [Installationsanleitung](INSTALLATION.md#web-konsole).

## Vorgangs-ID und Speicherstatus

Erzeuge pro beabsichtigtem Entwurf eine UUID als `request_id`. Wiederhole einen Aufruf mit derselben UUID und denselben Daten. Der Server gibt das gespeicherte Ergebnis zurück und führt höchstens einen IMAP-APPEND pro UUID aus. Andere Entwurfsdaten mit derselben UUID führen zu einem Fehler.

`get_reply_draft_status(request_id)` liefert `saved`, `not_saved` (Fehler vor dem IMAP-APPEND), `rejected` (IMAP hat den APPEND abgelehnt), `save_unknown` oder `not_found` (UUID unbekannt). Bei `save_unknown` sucht die Abfrage im Entwurfsordner nach der exakten Message-ID. Ein fehlender Treffer lässt das Ergebnis offen. Prüfe in diesem Fall deinen Mailclient, bevor du einen neuen Vorgang anlegst. Ein bestätigtes `saved` beschreibt das Ergebnis des Speichervorgangs, auch wenn der Entwurf später verschoben oder gelöscht wurde.

Die SQLite-Datei speichert Vorgangs-ID, Fingerabdruck der Eingaben und Ergebnis ohne Nachrichtentext. Im Docker-Projekt liegt sie im Volume `mail_sender_data`. Beim Betrieb ohne Docker liegt sie standardmäßig unter `~/.local/state/mail-sender-mcp/reply-drafts.sqlite3`. Mit `REPLY_DRAFT_STATE_DB` kann ein anderer privater, dauerhafter Pfad pro IMAP-Konto gesetzt werden. Alle Prozesse für dasselbe Konto müssen dieselbe Datei verwenden.

## Lizenz

[MIT](LICENSE)

# Mail Sender MCP — Antwortentwürfe

Dieses lokale Repository enthält die Entwurfsmodule des NAS-Senders und die Erweiterung für Antwortentwürfe.

`create_reply_draft` legt eine Antwort im bestehenden IMAP-Entwurfsordner ab. Verwende den decodierten Betreff aus Mail Archiver und die beobachteten Header der ausgewählten Mail. Übergib `Reply-To` nur, wenn der Header vorhanden ist. Bei einer unerwarteten Antwortadresse lass sie vor dem Anlegen des Entwurfs bestätigen.

```json
{
  "original_subject": "Termin",
  "body": "Danke, der Termin passt.",
  "original_from": ["Kontakt <contact@example.invalid>"],
  "original_message_id": "<parent@example.invalid>",
  "reply_to": ["replies@example.invalid"],
  "references": ["<root@example.invalid>"]
}
```

Der Entwurf enthält `In-Reply-To` mit der originalen Message-ID und `References` mit der bisherigen Kette und der direkt beantworteten ID am Ende. Die Antwort erhält eine eigene Message-ID. Das Ergebnis nennt gewählte Empfänger, Absender und Speicherstatus. Bei `save_unknown` prüfe zuerst den Entwurfsordner in Apple Mail, bevor du den Vorgang wiederholst.

Der erste Schritt umfasst direkte Antworten ohne CC oder Anhänge. Freigabe und S/MIME gehören zum bestehenden separaten Versandablauf.

# Odoo Addons

Eigene Erweiterungen für **Odoo 19 Community Edition** rund um Eingangsrechnungen und Lieferantenzahlungen.

## Module

| Modul | Beschreibung | Abhängigkeiten |
|---|---|---|
| `account_invoice_ai_extract` | Liest per E-Mail eingegangene Lieferantenrechnungen mit KI aus und erstellt Rechnungsentwürfe. Unterstützt werden PDF (Text und Scan), Bilder, Word-Dokumente und Rechnungen direkt im E-Mail-Text. Das Modul ordnet Lieferanten zu und warnt vor Duplikaten. Es bucht nichts automatisch. | `account`, `mail` |
| `account_jeeves_payment` | Legt Lieferanten in Jeeves an oder prüft bestehende, und bezahlt Lieferantenrechnungen über die Jeeves-Schnittstelle (MCP). Nach Bestätigung wird der Zahlungsstatus abgefragt und die Zahlung mit dem Kontoauszug abgeglichen. | `account`, `account_statement_import_jeeves` |
| `account_zen_payment` | Prüft die Zahlungsdaten von Lieferanten und erstellt aus gebuchten Lieferantenrechnungen Zahlungsentwürfe in ZEN.COM. Ein Entwurf bewegt kein Geld, bis eine Person ihn in my.zen.com freigibt. | `account`, `account_statement_import_online_zen` |

Die Bankmodule `account_statement_import_jeeves` und `account_statement_import_online_zen` liegen im Repository `odoo_banking` und müssen vorher verfügbar sein.

## Installation

1. Vor Änderungen an einem Produktivsystem ein Backup der Datenbank erstellen.
2. Dieses Repository auschecken und die benötigten Modulordner direkt in ein Verzeichnis legen, das in `addons_path` der Odoo-Konfiguration eingetragen ist, zum Beispiel `/opt/odoo/extra-addons`.
3. Odoo neu starten.
4. Im Entwicklermodus unter **Apps** die App-Liste aktualisieren und die gewünschten Module installieren. Alternativ über die Kommandozeile:

```bash
odoo -d <datenbank> -i account_invoice_ai_extract,account_jeeves_payment,account_zen_payment --stop-after-init
```

Für ein Update eines bereits installierten Moduls `-u <modulname>` statt `-i` verwenden.

## Konfiguration

Zugangsdaten werden ausschließlich in Odoo gespeichert, niemals in diesem Repository.

### KI-Rechnungsauslesung

1. Ein Einkaufsjournal mit einem E-Mail-Alias einrichten, zum Beispiel `invoice@example.com`, und dafür den Eingang von E-Mails in Odoo konfigurieren.
2. Einen n8n-Workflow bereitstellen, der die Rechnungsdaten per POST entgegennimmt und den Header `X-Invoice-AI-Token` prüft.
3. Unter **Buchhaltung → Einstellungen → KI-Rechnungsauslesung**:
   - **KI-Auslesung für Eingangsrechnungen aktivieren** einschalten.
   - **KI-Webhook-URL (n8n)**: die Produktions-URL des n8n-Webhooks eintragen (Systemparameter `account_invoice_ai_extract.webhook_url`).
   - **KI-Webhook-Token**: das gemeinsame geheime Token eintragen (Systemparameter `account_invoice_ai_extract.webhook_token`).
   - Optional **Neue Lieferanten automatisch anlegen** festlegen.

Eine geplante Aktion verarbeitet offene Entwürfe alle zwei Minuten.

### Jeeves

1. Unter **Buchhaltung → Konfiguration → Online-Kontoauszug-Provider** die Jeeves-Provider einrichten und jeweils einem Bankjournal zuordnen.
2. Im Feld **MCP API key** den MCP-API-Schlüssel von Jeeves eintragen. Der aktuelle Schlüssel wird auf allen Jeeves-Providern benötigt, also sowohl für EUR als auch für USD.
3. Beim Lieferanten IBAN und Adresse hinterlegen und ihn über **In Jeeves anlegen** prüfen oder anlegen.
4. Auf einer gebuchten Lieferantenrechnung **Mit Jeeves bezahlen** verwenden.
5. In Jeeves bei Bedarf Freigaberegeln für Zahlungen festlegen.

### ZEN.COM

1. Unter **Buchhaltung → Konfiguration → Online-Kontoauszug-Provider** den ZEN.COM-Provider einrichten und dem ZEN-Bankjournal zuordnen.
2. Dort den API-Schlüssel sowie das Client-Zertifikat und den zugehörigen privaten Schlüssel für die gegenseitige TLS-Authentifizierung hinterlegen. Das Modul verwendet dieselben Zugangsdaten wie der Import der ZEN-Kontoauszüge. Das Zertifikat muss gültig sein.
3. Beim Lieferanten im Reiter **Buchhaltung** über **ZEN-Daten prüfen** kontrollieren, ob IBAN, BIC, Adresse und Art des Empfängers passen.
4. Auf einer gebuchten, offenen Lieferantenrechnung **ZEN-Zahlungsentwurf erstellen** verwenden. Der Entwurf wird anschließend in my.zen.com unter **Transfers → Transfers for approval** freigegeben.

Die Zahlungsmodule von Jeeves und ZEN prüfen alle 30 Minuten den Status offener Zahlungen.

# inventory

Lagerverwaltung für Werkstatt und Makerspace: Flask + SQLite, Vorlagen in `templates/`,
die ganze Logik in `app.py`.

## Betrieb

- Läuft auf jedem Linux-Rechner mit Python 3. HTTPS (Port 15000) und Login macht
  Caddy (`https/` in `robotfreak/makerspace-verwaltung`), die App selbst spricht nur HTTP auf `127.0.0.1:5000`
  (`INVENTORY_HOST` in `.env` ändert die Adresse).
- Aktualisieren: auf dem Server `git pull` und die App neu starten. Aktuelle Installation: `raspi500.local`.
- Keine festen Pfade, Benutzer oder Hostnamen in Code, Units und README. `deploy/inventory.service` ist eine
  Vorlage mit `@USER@` und `@DIR@`.
- Debug-Modus nur mit `FLASK_DEBUG=1`.
- Mehrere Datenbanken: `inventory.db` plus `.db`-Dateien in `databases/`.
- `init_db.py` löscht alle Tabellen und legt Beispieldaten an. **Nie gegen die echte
  `inventory.db` ausführen.**

## Daten

- `locations` (`id`, `name`, `description`, `parent_id`, WLED-Felder), `items`, `categories`.
- WLED: `locations.wled_id` verweist auf einen Controller in `wled_config.json` (IP, Farbe, Dauer;
  nicht in Git, Vorlage `wled_config.example.json`, bearbeitbar unter `/wled`),
  `led_index`/`led_count` wählen die LEDs. Ältere DBs mit `locations.wled_ip` gehen weiterhin;
  Abfragen dürfen sich auf keine der WLED-Spalten verlassen (`has_column()`).
- Lagerorte können verschachtelt sein; `get_locations()` baut Pfade wie `Regal A > EUR014`.
- `locations.name` ist die Boxbezeichnung (`SAM…` = IKEA Samla, `EUR…` = Eurobox),
  `locations.id` die Datenbank-ID.

## QR-Codes

- Lagerort: `inv_loc:{locations.id}`, Artikel: `inventory_item:{items.id}`.
- `templates/scan_qr.html` erkennt `inv_loc:`, `loc:`, `inventory:` und `inventory_item:`.
  Neue Formate dort ergänzen, sonst werden gedruckte Labels nicht erkannt.

## Kopplung mit Labelwerk

Labelwerk (`robotfreak/labelwerk`, lokal `~/work/labelwerk`) druckt die Labels am Rechner mit dem
Phomemo-Drucker.

- `/api/locations`: JSON-Liste aller Orte mit `id`, `name`, `description`, `full_path`,
  `parent_path`, `item_count`, `items` (bis 20 Artikelnamen). Labelwerk liest das über seinen
  Druckserver. Felder nicht umbenennen, ohne `locToData()` in Labelwerk anzupassen.
- `/labelwerk/<id>` leitet auf `LABELWERK_URL` (Standard `http://localhost:8765`) mit
  vorbelegtem Lagerbox-Label weiter. Im Label-Menü der Orte: „In Labelwerk öffnen“.
- Die älteren Label-Routen `/print_label` und `/download_label` (30×14 und 50×14 mm, für den
  Fichero-Drucker) gibt es weiterhin.

## Lokal testen

Die echten Abhängigkeiten stehen in `requirements.txt` (inkl. `google-genai` für die
Bilderkennung, Schlüssel in `.env`). Zum Testen ohne Gemini lässt sich `google.genai` vor dem
Import als Dummy-Modul in `sys.modules` eintragen und die App mit `app.app.test_client()` prüfen,
in einer Kopie des Repos mit einer Beispieldatenbank aus `init_db.py`.

## Sonstiges

- Das Repo ist öffentlich. Keine Datenbanken, `.env` oder Zertifikate einchecken.
- Pushen: Das Remote nutzt HTTPS ohne gespeicherte Zugangsdaten; SSH
  (`git@github.com:robotfreak/inventory.git`) funktioniert.

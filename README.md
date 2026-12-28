# inventory
inventory system for your makerspace or private users with some extra features:
* bulk creation of articles for E series parts like resistors, capaciors or inductives
* pick up light. Light up the box with the item you search for
* KI picture scan. Bulk creation of unsorted articles from a picure. What is in the box
* QR Scan. Create QR-COde labels for the cheap Fichero label printer and scan the QR-Code with your smartphone camera
* Labelwerk. Open a location in [Labelwerk](https://github.com/robotfreak/labelwerk) ("In Labelwerk öffnen" in the label menu) and print it directly on a Phomemo label printer. `/api/locations` lists all locations as JSON for Labelwerk. Set `LABELWERK_URL` if Labelwerk does not run on `http://localhost:8765`.
* Neighborhood search. Scan for items in the databases of your buddies if you are running out of stock 

## requirements

* Python3 & pip
* Flask

## installation

1. Clone this repo with 
```git clone https://github.com/robotfreak/inventory.git```
2. Change into the directory with ```cd inventory```
3. Create a python virtual environment with ```python3 -m venv venv```
4. Activate the virtual environment with ```source venv/bin/activate```
5. Install the needed python libraries with ```pip3 install -r requirements.txt```
6. Create a sample database with ```python3 init_db.py``` (only for a new installation: it deletes all existing tables)
7. Put a `SECRET_KEY=<random string>` line into `.env` (e.g. from `python3 -c 'import secrets; print(secrets.token_hex(32))'`)
8. Start the web app with ```python3 app.py``` (set `FLASK_DEBUG=1` for the debug mode; it is off by default because the debugger would be reachable from the network)

## HTTPS

`app.py` itself only speaks plain HTTP and only listens on `127.0.0.1:5000`. HTTPS and the login come from a
[Caddy](https://caddyserver.com/) on the same machine, which forwards to it. HTTPS is needed for the QR scanner:
browsers only allow camera access on HTTPS pages (or `localhost`).

On a Debian-based server (e.g. a Raspberry Pi), `https/` in
[makerspace-verwaltung](https://github.com/robotfreak/makerspace-verwaltung) sets up Caddy. The app is then available
at `https://my-host.local:15000`, and every device has to trust only one certificate authority for all services.

For another setup, this `Caddyfile` is enough. It has no login, so use it only in a network you trust:

```
https://my-host.local {
	tls internal
	reverse_proxy 127.0.0.1:5000
}
```

To reach the app directly over the network without Caddy, put `INVENTORY_HOST=0.0.0.0` into `.env`. Then it is open to
everybody in the network, without encryption or login, and the QR scanner does not work.

## Running as a service / moving the installation

`app.py` reads `inventory.db`, `databases/`, `static/uploads/` and `.env` from its own
folder, no matter from which directory it is started. On start it prints which database it uses and how many
items and locations it contains, e.g. `📦 Datenbank /…/inventory/inventory.db: 84 Artikel, 12 Orte`.
A missing database is reported instead of silently creating an empty one.

To keep the data somewhere else, set it in `.env` (relative paths count from the folder of `app.py`):

```
INVENTORY_DB=/srv/inventory/inventory.db
INVENTORY_DB_FOLDER=/srv/inventory/databases
```

`deploy/inventory.service` is a template for a systemd unit. This fills in your user and the current folder:

```bash
sed "s|@USER@|$USER|; s|@DIR@|$PWD|" deploy/inventory.service | sudo tee /etc/systemd/system/inventory.service
sudo systemctl daemon-reload
sudo systemctl enable --now inventory
```

When moving to a new folder, stop the service first and
copy `inventory.db`, `databases/`, `static/uploads/` and `.env` from the old folder.

## WLED (pick-to-light)

Copy `wled_config.example.json` to `wled_config.json` and enter your WLED controllers, or add them in the
app under „💡 WLED“. `wled_config.json` is not tracked by git, so changes on the server survive `git pull`.
A location uses a controller via „Ort bearbeiten“ (controller, start LED, number of LEDs).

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
3. Create a python virtual environment with ```python3 -m venv .venv```
4. Activate the virtual environment with ```source .venv/bin/activate```
5. Install the needed python libraries with ```pip3 install -r requirements.txt```
6. Create a sample database with ```python3 init_db.py``` (only for a new installation: it deletes all existing tables)
7. Put a `SECRET_KEY=<random string>` line into `.env` (e.g. from `python3 -c 'import secrets; print(secrets.token_hex(32))'`)
8. Start the web app with ```python3 app.py``` (set `FLASK_DEBUG=1` for the debug mode; it is off by default because the debugger would be reachable from the network)

## HTTPS

`app.py` starts with HTTPS when `cert.pem` and `key.pem` are next to it, otherwise with plain HTTP.
HTTPS is needed for the QR scanner: browsers only allow camera access on HTTPS pages (or `localhost`).
A self-signed certificate works, but every device shows a warning first and iOS sometimes still blocks
the camera. A small local certificate authority with [mkcert](https://github.com/FiloSottile/mkcert) avoids that.

On the Raspberry Pi, in the `inventory` folder:

```bash
sudo apt install mkcert
mkcert -install                       # creates the local CA once
mkcert -cert-file cert.pem -key-file key.pem raspi500.local localhost 127.0.0.1 <IP of the Pi>
```

The certificate must name the host you type in the browser (`raspi500.local` and/or the IP), otherwise
the browser still warns. Restart the app afterwards. mkcert certificates are valid for about two years;
renew them with the same command.

Then trust the CA on every device that opens the app. The CA certificate is `rootCA.pem` in the folder
printed by `mkcert -CAROOT`. Copy only `rootCA.pem`, never `rootCA-key.pem` (with that key anyone can
issue certificates your devices trust).

* **Android:** Settings → Security → Encryption & credentials → Install a certificate → CA certificate.
* **iOS/iPadOS:** send the file to the device (e.g. AirDrop or mail) and install the profile under
  Settings → General → VPN & Device Management, then enable it under
  Settings → General → About → Certificate Trust Settings.
* **Linux/macOS/Windows:** install it into the system or browser certificate store
  (or install mkcert there and run `CAROOT=<folder with rootCA.pem> mkcert -install`).
* **Labelwerk:** start the print server with `--inventory-cert rootCA.pem` (path to the copied file);
  `--inventory-insecure` is then no longer needed.

## Running as a service / moving the installation

`app.py` reads `inventory.db`, `databases/`, `static/uploads/`, `.env` and the certificates from its own
folder, no matter from which directory it is started. On start it prints which database it uses and how many
items and locations it contains, e.g. `📦 Datenbank /home/pi/…/inventory.db: 84 Artikel, 12 Orte`.
A missing database is reported instead of silently creating an empty one.

To keep the data somewhere else, set it in `.env` (relative paths count from the folder of `app.py`):

```
INVENTORY_DB=/home/pi/daten/inventory.db
INVENTORY_DB_FOLDER=/home/pi/daten/databases
```

`deploy/inventory.service` is an example systemd unit. When moving to a new folder, stop the service first and
copy `inventory.db`, `databases/`, `static/uploads/`, `.env`, `cert.pem` and `key.pem` from the old folder.

## WLED (pick-to-light)

Copy `wled_config.example.json` to `wled_config.json` and enter your WLED controllers, or add them in the
app under „💡 WLED“. `wled_config.json` is not tracked by git, so changes on the server survive `git pull`.
A location uses a controller via „Ort bearbeiten“ (controller, start LED, number of LEDs).

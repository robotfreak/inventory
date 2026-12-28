import sqlite3
import re
import os
import base64
import json
from flask import Flask, render_template, request, url_for, flash, redirect, send_file, jsonify
import qrcode
from io import BytesIO
from dotenv import load_dotenv
from PIL import Image, ImageDraw, ImageFont
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.utils import secure_filename
import time
import uuid
import secrets
import requests
import threading
from urllib.parse import urlencode, quote

# Neues SDK
from google import genai
from google.genai import types

# Alle Pfade relativ zum Programmordner, nicht zum Arbeitsverzeichnis.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, '.env')) # .env neben app.py laden

def _path_from_env(name, default):
    """Pfad aus .env/Umgebung; relative Angaben gelten ab dem Programmordner."""
    value = os.getenv(name)
    if not value:
        return default
    return os.path.join(BASE_DIR, os.path.expanduser(value))

# Hauptdatenbank und Ordner für weitere Datenbanken, in .env überschreibbar:
#   INVENTORY_DB=/srv/inventory/inventory.db
#   INVENTORY_DB_FOLDER=/srv/inventory/databases
MAIN_DB = _path_from_env('INVENTORY_DB', os.path.join(BASE_DIR, 'inventory.db'))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'static', 'uploads')
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

# Erlaubte Dateiendungen für Uploads (wird serverseitig geprüft)
ALLOWED_DATASHEET = {'pdf'}
ALLOWED_IMAGE = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

app = Flask(__name__)
# Hinter Caddy: Schema (https) und Adresse des Browsers aus den Headern übernehmen, die Caddy setzt
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)
_secret = os.getenv('SECRET_KEY')
if not _secret:
    print("⚠️ SECRET_KEY fehlt in .env, verwende zufälligen Schlüssel (gilt bis zum Neustart)")
    _secret = secrets.token_hex(32)
app.config['SECRET_KEY'] = _secret
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['DB_FOLDER'] = _path_from_env('INVENTORY_DB_FOLDER', os.path.join(BASE_DIR, 'databases'))
app.config['MAX_CONTENT_LENGTH'] = 64 * 1024 * 1024  # 64 MB pro Anfrage (mehrere Handyfotos beim Box-Scan)

os.makedirs(app.config['DB_FOLDER'], exist_ok=True)

def get_db_connection(db_path=MAIN_DB):
    # Erlaubt dynamische Pfade (für externe DBs).
    # mode=rw: eine fehlende Datei ist ein Fehler, statt still eine leere DB anzulegen.
    conn = sqlite3.connect(f"file:{quote(os.path.abspath(db_path))}?mode=rw", uri=True)
    conn.row_factory = sqlite3.Row
    return conn

def get_all_databases():
    """Gibt eine Liste aller verfügbaren Datenbanken zurück."""
    dbs = [{'id': 'local', 'name': '🏠 Hauptlager (Server)', 'path': MAIN_DB}]
    
    # Suche im DB-Ordner nach weiteren .db Dateien
    for f in os.listdir(app.config['DB_FOLDER']):
        if f.endswith('.db'):
            # Name aus Dateiname ableiten (z.B. peter.db -> Peter)
            name = f.replace('.db', '').replace('_', ' ').title()
            # Optional: Man könnte Metadaten in einer JSON speichern für schönere Namen
            dbs.append({
                'id': f,
                'name': f"📦 {name}",
                'path': os.path.join(app.config['DB_FOLDER'], f)
            })
    return dbs

def resolve_db(db_id):
    """DB-ID (z.B. 'local' oder 'peter.db') auf einen Pfad abbilden.
    Nur bekannte Datenbanken, damit keine fremden Pfade geöffnet werden."""
    for d in get_all_databases():
        if d['id'] == db_id:
            return d['path']
    return None

def save_upload(field, allowed):
    """Datei aus request.files[field] speichern, Dateiname oder None zurückgeben.
    Prüft die Endung und stellt ein Präfix voran, damit gleichnamige Dateien
    anderer Artikel nicht überschrieben werden."""
    file = request.files.get(field)
    if not file or not file.filename:
        return None
    filename = secure_filename(file.filename)
    ext = filename.rsplit('.', 1)[-1].lower() if '.' in filename else ''
    if not filename or ext not in allowed:
        flash(f'{file.filename}: Dateityp nicht erlaubt (erlaubt: {", ".join(sorted(allowed))})')
        return None
    filename = f"{uuid.uuid4().hex[:8]}_{filename}"
    file.save(os.path.join(app.config['UPLOAD_FOLDER'], filename))
    return filename

def has_column(conn, table, column):
    """Prüft, ob eine Spalte existiert (ältere/neuere DBs haben z.B. kein wled_ip mehr)."""
    return any(r['name'] == column for r in conn.execute(f'PRAGMA table_info({table})'))

def get_categories(conn):
    return conn.execute('SELECT * FROM categories ORDER BY name').fetchall()

def get_locations(conn):
    # Einfache Liste aller Locations laden
    locs = conn.execute('SELECT * FROM locations ORDER BY name').fetchall()
    
    # Mapping ID -> Name aufbauen
    loc_map = {l['id']: l for l in locs}
    
    result = []
    for l in locs:
        # Pfad aufbauen (z.B. "Regal A > Box 3")
        path = l['name']
        parent_id = l['parent_id']
        # Rekursion vermeiden (max 5 Ebenen zur Sicherheit)
        depth = 0
        while parent_id and parent_id in loc_map and depth < 5:
            parent = loc_map[parent_id]
            path = parent['name'] + " > " + path
            parent_id = parent['parent_id']
            depth += 1
            
        # Wir modifizieren das dict nicht direkt, sondern bauen ein neues Objekt
        l_dict = dict(l)
        l_dict['full_path'] = path
        result.append(l_dict)
        
    # Sortieren nach vollem Pfad
    return sorted(result, key=lambda x: x['full_path'])

# --- WLED Logic ---
# Controller stehen in wled_config.json (Pfad per WLED_CONFIG in .env änderbar):
#   {"controllers": [{"id": 1, "name": "WLED1", "ip": "192.168.1.70", "color": "#1c71d8", "duration": 5}, ...]}
# Ein Lagerort verweist über locations.wled_id darauf. Ältere DBs mit locations.wled_ip gehen weiterhin.
WLED_CONFIG = _path_from_env('WLED_CONFIG', os.path.join(BASE_DIR, 'wled_config.json'))

def load_wled_controllers():
    """Controller aus wled_config.json als {id: controller}. Wird bei jedem Aufruf gelesen,
    damit Änderungen ohne Neustart greifen."""
    try:
        with open(WLED_CONFIG, encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"❌ {WLED_CONFIG} nicht lesbar: {e}")
        return {}
    return {c['id']: c for c in data.get('controllers', []) if 'id' in c and c.get('ip')}

def save_wled_controllers(controllers):
    """Controller-Liste in wled_config.json schreiben (atomar, andere Schlüssel bleiben erhalten)."""
    data = {}
    try:
        with open(WLED_CONFIG, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        pass
    data['controllers'] = sorted(controllers, key=lambda c: c['id'])
    tmp = WLED_CONFIG + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.replace(tmp, WLED_CONFIG)

HOST_RE = re.compile(r'^[A-Za-z0-9.\-:\[\]]{1,253}$')
COLOR_RE = re.compile(r'^#[0-9A-Fa-f]{6}$')

def hex_to_rgb(value, default=(255, 0, 0)):
    try:
        v = value.lstrip('#')
        return [int(v[i:i + 2], 16) for i in (0, 2, 4)]
    except (AttributeError, ValueError, IndexError):
        return list(default)

def wled_target(loc, controllers):
    """WLED-Ziel eines Ortes (dict) als dict mit ip/color/duration, oder None."""
    ctrl = controllers.get(loc.get('wled_id')) if loc.get('wled_id') is not None else None
    if ctrl:
        return {'ip': ctrl['ip'], 'color': hex_to_rgb(ctrl.get('color')),
                'duration': ctrl.get('duration') or 5, 'name': ctrl.get('name', '')}
    if loc.get('wled_ip'):
        return {'ip': loc['wled_ip'], 'color': [255, 0, 0], 'duration': 5, 'name': ''}
    return None

def wled_blink(ip, start, count, color=(255, 0, 0), duration=5):
    try:
        url = f"http://{ip}/json/state"
        # Segment 0 setzen: Farbe des Controllers, volle Helligkeit
        payload = {
            "seg": [
                {"id": 0, "start": start, "stop": start + count, "col": [list(color)], "fx": 0, "sx": 128, "ix": 128, "bri": 255}
            ],
            "on": True,
            "bri": 255
        }
        print(f"💡 WLED {ip}: Flash LEDs {start}-{start+count}")
        requests.post(url, json=payload, timeout=2)
        
        time.sleep(duration)
        
        # Aus
        requests.post(url, json={"on": False}, timeout=2)
    except Exception as e:
        print(f"❌ WLED Error: {e}")

@app.route('/databases', methods=['GET', 'POST'])
def databases():
    if request.method == 'POST':
        if 'db_file' in request.files:
            file = request.files['db_file']
            filename = secure_filename(file.filename or '')
            if filename.endswith('.db'):
                file.save(os.path.join(app.config['DB_FOLDER'], filename))
                flash(f'Datenbank {filename} hochgeladen!')
            else:
                flash('Nur .db-Dateien erlaubt.')
        elif 'delete' in request.form:
            filename = request.form['delete']
            # Nur externe Datenbanken aus databases/ löschen, nie das Hauptlager
            path = resolve_db(filename) if filename != 'local' else None
            if path and os.path.exists(path):
                os.remove(path)
                flash(f'Datenbank {filename} gelöscht.')
            else:
                flash('Datenbank nicht gefunden.')
                
    dbs = get_all_databases()
    # Lokale DB rausfiltern für die Verwaltung (man soll sich nicht selbst löschen)
    managed_dbs = [d for d in dbs if d['id'] != 'local']
    
    return render_template('databases.html', databases=managed_dbs)

@app.route('/api/flash/<int:location_id>', methods=['POST'])
def api_flash(location_id):
    db_path = resolve_db(request.args.get('db', 'local'))
    if not db_path:
        return jsonify({'success': False, 'msg': 'Datenbank unbekannt'})
    conn = get_db_connection(db_path)
    loc = conn.execute('SELECT * FROM locations WHERE id = ?', (location_id,)).fetchone()
    conn.close()
    
    if not loc: return jsonify({'success': False, 'msg': 'Ort unbekannt'})
    loc = dict(loc)
    target = wled_target(loc, load_wled_controllers())
    if not target: return jsonify({'success': False, 'msg': 'Kein WLED'})
    
    # Default Werte
    idx = loc.get('led_index') or 0
    cnt = loc.get('led_count') or 10
    
    threading.Thread(target=wled_blink, args=(target['ip'], idx, cnt, target['color'], target['duration'])).start()
    return jsonify({'success': True})

# --- Gemini Vision V2 ---
def identify_image_with_ai(image_data):
    api_key = os.getenv('GOOGLE_API_KEY')
    if not api_key:
        return {"error": "API Key fehlt in .env"}
    
    model_name = 'gemini-2.5-flash'
    try:
        client = genai.Client(api_key=api_key)
        
        prompt = """
        Analyze this image of an electronic component.
        Return ONLY a JSON object with these keys:
        - name: Technical name (e.g. 'Resistor 10k 1/4W')
        - description: Brief details (markings, etc.)
        - quantity: Estimated count (integer, default 1)
        - category_hint: Category name (e.g. 'Resistors', 'Microcontrollers')
        """
        
        img = Image.open(BytesIO(image_data))
        
        response = client.models.generate_content(
            model=model_name,
            contents=[prompt, img],
            config=types.GenerateContentConfig(
                response_mime_type='application/json'
            )
        )
        
        if not response.text:
             return {"error": "Leere Antwort von AI"}
             
        data = json.loads(response.text)
        return data
        
    except Exception as e:
        return {"error": f"AI Error mit Modell {model_name}: {str(e)}"}

# --- Box-Scan: Inhalt einer Lagerbox per Foto erfassen ---
GEMINI_MODEL = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
SCAN_MAX_PX = 2000      # längste Bildkante; Aufdrucke müssen lesbar bleiben
SCAN_MAX_IMAGES = 6

SCAN_SCHEMA = {
    'type': 'OBJECT',
    'properties': {
        'items': {
            'type': 'ARRAY',
            'items': {
                'type': 'OBJECT',
                'properties': {
                    'name': {'type': 'STRING', 'description': 'Kurzer Artikelname, z.B. "Widerstand 10k 0,25W" oder "NE555 Timer"'},
                    'marking': {'type': 'STRING', 'description': 'Wörtlich abgelesener Aufdruck/Etikettentext, sonst leer'},
                    'quantity': {'type': 'INTEGER'},
                    'quantity_estimated': {'type': 'BOOLEAN', 'description': 'true, wenn die Menge geschätzt oder vom Etikett übernommen ist'},
                    'category': {'type': 'STRING', 'description': 'Exakt ein Name aus der Kategorienliste, sonst leer'},
                    'existing_item_id': {'type': 'INTEGER', 'nullable': True, 'description': 'ID eines bereits vorhandenen Artikels, wenn es derselbe ist'},
                    'confidence': {'type': 'NUMBER', 'description': '0 bis 1'},
                    'notes': {'type': 'STRING'},
                },
                'required': ['name', 'quantity', 'quantity_estimated', 'confidence'],
            },
        },
    },
    'required': ['items'],
}

def scan_prompt(location, categories, existing):
    cats = ', '.join(c['name'] for c in categories) or '(keine)'
    known = '\n'.join(f"- ID {i['id']}: {i['name']} (Menge {i['quantity']}{', ' + i['sub_location'] if i['sub_location'] else ''})"
                      for i in existing) or '- (Box ist bisher leer)'
    return f"""Du hilfst bei der Inventur einer Elektronik-Werkstatt.
Die Fotos zeigen den Inhalt der Lagerbox "{location['name']}" ({location['description'] or 'ohne Beschreibung'}).
Darin liegen meist beschriftete Tütchen, Gurtabschnitte oder Schachteln.

Aufgabe: Liste JEDEN unterscheidbaren Artikel als eigenen Eintrag.
- Lies Etiketten und Aufdrucke wörtlich ab (Feld "marking") und leite den Namen daraus ab.
  Das Etikett ist wichtiger als das Aussehen.
- Was du nicht lesen kannst, beschreibe vorsichtig (z.B. "Widerstände, Wert unlesbar") mit niedriger confidence.
- Menge: bis etwa 20 Stück zählen. Steht die Menge auf dem Etikett, nimm sie und setze quantity_estimated=true.
  Sonst schätzen und quantity_estimated=true.
- Gleiche Teile auf mehreren Fotos nur einmal aufführen.
- Kategorie: exakt einer dieser Namen oder leer: {cats}
- Diese Artikel sind schon in der Box eingetragen. Ist ein Teil darunter, setze existing_item_id:
{known}
Erfinde nichts, was nicht zu sehen ist."""

def prepare_scan_image(data):
    """Bild drehen (EXIF), auf SCAN_MAX_PX verkleinern, als JPEG-Bytes zurückgeben."""
    from PIL import ImageOps
    img = ImageOps.exif_transpose(Image.open(BytesIO(data)))
    img = img.convert('RGB')
    img.thumbnail((SCAN_MAX_PX, SCAN_MAX_PX))
    out = BytesIO()
    img.save(out, 'JPEG', quality=88)
    return out.getvalue()

def scan_box_with_ai(images, prompt):
    """Fotos an Gemini schicken; gibt (liste, fehler) zurück."""
    api_key = os.getenv('GOOGLE_API_KEY')
    if not api_key:
        return None, 'GOOGLE_API_KEY fehlt in .env'
    try:
        client = genai.Client(api_key=api_key)
        parts = [prompt] + [types.Part.from_bytes(data=b, mime_type='image/jpeg') for b in images]
        response = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=parts,
            config=types.GenerateContentConfig(
                response_mime_type='application/json',
                response_schema=SCAN_SCHEMA,
                temperature=0.1,
            ),
        )
        data = json.loads(response.text or '{}')
        items = data.get('items', []) if isinstance(data, dict) else data
        return [i for i in items if isinstance(i, dict) and i.get('name')], None
    except Exception as e:
        return None, f'KI-Fehler ({GEMINI_MODEL}): {e}'

def to_int(value, default=0):
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default

@app.route('/locations/<int:id>/scan', methods=('GET', 'POST'))
def scan_location(id):
    conn = get_db_connection()
    location = conn.execute('SELECT * FROM locations WHERE id = ?', (id,)).fetchone()
    if not location:
        conn.close()
        return "Location not found", 404
    categories = get_categories(conn)
    existing = conn.execute('SELECT id, name, quantity, sub_location FROM items WHERE location_id = ? ORDER BY name', (id,)).fetchall()
    conn.close()

    if request.method == 'GET':
        return render_template('scan_box.html', location=location)

    files = [f for f in request.files.getlist('images') if f and f.filename][:SCAN_MAX_IMAGES]
    if not files:
        flash('Bitte mindestens ein Foto auswählen.')
        return redirect(url_for('scan_location', id=id))
    try:
        images = [prepare_scan_image(f.read()) for f in files]
    except Exception as e:
        flash(f'Bild nicht lesbar: {e}')
        return redirect(url_for('scan_location', id=id))

    found, error = scan_box_with_ai(images, scan_prompt(location, categories, existing))
    if error:
        flash(error)
        return redirect(url_for('scan_location', id=id))

    cat_by_name = {c['name'].lower(): c['id'] for c in categories}
    existing_by_id = {i['id']: dict(i) for i in existing}
    rows = []
    for f in found:
        ex = existing_by_id.get(f.get('existing_item_id'))
        conf = f.get('confidence')
        rows.append({
            'name': f.get('name', '').strip(),
            'marking': (f.get('marking') or '').strip(),
            'quantity': to_int(f.get('quantity'), 1),
            'estimated': bool(f.get('quantity_estimated')),
            'category_id': cat_by_name.get((f.get('category') or '').lower()),
            'existing': ex,
            'confidence': conf if isinstance(conf, (int, float)) else None,
            'notes': (f.get('notes') or '').strip(),
        })
    rows.sort(key=lambda r: (r['existing'] is None, -(r['confidence'] or 0)))
    return render_template('scan_review.html', location=location, rows=rows,
                           categories=categories, model=GEMINI_MODEL)

@app.route('/locations/<int:id>/scan/apply', methods=('POST',))
def scan_apply(id):
    conn = get_db_connection()
    if not conn.execute('SELECT 1 FROM locations WHERE id = ?', (id,)).fetchone():
        conn.close()
        return "Location not found", 404
    created = updated = 0
    for n in range(to_int(request.form.get('row_count'))):
        if not request.form.get(f'use_{n}'):
            continue
        name = request.form.get(f'name_{n}', '').strip()
        qty = to_int(request.form.get(f'quantity_{n}'))
        existing_id = request.form.get(f'existing_{n}')
        if existing_id and request.form.get(f'mode_{n}') == 'update':
            cur = conn.execute('UPDATE items SET quantity = ? WHERE id = ? AND location_id = ?', (qty, existing_id, id))
            updated += cur.rowcount
        elif name:
            notes = request.form.get(f'notes_{n}', '').strip()
            conn.execute('INSERT INTO items (name, category_id, location_id, sub_location, quantity, min_quantity, notes) VALUES (?, ?, ?, ?, ?, 0, ?)',
                         (name, request.form.get(f'category_{n}') or None, id,
                          request.form.get(f'sub_location_{n}', '').strip(), qty, notes))
            created += 1
    conn.commit()
    conn.close()
    flash(f'{created} Artikel angelegt, {updated} Mengen aktualisiert.')
    return redirect(url_for('index', location_id=id))

@app.route('/')
def index():
    # Neue Parameter
    current_db = request.args.get('db', 'local') # Default: Hauptlager
    
    # DB Liste laden
    all_dbs = get_all_databases()
    # Prüfen, ob gewählte DB existiert
    active_db_info = next((d for d in all_dbs if d['id'] == current_db), all_dbs[0])

    search = request.args.get('q', '')
    category_id = request.args.get('category_id', '')
    location_id = request.args.get('location_id', '')
    low_stock = request.args.get('low_stock', '')
    sort_by = request.args.get('sort', 'location') # Default: nach Ort sortieren
    order = request.args.get('order', 'asc')

    # Query bauen (gilt für jede DB)
    query = """
    SELECT i.*, c.name as category_name, l.name as location_name, {wled_cols}
    FROM items i
    LEFT JOIN categories c ON i.category_id = c.id
    LEFT JOIN locations l ON i.location_id = l.id
    WHERE 1=1
    """
    params = []
    
    if search:
        query += " AND (i.name LIKE ? OR i.sub_location LIKE ?)"
        params.extend([f'%{search}%', f'%{search}%'])
    if category_id and current_db != 'all': # Filter nur wenn nicht global
        query += " AND i.category_id = ?"
        params.append(category_id)
    if location_id and current_db != 'all': # Filter nur wenn nicht global
        query += " AND i.location_id = ?"
        params.append(location_id)
    if low_stock:
        query += " AND i.quantity <= i.min_quantity"

    # Sortierung (SQL String bauen)
    sort_sql = "l.name, i.sub_location, i.name" # Default fallback
    if sort_by == 'name': sort_sql = "i.name"
    elif sort_by == 'category': sort_sql = "c.name"
    elif sort_by == 'location': sort_sql = "l.name, i.sub_location"
    elif sort_by == 'quantity': sort_sql = "i.quantity"
    elif sort_by == 'sub_location': sort_sql = "i.sub_location"
    
    if order == 'desc': sort_sql += " DESC"
    else: sort_sql += " ASC"
    
    query += f" ORDER BY {sort_sql}"
    
    final_items = []
    
    # Entscheiden: Nur eine DB oder ALLE durchsuchen?
    dbs_to_query = []
    if current_db == 'all':
        dbs_to_query = all_dbs
    else:
        dbs_to_query = [active_db_info]
        
    # --- SUCHE AUSFÜHREN ---
    categories = []
    locations = []
    
    controllers = load_wled_controllers()
    for db_info in dbs_to_query:
        try:
            conn = get_db_connection(db_info['path'])
            
            # Daten holen
            # wled_ip/wled_id gibt es nicht in jeder DB; dann NULL, damit die Abfrage nicht scheitert
            wled_cols = ', '.join(f'l.{c}' if has_column(conn, 'locations', c) else f'NULL AS {c}'
                                  for c in ('wled_ip', 'wled_id'))
            items = conn.execute(query.format(wled_cols=wled_cols), params).fetchall()
            
            # Zusatzinfos für Filter (nur von aktiver DB laden, sonst Chaos)
            if db_info['id'] == current_db or len(dbs_to_query) == 1:
                categories = get_categories(conn)
                # Locations mit Pfaden
                all_locs = get_locations(conn)
                locations = all_locs
                # Map für Pfad-Ersetzung
                loc_path_map = {l['id']: l['full_path'] for l in all_locs}
            else:
                # Bei globaler Suche brauchen wir trotzdem die Pfade für die Anzeige
                all_locs_temp = get_locations(conn)
                loc_path_map = {l['id']: l['full_path'] for l in all_locs_temp}

            # Items verarbeiten
            for item in items:
                i_dict = dict(item)
                # Pfad ersetzen
                if i_dict['location_id'] in loc_path_map:
                    i_dict['location_name'] = loc_path_map[i_dict['location_id']]
                
                # DB-Herkunft markieren
                i_dict['_db_id'] = db_info['id']
                i_dict['_db_name'] = db_info['name']
                i_dict['has_wled'] = wled_target(i_dict, controllers) is not None
                
                final_items.append(i_dict)
                
            conn.close()
        except Exception as e:
            print(f"❌ Fehler beim Lesen von {db_info['name']} ({db_info['path']}): {e}")
            flash(f"Fehler beim Lesen von {db_info['name']} ({db_info['path']}): {e}")
            # Fehlerhaftes DB überspringen, aber weitermachen
            continue

    # Wenn wir über ALLE gesucht haben, müssen wir das Ergebnis in Python sortieren,
    # da SQL nur pro DB sortiert hat.
    if len(dbs_to_query) > 1:
        reverse = (order == 'desc')
        # Mapping Sort-Key
        key_func = lambda x: (x['location_name'] or '', x['sub_location'] or '', x['name']) # Default
        if sort_by == 'name': key_func = lambda x: x['name'].lower()
        elif sort_by == 'quantity': key_func = lambda x: x['quantity']
        # ... weitere Sortierungen hier ergänzen bei Bedarf
        
        final_items.sort(key=key_func, reverse=reverse)

    return render_template('index.html', items=final_items, categories=categories, locations=locations,
                           search=search, current_cat=category_id, current_loc=location_id, low_stock=low_stock,
                           sort=sort_by, order=order, 
                           all_dbs=all_dbs, current_db=current_db, # Neu
                           now=time.time())

@app.route('/item/<int:id>')
def item_detail(id):
    db_id = request.args.get('db', 'local')
    
    db_path = resolve_db(db_id)
    if not db_path:
        return "Datenbank nicht gefunden", 404

    conn = get_db_connection(db_path)
    # Join mit Locations und Categories
    query = """
    SELECT i.*, c.name as category_name, l.name as location_name, l.parent_id 
    FROM items i
    LEFT JOIN categories c ON i.category_id = c.id
    LEFT JOIN locations l ON i.location_id = l.id
    WHERE i.id = ?
    """
    item = conn.execute(query, (id,)).fetchone()
    
    # Für Pfad
    if item and item['location_id']:
        # Locations laden für Pfad
        all_locs = get_locations(conn) # Diese Funktion nutzt intern conn, also OK
        loc_map = {l['id']: l['full_path'] for l in all_locs}
        
        # Item erweitern (read-only dict -> neues dict)
        item_dict = dict(item)
        if item['location_id'] in loc_map:
            item_dict['location_name'] = loc_map[item['location_id']]
        item = item_dict # überschreiben

    conn.close()
    if not item: return "Item not found", 404
    return render_template('item_detail.html', item=item, db_id=db_id)

@app.route('/create', methods=('GET', 'POST'))
def create():
    conn = get_db_connection()
    categories = get_categories(conn)
    locations = get_locations(conn)
    
    if request.method == 'POST':
        name = request.form['name']
        category_id = request.form.get('category_id')
        location_id = request.form.get('location_id')
        sub_location = request.form.get('sub_location')
        quantity = request.form.get('quantity', 0)
        min_quantity = request.form.get('min_quantity', 0)
        notes = request.form.get('notes', '')
        
        datasheet = save_upload('datasheet', ALLOWED_DATASHEET)
        datasheet2 = save_upload('datasheet2', ALLOWED_DATASHEET)
        image1 = save_upload('image1', ALLOWED_IMAGE)
        image2 = save_upload('image2', ALLOWED_IMAGE)

        if not name:
            flash('Name ist Pflicht!')
        else:
            conn.execute('INSERT INTO items (name, category_id, location_id, sub_location, quantity, min_quantity, notes, datasheet, datasheet2, image1, image2) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                         (name, category_id, location_id, sub_location, quantity, min_quantity, notes, datasheet, datasheet2, image1, image2))
            conn.commit()
            conn.close()
            return redirect(url_for('index'))
    
    conn.close()
    return render_template('create.html', categories=categories, locations=locations)

@app.route('/identify', methods=('GET', 'POST'))
def identify():
    if request.method == 'POST':
        if 'image' not in request.files:
            flash('Kein Bild ausgewählt')
            return redirect(request.url)
        file = request.files['image']
        if file.filename == '':
            flash('Kein Bild ausgewählt')
            return redirect(request.url)
        if file:
            image_data = file.read()
            result = identify_image_with_ai(image_data)
            
            if result and 'error' not in result:
                conn = get_db_connection()
                categories = get_categories(conn)
                locations = get_locations(conn)
                conn.close()
                return render_template('create.html', categories=categories, locations=locations, prefill=result)
            else:
                err = result.get('error') if result else "Unbekannter Fehler"
                flash(f'Fehler: {err}')
                
    return render_template('identify.html')

# NEU: QR Scan Route
@app.route('/scan_qr')
def scan_qr():
    return render_template('scan_qr.html')

@app.route('/item/<int:id>/edit', methods=('GET', 'POST'))
def edit(id):
    conn = get_db_connection()
    item = conn.execute('SELECT * FROM items WHERE id = ?', (id,)).fetchone()
    if not item:
        conn.close()
        return "Item not found", 404
    categories = get_categories(conn)
    locations = get_locations(conn)

    if request.method == 'POST':
        name = request.form['name']
        category_id = request.form.get('category_id')
        location_id = request.form.get('location_id')
        sub_location = request.form.get('sub_location')
        quantity = request.form.get('quantity')
        min_quantity = request.form.get('min_quantity')
        notes = request.form.get('notes', '')
        
        datasheet = save_upload('datasheet', ALLOWED_DATASHEET) or item['datasheet']
        datasheet2 = save_upload('datasheet2', ALLOWED_DATASHEET) or item['datasheet2']
        image1 = save_upload('image1', ALLOWED_IMAGE) or item['image1']
        image2 = save_upload('image2', ALLOWED_IMAGE) or item['image2']

        conn.execute('UPDATE items SET name = ?, category_id = ?, location_id = ?, sub_location = ?, quantity = ?, min_quantity = ?, notes = ?, datasheet = ?, datasheet2 = ?, image1 = ?, image2 = ?'
                     ' WHERE id = ?',
                     (name, category_id, location_id, sub_location, quantity, min_quantity, notes, datasheet, datasheet2, image1, image2, id))
        conn.commit()
        conn.close()
        return redirect(url_for('item_detail', id=id))

    conn.close()
    return render_template('edit.html', item=item, categories=categories, locations=locations)

@app.route('/categories', methods=('GET', 'POST'))
def categories():
    conn = get_db_connection()
    if request.method == 'POST':
        name = request.form['name']
        parent_id = request.form.get('parent_id') or None
        if name:
            conn.execute('INSERT INTO categories (name, parent_id) VALUES (?, ?)', (name, parent_id))
            conn.commit()
            flash('Kategorie angelegt!')
    cats = conn.execute('SELECT c.*, p.name as parent_name FROM categories c LEFT JOIN categories p ON c.parent_id = p.id ORDER BY c.name').fetchall()
    conn.close()
    return render_template('categories.html', categories=cats)

@app.route('/locations', methods=('GET', 'POST'))
def locations():
    conn = get_db_connection()
    if request.method == 'POST':
        name = request.form['name']
        description = request.form.get('description', '')
        parent_id = request.form.get('parent_id') or None # Neu
        
        if name:
            conn.execute('INSERT INTO locations (name, description, parent_id) VALUES (?, ?, ?)', (name, description, parent_id))
            conn.commit()
            flash('Ort angelegt!')
            return redirect(url_for('locations')) # Redirect wichtig, um POST-Resubmit zu verhindern
            
    # Wir brauchen eine Liste mit counts UND pfaden.
    # Da get_locations() die Pfade baut, nutzen wir das und joinen den count dazu.
    
    # 1. Alle Locations mit Pfaden
    all_locs = get_locations(conn)
    
    # 2. Counts holen
    counts = conn.execute('SELECT location_id, COUNT(id) as cnt FROM items GROUP BY location_id').fetchall()
    count_map = {row['location_id']: row['cnt'] for row in counts}
    controllers = load_wled_controllers()
    
    # 3. Mergen
    for l in all_locs:
        l['item_count'] = count_map.get(l['id'], 0)
        l['has_wled'] = wled_target(l, controllers) is not None
        
    conn.close()
    return render_template('locations.html', locations=all_locs, now=time.time())

@app.route('/locations/<int:id>/edit', methods=('GET', 'POST'))
def edit_location(id):
    conn = get_db_connection()
    location = conn.execute('SELECT * FROM locations WHERE id = ?', (id,)).fetchone()
    all_locs = get_locations(conn)

    if request.method == 'POST':
        name = request.form['name']
        description = request.form.get('description', '')
        
        # WLED Fields
        wled_ip = request.form.get('wled_ip')
        wled_id = request.form.get('wled_id') or None
        led_index = request.form.get('led_index', 0)
        led_count = request.form.get('led_count', 10)
        parent_id = request.form.get('parent_id') or None
        
        # Rekursion vermeiden: nicht sich selbst als parent setzen
        if parent_id and int(parent_id) == id:
            parent_id = None

        if name:
            fields = {'name': name, 'description': description, 'parent_id': parent_id}
            # WLED-Felder nur schreiben, wenn die DB sie noch hat
            for col, val in (('wled_ip', wled_ip), ('wled_id', wled_id), ('led_index', led_index), ('led_count', led_count)):
                if col in request.form and has_column(conn, 'locations', col):
                    fields[col] = val
            sets = ', '.join(f'{col} = ?' for col in fields)
            conn.execute(f'UPDATE locations SET {sets} WHERE id = ?', (*fields.values(), id))
            conn.commit()
            flash('Ort aktualisiert!')
            conn.close()
            return redirect(url_for('locations'))

    has_wled_ip = has_column(conn, 'locations', 'wled_ip')
    has_wled_id = has_column(conn, 'locations', 'wled_id')
    conn.close()
    controllers = sorted(load_wled_controllers().values(), key=lambda c: c['id'])
    return render_template('edit_location.html', location=location, all_locations=all_locs,
                           has_wled_ip=has_wled_ip, has_wled_id=has_wled_id, controllers=controllers)

# --- WLED Admin ---
@app.route('/wled', methods=('GET', 'POST'))
def wled_admin():
    controllers = load_wled_controllers()
    if request.method == 'POST':
        action = request.form.get('action')
        try:
            cid = int(request.form.get('id') or 0)
        except ValueError:
            cid = 0
        if action == 'save':
            name = request.form.get('name', '').strip()
            ip = request.form.get('ip', '').strip()
            color = request.form.get('color', '#ff0000').strip()
            try:
                duration = int(request.form.get('duration') or 5)
            except ValueError:
                duration = 0
            if not HOST_RE.match(ip):
                flash('Ungültige IP-Adresse oder Hostname.')
            elif not COLOR_RE.match(color):
                flash('Ungültige Farbe (Format #rrggbb).')
            elif not 1 <= duration <= 60:
                flash('Dauer muss zwischen 1 und 60 Sekunden liegen.')
            else:
                if not cid:
                    cid = max(controllers, default=0) + 1
                entry = dict(controllers.get(cid, {}))  # unbekannte Felder behalten
                entry.update({'id': cid, 'name': name or f'WLED{cid}', 'ip': ip,
                              'color': color.lower(), 'duration': duration})
                controllers[cid] = entry
                save_wled_controllers(list(controllers.values()))
                flash(f'Controller {entry["name"]} gespeichert.')
        elif action == 'delete' and cid in controllers:
            used = wled_usage().get(cid, 0)
            if used:
                flash(f'{controllers[cid]["name"]} wird noch von {used} Ort(en) benutzt. Erst dort einen anderen Controller wählen.')
            else:
                name = controllers.pop(cid)['name']
                save_wled_controllers(list(controllers.values()))
                flash(f'Controller {name} gelöscht.')
        elif action == 'test' and cid in controllers:
            c = controllers[cid]
            threading.Thread(target=wled_blink, args=(c['ip'], 0, 10, hex_to_rgb(c.get('color')),
                                                      c.get('duration') or 5)).start()
            flash(f'Test an {c["name"]} ({c["ip"]}) gesendet: LEDs 0–9.')
        return redirect(url_for('wled_admin'))

    usage = wled_usage()
    rows = [dict(c, used=usage.get(c['id'], 0)) for c in sorted(controllers.values(), key=lambda c: c['id'])]
    return render_template('wled_admin.html', controllers=rows, config_path=WLED_CONFIG)

def wled_usage():
    """Anzahl Orte je Controller-ID in der Hauptdatenbank."""
    try:
        conn = get_db_connection()
        try:
            if not has_column(conn, 'locations', 'wled_id'):
                return {}
            rows = conn.execute('SELECT wled_id, COUNT(*) AS n FROM locations WHERE wled_id IS NOT NULL GROUP BY wled_id')
            return {r['wled_id']: r['n'] for r in rows}
        finally:
            conn.close()
    except sqlite3.Error:
        return {}

# --- Labelwerk-Anbindung ---
# Labelwerk (github.com/robotfreak/labelwerk) läuft mit print_server.py auf dem Rechner am Drucker.
# Der Link wird im Browser geöffnet, deshalb ist localhost dort der eigene Rechner.
LABELWERK_URL = os.getenv('LABELWERK_URL', 'http://localhost:8765')

def location_payloads(conn, only_id=None, max_items=20):
    """Lagerorte mit Pfad, übergeordnetem Ort und Artikelnamen für Labels."""
    locs = get_locations(conn)
    by_id = {l['id']: l for l in locs}
    items = {}
    for r in conn.execute('SELECT location_id, name FROM items WHERE location_id IS NOT NULL ORDER BY name'):
        items.setdefault(r['location_id'], []).append(r['name'])
    out = []
    for l in locs:
        if only_id is not None and l['id'] != only_id:
            continue
        parent = by_id.get(l['parent_id'])
        names = items.get(l['id'], [])
        out.append({
            'id': l['id'],
            'name': l['name'],
            'description': l['description'] or '',
            'full_path': l['full_path'],
            'parent_path': parent['full_path'] if parent else '',
            'item_count': len(names),
            'items': names[:max_items],
        })
    return out

@app.route('/api/locations')
def api_locations():
    conn = get_db_connection()
    try:
        data = location_payloads(conn)
    finally:
        conn.close()
    return jsonify(data)

@app.route('/labelwerk/<int:id>')
def labelwerk_label(id):
    conn = get_db_connection()
    try:
        data = location_payloads(conn, only_id=id, max_items=12)
    finally:
        conn.close()
    if not data:
        return "Location not found", 404
    loc = data[0]
    params = {
        'tpl': 'box',
        'id': loc['name'],
        'dbid': loc['id'],
        'title': loc['description'],
        'items': '\n'.join(loc['items']),
        'loc': loc['parent_path'],
    }
    return redirect(LABELWERK_URL.rstrip('/') + '/?' + urlencode(params))

# --- E-Reihen Generator ---
E_SERIES = {
    'E3': [10, 22, 47],
    'E6': [10, 15, 22, 33, 47, 68],
    'E12': [10, 12, 15, 18, 22, 27, 33, 39, 47, 56, 68, 82],
    'E24': [10, 11, 12, 13, 15, 16, 18, 20, 22, 24, 27, 30, 33, 36, 39, 43, 47, 51, 56, 62, 68, 75, 82, 91]
}
def generate_e_series_values(series_name, min_val, max_val):
    base_values = E_SERIES.get(series_name, [])
    values = []
    import math
    if min_val <= 0: min_val = 1 
    start_exp = int(math.floor(math.log10(min_val))) - 1
    end_exp = int(math.floor(math.log10(max_val))) + 1
    for exp in range(start_exp, end_exp + 1):
        multiplier = 10 ** exp
        for val in base_values:
            actual_val = val * multiplier / 10.0
            actual_val = float(f"{actual_val:.10g}")
            if actual_val >= min_val and actual_val <= max_val:
                values.append(actual_val)
    return sorted(list(set(values)))

def format_value(val, unit):
    if val >= 1000000: v_str = f"{val/1000000:g}M"
    elif val >= 1000: v_str = f"{val/1000:g}k"
    else: v_str = f"{val:g}"
    return f"{v_str}{unit}"

@app.route('/bulk_create', methods=('GET', 'POST'))
def bulk_create():
    conn = get_db_connection()
    categories = get_categories(conn)
    locations = get_locations(conn)
    if request.method == 'POST':
        name_prefix = request.form['name_prefix']
        category_id = request.form.get('category_id')
        location_id = request.form.get('location_id')
        series = request.form['series']
        min_val = float(request.form['min_val'])
        max_val = float(request.form['max_val'])
        unit = request.form['unit']
        sub_loc_base = request.form.get('sub_location_base', 'Fach ')
        start_index = int(request.form.get('start_index', 1))
        default_qty = int(request.form['default_qty'])
        default_min = int(request.form['default_min'])
        values = generate_e_series_values(series, min_val, max_val)
        count = 0
        for i, val in enumerate(values):
            val_str = format_value(val, unit)
            full_name = f"{name_prefix} {val_str}"
            if start_index > 0:
                current_idx = start_index + i
                sub_loc = f"{sub_loc_base}{current_idx}"
            else:
                sub_loc = sub_loc_base
            conn.execute('INSERT INTO items (name, category_id, location_id, sub_location, quantity, min_quantity) VALUES (?, ?, ?, ?, ?, ?)',
                         (full_name, category_id, location_id, sub_loc, default_qty, default_min))
            count += 1
        conn.commit()
        flash(f'{count} Teile erfolgreich in Location ID {location_id} angelegt!')
        conn.close()
        return redirect(url_for('index'))
    conn.close()
    return render_template('bulk_create.html', categories=categories, locations=locations, e_series=E_SERIES.keys())

@app.route('/print_label')
def print_label():
    location_id = request.args.get('location_id')
    size = request.args.get('size', '50x14')
    conn = get_db_connection()
    location = conn.execute('SELECT * FROM locations WHERE id = ?', (location_id,)).fetchone()
    conn.close()
    if not location:
        return "Location not found", 404
    search_url = f"inv_loc:{location_id}" # NEU: Kurzcode
    img = qrcode.make(search_url)
    buffered = BytesIO()
    img.save(buffered, format="PNG")
    img_str = base64.b64encode(buffered.getvalue()).decode()
    return render_template('print_label.html', location=location, qr_b64=img_str, size=size)

@app.route('/download_label')
def download_label():
    location_id = request.args.get('location_id')
    size_str = request.args.get('size', '50x14') 
    fmt = request.args.get('format', 'png').lower()
    
    conn = get_db_connection()
    location = conn.execute('SELECT * FROM locations WHERE id = ?', (location_id,)).fetchone()
    conn.close()
    
    if not location:
        return "Location not found", 404

    # Wir bauen das Label im Querformat (zum Lesen)
    # Am Ende rotieren wir es für den Drucker
    if size_str == '30x14':
        w_mm, h_mm = 30, 14
        max_font_size = 35
    else: # 50x14
        w_mm, h_mm = 50, 14
        max_font_size = 45
        
    dpi = 300 
    w_px = int(w_mm * dpi / 25.4)
    h_px = int(h_mm * dpi / 25.4)
    
    img = Image.new('RGB', (w_px, h_px), color='white')
    draw = ImageDraw.Draw(img)
    
    # QR Code links
    margin = 5
    qr_size = h_px - (margin * 2)
    
    search_url = f"inv_loc:{location_id}" # NEU: Kurzcode
    qr = qrcode.make(search_url)
    qr = qr.resize((qr_size, qr_size))
    img.paste(qr, (margin, margin))
    
    # Text rechts daneben
    text_x = margin + qr_size + 15
    text_w = w_px - text_x - margin
    
    name = location['name']
    
    try:
        font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if not os.path.exists(font_path): font_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    except:
        font_path = None

    # Dynamische Schriftgröße
    font_size = max_font_size
    font = None
    
    while font_size > 10:
        if font_path:
            font = ImageFont.truetype(font_path, font_size)
        else:
            font = ImageFont.load_default()
            break
            
        bbox = draw.textbbox((0, 0), name, font=font)
        text_width = bbox[2] - bbox[0]
        if text_width <= text_w:
            break
        font_size -= 2
        
    # ID Zeile
    id_font_size = 18
    if font_path:
        font_id = ImageFont.truetype(font_path, id_font_size)
    else:
        font_id = ImageFont.load_default()
    
    draw.text((text_x, margin), name, font=font, fill='black')
    draw.text((text_x, h_px - margin - id_font_size - 5), f"ID: {location['id']}", font=font_id, fill='black')
    
    img = img.rotate(90, expand=True)
    
    img_io = BytesIO()
    
    if fmt == 'pdf':
        img.save(img_io, 'PDF', resolution=float(dpi))
        mimetype = 'application/pdf'
        filename = f"label_{location_id}_{size_str}.pdf"
    else:
        img.save(img_io, 'PNG')
        mimetype = 'image/png'
        filename = f"label_{location_id}_{size_str}.png"
        
    img_io.seek(0)
    return send_file(img_io, mimetype=mimetype, as_attachment=True, download_name=filename)

@app.route('/<int:id>/qr')
def qr_code(id):
    data = f"inventory_item:{id}" # Hier lassen wir es erstmal so
    img = qrcode.make(data)
    img_io = BytesIO()
    img.save(img_io, 'PNG')
    img_io.seek(0)
    return send_file(img_io, mimetype='image/png')

def check_main_db():
    """Beim Start melden, welche Datenbank benutzt wird und was drin ist."""
    if not os.path.exists(MAIN_DB):
        print(f"❌ Datenbank {MAIN_DB} fehlt. INVENTORY_DB in .env setzen oder init_db.py (nur für Neuinstallation).")
        return
    try:
        conn = get_db_connection()
        n_items = conn.execute('SELECT COUNT(*) FROM items').fetchone()[0]
        n_locs = conn.execute('SELECT COUNT(*) FROM locations').fetchone()[0]
        conn.close()
        print(f"📦 Datenbank {MAIN_DB}: {n_items} Artikel, {n_locs} Orte")
    except sqlite3.Error as e:
        print(f"❌ Datenbank {MAIN_DB} nicht lesbar: {e}")

if __name__ == '__main__':
    check_main_db()
    # Debug-Modus nur auf Wunsch: Der Werkzeug-Debugger wäre sonst im ganzen Netz erreichbar.
    debug = os.getenv('FLASK_DEBUG') == '1'
    # Nur HTTP und nur für diesen Rechner: HTTPS und Login übernimmt Caddy, das auf demselben Rechner davorsteht.
    host = os.getenv('INVENTORY_HOST', '127.0.0.1')
    if os.path.exists(os.path.join(BASE_DIR, 'cert.pem')):
        print("ℹ️ cert.pem wird nicht mehr benutzt, HTTPS kommt von Caddy (siehe README, Abschnitt HTTPS)")
    app.run(host=host, port=5000, debug=debug)

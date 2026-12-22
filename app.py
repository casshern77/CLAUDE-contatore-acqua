import os
import io
import re
import json
import time
import base64
import requests
from flask import Flask, request, jsonify, render_template
from PIL import Image
import psycopg

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# (modello, secondi massimi dedicati), nell'ordine di priorità.
# Il budget totale (118 s) resta sotto il timeout di gunicorn (120 s): se i primi
# tentativi consumano tempo, l'ultimo viene accorciato automaticamente.
TENTATIVI = [
    ("gemini-3.8-flash", 40),
    ("gemini-3.5-flash-lite", 40),
    ("gemini-3.6-flash", 40),
]
BUDGET_TOTALE = 118

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

PROMPT = (
    "Sei un sistema di lettura contatori idrici. Analizza questa immagine ed estrai:\n"
    "1. \"lettura\": i numeri del display del consumo, nell'ordine da sinistra a destra, "
    "solo cifre, senza spazi e senza unità di misura.\n"
    "2. \"matricola\": il numero di matricola (serial number) del contatore, "
    "di solito stampato sul quadrante o sul corpo del contatore, "
    "riportato esattamente come appare (lettere e cifre, senza spazi).\n"
    "Se un dato non è visibile o non è leggibile con certezza, metti null. "
    "Non inventare nulla. Rispondi SOLO con un oggetto JSON nel formato: "
    "{\"lettura\": \"...\", \"matricola\": \"...\"}"
)


def estrai_json(testo):
    """Estrae l'oggetto JSON dalla risposta del modello (anche se racchiuso in ```)."""
    testo = testo.strip()
    testo = re.sub(r'^```(?:json)?|```$', '', testo, flags=re.MULTILINE).strip()
    return json.loads(testo)


def pulisci(valore):
    if valore is None:
        return None
    valore = str(valore).strip().replace(" ", "")
    return valore if valore and valore.lower() != "null" else None


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/analizza', methods=['POST'])
def analizza():
    inizio = time.time()

    if 'foto' not in request.files:
        return jsonify({'errore': 'Nessuna foto ricevuta.'}), 400

    file = request.files['foto']
    if file.filename == '':
        return jsonify({'errore': 'File non valido.'}), 400

    try:
        img = Image.open(io.BytesIO(file.read()))
        # Risoluzione più alta di prima: la matricola è spesso stampata in piccolo
        img.thumbnail((1600, 1600))
        buf = io.BytesIO()
        img.convert('RGB').save(buf, format='JPEG', quality=80)
        img_b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
    except Exception as e:
        return jsonify({'errore': f'Errore elaborazione immagine: {str(e)}'}), 500

    # Se l'utente ha rifiutato una lettura precedente, la comunichiamo al modello.
    # Si accettano solo cifre (max 12) per evitare di inserire testo arbitrario nel prompt.
    errata = re.sub(r'\D', '', request.form.get('lettura_errata', ''))[:12]
    prompt = PROMPT
    if errata:
        prompt += (
            f"\nNOTA: in una lettura precedente di questa stessa immagine era stato letto "
            f"\"{errata}\", ma l'utente ha indicato che NON è corretto. "
            f"Riesamina con particolare attenzione ogni singola cifra del display, "
            f"distinguendo bene le cifre simili (es. 1/7, 3/8, 5/6, 0/8) e controllando "
            f"di non aver saltato o aggiunto cifre. Rispondi con ciò che vedi realmente."
        )

    payload = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                {"text": prompt}
            ]
        }],
        "generationConfig": {"responseMimeType": "application/json"}
    }

    tentativi = []

    for modello, limite in TENTATIVI:
        rimanente = BUDGET_TOTALE - (time.time() - inizio)
        if rimanente < 3:
            break
        limite = min(limite, rimanente)

        t0 = time.time()
        try:
            url = f"{BASE_URL}/{modello}:generateContent?key={GEMINI_API_KEY}"
            resp = requests.post(url, json=payload, timeout=limite)
            durata = round(time.time() - t0, 1)

            if resp.status_code == 200:
                try:
                    data = resp.json()
                    testo = data['candidates'][0]['content']['parts'][0]['text']
                    risultato = estrai_json(testo)
                    lettura = pulisci(risultato.get('lettura'))
                    matricola = pulisci(risultato.get('matricola'))
                    if not lettura:
                        raise ValueError("lettura mancante")
                except Exception:
                    tentativi.append({'modello': modello, 'esito': 'risposta non valida', 'secondi': durata})
                    continue

                # Il modello che ha davvero risposto: Google può reindirizzare i nomi vecchi
                modello_reale = data.get('modelVersion')
                if not (isinstance(modello_reale, str) and re.fullmatch(r'[A-Za-z0-9.\-_]{1,50}', modello_reale)):
                    modello_reale = modello

                tentativi.append({'modello': modello_reale, 'esito': 'ok', 'secondi': durata})
                return jsonify({
                    'lettura': lettura,
                    'matricola': matricola,
                    'modello': modello_reale,
                    'secondi': durata,
                    'secondi_totali': round(time.time() - inizio, 1),
                    'tentativi': tentativi
                })

            tentativi.append({'modello': modello, 'esito': f'errore {resp.status_code}', 'secondi': durata})

        except requests.exceptions.Timeout:
            tentativi.append({'modello': modello, 'esito': 'timeout', 'secondi': round(time.time() - t0, 1)})
        except Exception:
            tentativi.append({'modello': modello, 'esito': 'errore di rete', 'secondi': round(time.time() - t0, 1)})

    return jsonify({
        'errore': 'Il servizio di lettura è momentaneamente occupato. Riprova tra qualche istante.',
        'secondi_totali': round(time.time() - inizio, 1),
        'tentativi': tentativi
    }), 503



# ---------------------------------------------------------------------------
# DATABASE (Neon / PostgreSQL)
# ---------------------------------------------------------------------------
# La connection string viene cercata, nell'ordine:
#   1. variabile d'ambiente DATABASE_URL
#   2. Secret File di Render: /etc/secrets/DB_string_connection.env
#   3. lo stesso file nella cartella dell'app
# Il file può contenere solo la stringa oppure DATABASE_URL=postgresql://...
DB_SECRET_FILES = ("/etc/secrets/DB_string_connection.env", "DB_string_connection.env")

SQL_CREA_TABELLA = """
CREATE TABLE IF NOT EXISTS letture (
    id             SERIAL PRIMARY KEY,
    data_ora       TIMESTAMPTZ NOT NULL DEFAULT now(),
    matricola      TEXT,
    lettura        TEXT NOT NULL,
    origine        TEXT NOT NULL,
    lettura_gemini TEXT,
    modello        TEXT,
    n_letture      INTEGER
)
"""

_db_pronto = False


def leggi_database_url():
    url = os.environ.get("DATABASE_URL")
    if url and url.strip():
        return url.strip()
    for percorso in DB_SECRET_FILES:
        if os.path.exists(percorso):
            with open(percorso, encoding="utf-8") as f:
                m = re.search(r'postgres(?:ql)?://[^\s\'"]+', f.read())
            if m:
                return m.group(0)
    return None


def apri_connessione():
    global _db_pronto
    url = leggi_database_url()
    if not url:
        raise RuntimeError("connection string del database non trovata")
    conn = psycopg.connect(url, connect_timeout=10)
    if not _db_pronto:
        conn.execute(SQL_CREA_TABELLA)
        conn.commit()
        _db_pronto = True
    return conn


ORIGINI_AMMESSE = {"gemini", "manuale"}


@app.route('/conferma', methods=['POST'])
def conferma():
    """Registra la lettura confermata (o digitata) dall'utente."""
    dati = request.get_json(silent=True) or {}

    lettura = re.sub(r'\D', '', str(dati.get('lettura') or ''))
    if not (1 <= len(lettura) <= 10):
        return jsonify({'ok': False, 'errore': 'Lettura non valida.'}), 400

    origine = dati.get('origine')
    if origine not in ORIGINI_AMMESSE:
        return jsonify({'ok': False, 'errore': 'Origine non valida.'}), 400

    matricola = re.sub(r'[^A-Za-z0-9\-_./]', '', str(dati.get('matricola') or ''))[:30] or None
    lettura_gemini = re.sub(r'\D', '', str(dati.get('lettura_gemini') or ''))[:12] or None
    modello = dati.get('modello')
    if not (isinstance(modello, str) and re.fullmatch(r'[A-Za-z0-9.\-_]{1,50}', modello)):
        modello = None
    try:
        n_letture = max(0, min(int(dati.get('n_letture') or 0), 5))
    except (TypeError, ValueError):
        n_letture = 0

    try:
        with apri_connessione() as conn:
            riga = conn.execute(
                "INSERT INTO letture (matricola, lettura, origine, lettura_gemini, modello, n_letture) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (matricola, lettura, origine, lettura_gemini, modello, n_letture)
            ).fetchone()
        return jsonify({'ok': True, 'id': riga[0]})
    except Exception as e:
        # Si registra solo il tipo di errore: il messaggio potrebbe contenere dati di connessione
        app.logger.error("Errore salvataggio lettura: %s", type(e).__name__)
        return jsonify({'ok': False, 'errore': 'Errore di registrazione.'}), 500


@app.route('/salute')
def salute():
    """Indirizzo leggero per i controlli periodici: non usa né Gemini né il database."""
    return "ok", 200


@app.route('/modelli')
def modelli():
    resp = requests.get(f"{BASE_URL}?key={GEMINI_API_KEY}", timeout=10)
    return resp.json()


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)

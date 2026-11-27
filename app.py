import os
import io
import time
import base64
import requests
from flask import Flask, request, jsonify, render_template
from PIL import Image

app = Flask(__name__)

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# (modello, secondi massimi dedicati). Totale 49 + 49 + 20 = 118 s
# (gunicorn --timeout 120, margine di 2 s)
TENTATIVI = [
    ("gemini-3.7-flash", 49),
    ("gemini-3.5-flash", 49),
    ("gemini-3.5-flash-lite", 20),
]
BUDGET_TOTALE = 118

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"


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
        img.thumbnail((1024, 1024))
        buf = io.BytesIO()
        img.convert('RGB').save(buf, format='JPEG', quality=75)
        img_b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
    except Exception as e:
        return jsonify({'errore': f'Errore elaborazione immagine: {str(e)}'}), 500

    payload = {
        "contents": [{
            "parts": [
                {"inline_data": {"mime_type": "image/jpeg", "data": img_b64}},
                {"text": (
                    "Sei un sistema di lettura contatori idrici. "
                    "Analizza questa immagine e dimmi SOLO i numeri che vedi "
                    "sul display del contatore dell'acqua, nell'ordine da sinistra "
                    "a destra. Rispondi SOLO con i numeri, senza testo aggiuntivo, "
                    "senza unità di misura, senza spazi. Solo le cifre."
                )}
            ]
        }]
    }

    tentativi = []

    for modello, limite in TENTATIVI:
        # Non superare mai il budget totale (protezione dal timeout di gunicorn)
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
                    lettura = data['candidates'][0]['content']['parts'][0]['text'].strip()
                except Exception:
                    tentativi.append({'modello': modello, 'esito': 'risposta non valida', 'secondi': durata})
                    continue

                tentativi.append({'modello': modello, 'esito': 'ok', 'secondi': durata})
                return jsonify({
                    'lettura': lettura,
                    'modello': modello,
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


@app.route('/modelli')
def modelli():
    resp = requests.get(f"{BASE_URL}?key={GEMINI_API_KEY}", timeout=10)
    return resp.json()


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    app.run(host='0.0.0.0', port=port)

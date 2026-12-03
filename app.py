import os
import io
import re
import json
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

                tentativi.append({'modello': modello, 'esito': 'ok', 'secondi': durata})
                return jsonify({
                    'lettura': lettura,
                    'matricola': matricola,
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

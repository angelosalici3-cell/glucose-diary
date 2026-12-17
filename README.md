# Glucose diary (prototipo di studio)

Legge glicemia, diario pasti (voce/testo), statistiche. **Nessun calcolo di insulina.**

## Avvio

    pip install flask requests
    DEMO=1 python app.py            # dati finti, prova subito
    # apri http://127.0.0.1:5000

## Con Libre 3 (Android)

1. Installa Juggluco (o xDrip+) sul telefono, collega il Libre 3.
2. Attiva il server web locale (stile Nightscout). Verifica che risponda a `/sgv.json`.
3. Avvia: `SGV_URL="http://IP_TELEFONO:17580/sgv.json?count=288" python app.py`
4. Premi "Sync sensore". (Controlla nelle impostazioni dell'app la porta/percorso esatti.)

## Parser pasti con AI (opzionale)

    export ANTHROPIC_API_KEY=...    # senza chiave: inserisci i carbo a mano

L'AI stima solo i carboidrati con un intervallo. Non calcola dosi.

## Prossimi passi

2. Raccogli 2-4 settimane di dati + pasti.
3. Col diabetologo: parametri personali.
4. Calcolatore deterministico testato in simulatore, poi confronto offline coi tuoi dati.

## Online (gratis): Render + Supabase

- Database: progetto Supabase, tabelle con RLS attivo e nessuna policy (accesso solo dall'app).
- Render: Docker, piano free. Variabili segrete (mai nel repo): `APP_PASSWORD`, `API_SECRET`, `DATABASE_URL`
  (stringa "Session pooler" di Supabase), opzionale `ANTHROPIC_API_KEY`.
- Il repo contiene solo codice. Nessun dato personale, nessuna chiave.
- Upload letture dal telefono (compatibile Nightscout): `POST /api/v1/entries` con header `api-secret`.

Avviso: prototipo di studio, non e' un dispositivo medico, non consiglia dosi di insulina.

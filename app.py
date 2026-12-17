"""Pancreas AI - prototipo passo 1.
Legge glicemia, tiene diario pasti, mostra statistiche.
NESSUN calcolo di dose. Solo dati.
"""
import hashlib
import hmac
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Flask, Response, jsonify, request, send_from_directory

DB_PATH = os.environ.get("DB_PATH", "data.db")
# URL stile Nightscout, es. xDrip+/Juggluco: http://127.0.0.1:17580/sgv.json?count=288
SGV_URL = os.environ.get("SGV_URL", "")
DEMO = os.environ.get("DEMO", "0") == "1"
API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")

APP_PASSWORD = os.environ.get("APP_PASSWORD", "")  # login (Basic Auth) per la pagina
API_SECRET = os.environ.get("API_SECRET", "")      # segreto per l'upload dal telefono (stile Nightscout)
if os.environ.get("REQUIRE_AUTH") == "1" and not (APP_PASSWORD and API_SECRET):
    raise RuntimeError("Online servono APP_PASSWORD e API_SECRET")

LOW, HIGH = 70, 180  # range standard

app = Flask(__name__, static_folder="static")



def _eq(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(str(a).encode(), str(b).encode())


@app.before_request
def check_auth():
    if request.path == "/healthz":
        return None
    if request.path.startswith("/api/v1/"):  # upload sensore: serve api-secret (o sua SHA1)
        h = request.headers.get("api-secret", "")
        if API_SECRET and (_eq(h, API_SECRET) or _eq(h.lower(), hashlib.sha1(API_SECRET.encode()).hexdigest())):
            return None
        if not APP_PASSWORD and not API_SECRET and request.remote_addr in ("127.0.0.1", "::1"):
            return None  # uso locale senza segreti
        return Response("api-secret mancante o errato", 401)
    if APP_PASSWORD:
        a = request.authorization
        if not (a and _eq(a.password, APP_PASSWORD)):
            return Response("Login richiesto", 401, {"WWW-Authenticate": 'Basic realm="Pancreas AI"'})
    return None


DATABASE_URL = os.environ.get("DATABASE_URL", "")
PG = DATABASE_URL.startswith("postgres")
if PG:
    import psycopg2
    import psycopg2.extras


def _pg_sql(sql):
    """Traduce le poche istruzioni SQLite usate qui in Postgres."""
    sql = sql.replace("?", "%s")
    m = re.match(r"\s*INSERT OR (IGNORE|REPLACE) INTO (\w+) (.*)", sql, re.S)
    if m:
        mode, table, rest = m.groups()
        sql = f"INSERT INTO {table} {rest}"
        if mode == "IGNORE":
            sql += " ON CONFLICT DO NOTHING"
        else:
            assert table == "steps"
            sql += " ON CONFLICT (ts) DO UPDATE SET steps = EXCLUDED.steps"
    sql = sql.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY")
    sql = sql.replace("ts INTEGER", "ts BIGINT").replace(" REAL", " DOUBLE PRECISION")
    return sql


class _Conn:
    """Connessione con interfaccia unica per SQLite (locale) e Postgres (online)."""

    def __init__(self):
        if PG:
            self.con = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            self.con = sqlite3.connect(DB_PATH)
            self.con.row_factory = sqlite3.Row

    def execute(self, sql, params=()):
        if PG:
            cur = self.con.cursor()
            cur.execute(_pg_sql(sql), params)
            return cur
        return self.con.execute(sql, params)

    def executemany(self, sql, rows):
        if PG:
            cur = self.con.cursor()
            psycopg2.extras.execute_batch(cur, _pg_sql(sql), rows)
            return cur
        return self.con.executemany(sql, rows)

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        (self.con.rollback if et else self.con.commit)()
        self.con.close()


def db():
    return _Conn()


def init_db():
    with db() as con:
        con.execute("CREATE TABLE IF NOT EXISTS glucose (ts INTEGER PRIMARY KEY, mgdl REAL NOT NULL)")
        con.execute(
            "CREATE TABLE IF NOT EXISTS meals (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
            " text TEXT, carbs_low REAL, carbs_high REAL, items TEXT, source TEXT)"
        )
        # eventi: bolus (value=unita', extra=minuti prima del pasto), rescue (value=g carbo),
        # activity (value=minuti, note=tipo)
        con.execute(
            "CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER NOT NULL,"
            " kind TEXT NOT NULL, value REAL NOT NULL, extra REAL, note TEXT)"
        )
        con.execute("CREATE TABLE IF NOT EXISTS steps (ts INTEGER PRIMARY KEY, steps INTEGER NOT NULL)")


def seed_demo():
    """Dati finti per provare l'app senza sensore."""
    with db() as con:
        if con.execute("SELECT COUNT(*) AS n FROM glucose").fetchone()["n"]:
            return
        now = int(time.time()) // 300 * 300
        rnd = random.Random(7)
        rows = []
        for i in range(3 * 288, -1, -1):
            ts = now - i * 300
            h = (ts % 86400) / 3600.0
            g = 120 + 35 * math.sin((h - 6) / 24 * 2 * math.pi) + rnd.gauss(0, 4)
            for meal_h in (8, 13, 20):  # picchi dopo pasto
                d = (h - meal_h) % 24
                g += 60 * math.exp(-((d - 1.2) ** 2) / 1.2)
            rows.append((ts, max(45, min(320, g))))
        con.executemany("INSERT OR IGNORE INTO glucose VALUES (?,?)", rows)


def sync_sensor():
    """Prende letture da URL Nightscout-compatibile. Ritorna quante nuove."""
    if not SGV_URL:
        return 0
    r = requests.get(SGV_URL, timeout=10)
    r.raise_for_status()
    rows = []
    for e in r.json():
        ms, v = e.get("date"), e.get("sgv")
        if ms and v:
            rows.append((int(ms) // 1000, float(v)))
    with db() as con:
        before = con.execute("SELECT COUNT(*) AS n FROM glucose").fetchone()["n"]
        con.executemany("INSERT OR IGNORE INTO glucose VALUES (?,?)", rows)
        return con.execute("SELECT COUNT(*) AS n FROM glucose").fetchone()["n"] - before


def trend(rows):
    """Pendenza mg/dl al minuto sugli ultimi 15 min."""
    if len(rows) < 2:
        return None
    last = rows[-1]
    ref = [r for r in rows if last["ts"] - r["ts"] <= 900]
    if len(ref) < 2:
        return None
    dt = (ref[-1]["ts"] - ref[0]["ts"]) / 60.0
    return (ref[-1]["mgdl"] - ref[0]["mgdl"]) / dt if dt else None


def arrow(slope):
    if slope is None:
        return "?"
    if slope > 2:
        return "↑↑"
    if slope > 1:
        return "↑"
    if slope > -1:
        return "→"
    if slope > -2:
        return "↓"
    return "↓↓"


# --- Ponte LibreLinkUp (interfaccia NON ufficiale di Abbott: puo' cambiare senza preavviso) ---
LLU_EMAIL = os.environ.get("LLU_EMAIL", "")
LLU_PASSWORD = os.environ.get("LLU_PASSWORD", "")
LLU_REGION = os.environ.get("LLU_REGION", "eu").lower()
LLU_VERSION = os.environ.get("LLU_VERSION", "4.16.0")
LLU_PATIENT = os.environ.get("LLU_PATIENT_ID", "")
LLU_EVERY = int(os.environ.get("LLU_EVERY", "120"))  # secondi tra due letture
_llu = {"token": None, "account": None, "base": None, "last_try": 0.0, "last_ok": None,
        "last_error": None, "last_new": 0}
_llu_lock = threading.Lock()


def _llu_headers(auth=True):
    h = {"accept-encoding": "gzip", "cache-control": "no-cache", "connection": "Keep-Alive",
         "content-type": "application/json", "product": "llu.android", "version": LLU_VERSION}
    if auth and _llu["token"]:
        h["Authorization"] = "Bearer " + _llu["token"]
        if _llu["account"]:
            h["Account-Id"] = _llu["account"]
    return h


def _llu_login():
    base = _llu["base"] or f"https://api-{LLU_REGION}.libreview.io"
    for _ in range(3):  # il login puo' rimandare a un'altra regione
        r = requests.post(base + "/llu/auth/login", json={"email": LLU_EMAIL, "password": LLU_PASSWORD},
                          headers=_llu_headers(auth=False), timeout=20)
        r.raise_for_status()
        d = (r.json() or {}).get("data") or {}
        if d.get("redirect"):
            base = f"https://api-{str(d['region']).lower()}.libreview.io"
            continue
        step = (d.get("step") or {}).get("type")
        if step in ("tou", "pp", "verifyEmail"):
            raise RuntimeError(f"LibreLinkUp chiede un passaggio ({step}): apri l'app LibreLinkUp, accetta i termini e riprova")
        if not d.get("authTicket"):
            raise RuntimeError("Login LibreLinkUp rifiutato: controlla email e password")
        _llu.update(token=d["authTicket"]["token"], base=base,
                    account=hashlib.sha256(str(d["user"]["id"]).encode()).hexdigest())
        return
    raise RuntimeError("Troppi rimandi di regione")


def _llu_ts(txt):
    for fmt in ("%m/%d/%Y %I:%M:%S %p", "%Y-%m-%dT%H:%M:%S"):
        try:
            return int(datetime.strptime(str(txt), fmt).replace(tzinfo=timezone.utc).timestamp())
        except ValueError:
            pass
    return None


def llu_sync(force=False):
    """Scarica le ultime ore da LibreLinkUp e le salva. Ritorna il numero di letture nuove (o None)."""
    if not (LLU_EMAIL and LLU_PASSWORD):
        return None
    if not _llu_lock.acquire(blocking=False):
        return None
    try:
        now = time.time()
        if not force and now - _llu["last_try"] < 30:
            return None
        _llu["last_try"] = now
        try:
            for attempt in (1, 2):
                if not _llu["token"]:
                    _llu_login()
                r = requests.get(_llu["base"] + "/llu/connections", headers=_llu_headers(), timeout=20)
                if r.status_code in (401, 403) and attempt == 1:
                    _llu["token"] = None
                    continue
                r.raise_for_status()
                break
            conns = (r.json() or {}).get("data") or []
            if not conns:
                raise RuntimeError("Nessun collegamento: invita l'account LibreLinkUp dall'app Libre (App collegate)")
            pid = LLU_PATIENT or conns[0]["patientId"]
            g = requests.get(f"{_llu['base']}/llu/connections/{pid}/graph", headers=_llu_headers(), timeout=20)
            g.raise_for_status()
            data = (g.json() or {}).get("data") or {}
            items = list(data.get("graphData") or [])
            cur = (data.get("connection") or {}).get("glucoseMeasurement")
            if cur:
                items.append(cur)
            rows, bad = [], 0
            for it in items:
                ts, v = _llu_ts(it.get("FactoryTimestamp") or it.get("Timestamp")), it.get("ValueInMgPerDl")
                if ts and v and now - 3 * 86400 < ts < now + 900:
                    rows.append((ts, float(v)))
                else:
                    bad += 1
            if items and not rows:
                raise RuntimeError("Letture ricevute ma orari non validi: formato cambiato?")
            with db() as con:
                before = con.execute("SELECT COUNT(*) AS n FROM glucose").fetchone()["n"]
                con.executemany("INSERT OR IGNORE INTO glucose VALUES (?,?)", rows)
                new = con.execute("SELECT COUNT(*) AS n FROM glucose").fetchone()["n"] - before
            _llu.update(last_ok=int(time.time()), last_error=None, last_new=new)
            return new
        except Exception as ex:  # rete, credenziali, API cambiata
            _llu["token"] = None
            msg = str(ex)
            if isinstance(ex, requests.HTTPError) and ex.response is not None:
                msg = f"HTTP {ex.response.status_code} da LibreLinkUp"
                if ex.response.status_code == 429:
                    msg += " (troppe richieste, riprovo piu' tardi)"
            _llu["last_error"] = msg[:200]  # mai includere email o password
            return None
    finally:
        _llu_lock.release()


def llu_kick():
    """Avvia una lettura in background se e' passato abbastanza tempo."""
    if LLU_EMAIL and LLU_PASSWORD and time.time() - _llu["last_try"] > LLU_EVERY / 2:
        threading.Thread(target=llu_sync, daemon=True).start()


def _llu_loop():
    while True:
        llu_sync()
        time.sleep(LLU_EVERY)


def llu_status():
    return {"configured": bool(LLU_EMAIL and LLU_PASSWORD), "last_ok": _llu["last_ok"],
            "last_error": _llu["last_error"], "last_new": _llu["last_new"]}


def resolve_ts(d):
    """Ora dell'evento: 'ts' (epoch), 'minutes_ago', 'at' (HH:MM di oggi/ieri), altrimenti ora."""
    now = int(time.time())
    if d.get("ts"):
        return int(d["ts"])
    if d.get("minutes_ago") not in (None, ""):
        return now - int(float(d["minutes_ago"]) * 60)
    if d.get("at"):
        h, m = map(int, str(d["at"]).split(":"))
        t = datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)
        if t.timestamp() > now + 60:
            t -= timedelta(days=1)
        return int(t.timestamp())
    return now


def nearest(rows, ts, tol):
    best = min(rows, key=lambda r: abs(r["ts"] - ts), default=None)
    return best if best and abs(best["ts"] - ts) <= tol else None


@app.get("/healthz")
def healthz():
    """Per un servizio di ping: sveglia l'app e aggiorna le letture. Non espone dati."""
    llu_kick()
    return "ok"


@app.get("/api/glucose")
def api_glucose():
    llu_kick()
    hours = int(request.args.get("hours", 24))
    since = int(time.time()) - hours * 3600
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT ts, mgdl FROM glucose WHERE ts>=? ORDER BY ts", (since,))]
        meals = [dict(r) for r in con.execute("SELECT * FROM meals WHERE ts>=? ORDER BY ts", (since,))]
        events = [dict(r) for r in con.execute("SELECT * FROM events WHERE ts>=? ORDER BY ts", (since,))]
    vals = [r["mgdl"] for r in rows]
    stats = None
    if vals:
        n = len(vals)
        mean = sum(vals) / n
        sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / n)
        stats = {
            "n": n,
            "mean": round(mean),
            "tir": round(100 * sum(LOW <= v <= HIGH for v in vals) / n, 1),
            "below": round(100 * sum(v < LOW for v in vals) / n, 1),
            "above": round(100 * sum(v > HIGH for v in vals) / n, 1),
            "cv": round(100 * sd / mean, 1),
            "gmi": round(3.31 + 0.02392 * mean, 1),
        }
    cur = None
    if rows:
        s = trend(rows)
        cur = {"ts": rows[-1]["ts"], "mgdl": round(rows[-1]["mgdl"]), "arrow": arrow(s),
               "age_min": round((time.time() - rows[-1]["ts"]) / 60)}
    return jsonify(llu=llu_status(), glucose=rows, meals=meals, events=events, stats=stats, current=cur, low=LOW, high=HIGH)


@app.post("/api/sync")
def api_sync():
    try:
        if LLU_EMAIL and LLU_PASSWORD:
            n = llu_sync(force=True)
            if _llu["last_error"]:
                return jsonify(error=_llu["last_error"]), 502
            return jsonify(new=n or 0, source="LibreLinkUp")
        return jsonify(new=sync_sensor(), source=SGV_URL or "nessuna")
    except Exception as ex:  # rete, JSON, ecc.
        return jsonify(error=str(ex)), 502


PARSE_PROMPT = (
    "Sei un assistente nutrizionale. Dal testo del pasto (italiano) stima i carboidrati netti. "
    "Rispondi SOLO con JSON: {\"items\":[{\"food\":str,\"grams\":number|null,\"carbs_g\":number}],"
    "\"carbs_low\":number,\"carbs_high\":number,\"questions\":[str]}. "
    "carbs_low/high = intervallo onesto di incertezza. Se mancano quantita' chiave, metti domande in questions. "
    "Non dare consigli su insulina."
)


def parse_meal(text):
    if not API_KEY:
        return None
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": API_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": MODEL, "max_tokens": 600, "system": PARSE_PROMPT,
              "messages": [{"role": "user", "content": text}]},
        timeout=30,
    )
    r.raise_for_status()
    out = r.json()["content"][0]["text"]
    m = re.search(r"\{.*\}", out, re.S)
    return json.loads(m.group(0)) if m else None


@app.post("/api/meal")
def api_meal():
    d = request.get_json(force=True)
    text = (d.get("text") or "").strip()
    if not text:
        return jsonify(error="testo vuoto"), 400
    try:
        ts = resolve_ts(d)
    except (TypeError, ValueError):
        return jsonify(error="ora non valida"), 400
    low, high, items, qs, src = d.get("carbs_low"), d.get("carbs_high"), None, [], "manuale"
    if low is None and high is None:
        try:
            p = parse_meal(text)
        except Exception as ex:
            return jsonify(error=f"parser fallito: {ex}"), 502
        if p:
            low, high, items, qs, src = p["carbs_low"], p["carbs_high"], p.get("items"), p.get("questions", []), "AI"
    if low is None:
        return jsonify(error="manca stima carbo (niente chiave AI): inserisci carbs_low/carbs_high"), 400
    high = high if high is not None else low
    with db() as con:
        con.execute("INSERT INTO meals (ts,text,carbs_low,carbs_high,items,source) VALUES (?,?,?,?,?,?)",
                    (ts, text, low, high, json.dumps(items), src))
    return jsonify(carbs_low=low, carbs_high=high, items=items, questions=qs, source=src)


# limiti SOLO anti-errore di battitura, non sono limiti di dose
EVENT_MAX = {"bolus": 30, "rescue": 100, "activity": 600}


@app.post("/api/event")
def api_event():
    d = request.get_json(force=True)
    kind = d.get("kind")
    if kind not in EVENT_MAX:
        return jsonify(error="kind: bolus | rescue | activity"), 400
    try:
        value = float(d.get("value"))
        ts = resolve_ts(d)
        extra = float(d["extra"]) if d.get("extra") not in (None, "") else None
    except (TypeError, ValueError):
        return jsonify(error="valore o ora non validi"), 400
    if not 0 < value <= EVENT_MAX[kind]:
        return jsonify(error=f"valore fuori range (max {EVENT_MAX[kind]})"), 400
    with db() as con:
        con.execute("INSERT INTO events (ts,kind,value,extra,note) VALUES (?,?,?,?,?)",
                    (ts, kind, value, extra, d.get("note")))
    return jsonify(ok=True, ts=ts)


@app.post("/api/steps")
def api_steps():
    """Per automazioni sul telefono: {"samples":[{"ts":epoch,"steps":n}, ...]} (passi nell'intervallo)."""
    d = request.get_json(force=True)
    rows = [(int(x["ts"]), int(x["steps"])) for x in d.get("samples", []) if int(x["steps"]) >= 0]
    with db() as con:
        con.executemany("INSERT OR REPLACE INTO steps VALUES (?,?)", rows)
    return jsonify(saved=len(rows))


def slot_of(ts):
    h = datetime.fromtimestamp(ts).hour
    return "colazione" if h < 10 else "pranzo" if h < 16 else "cena"


@app.get("/api/meal_report")
def api_meal_report():
    """Per ogni pasto: carbo, unita', glicemia prima/picco/dopo 4h, minimo, salvataggi, attivita'.
    Solo dati e rapporto g/U osservato. NON consiglia dosi."""
    days = int(request.args.get("days", 14))
    now = int(time.time())
    since = now - days * 86400
    with db() as con:
        meals = [dict(r) for r in con.execute("SELECT * FROM meals WHERE ts>=? ORDER BY ts", (since,))]
        g = [dict(r) for r in con.execute("SELECT ts, mgdl FROM glucose WHERE ts>=? ORDER BY ts", (since - 3600,))]
        ev = [dict(r) for r in con.execute("SELECT * FROM events WHERE ts>=? ORDER BY ts", (since - 3600,))]
        st = [dict(r) for r in con.execute("SELECT * FROM steps WHERE ts>=?", (since,))]
    out = []
    for m in meals:
        t = m["ts"]
        done = now >= t + 4 * 3600
        win = [r for r in g if t <= r["ts"] <= t + 4 * 3600]
        pre = nearest([r for r in g if r["ts"] <= t + 300], t, 600)
        at4 = nearest(g, t + 4 * 3600, 600)
        peak = max(win, key=lambda r: r["mgdl"], default=None)
        low = min(win, key=lambda r: r["mgdl"], default=None)
        bol = [e for e in ev if e["kind"] == "bolus" and abs(e["ts"] - t) <= 1800]
        units = sum(e["value"] for e in bol)
        before = None
        if bol:
            before = bol[0]["extra"] if bol[0]["extra"] is not None else round((t - bol[0]["ts"]) / 60)
        rescue = sum(e["value"] for e in ev if e["kind"] == "rescue" and t <= e["ts"] <= t + 4 * 3600)
        act = sum(e["value"] for e in ev if e["kind"] == "activity" and t - 1800 <= e["ts"] <= t + 3 * 3600)
        steps = sum(x["steps"] for x in st if t <= x["ts"] <= t + 2 * 3600)
        carbs = (m["carbs_low"] + (m["carbs_high"] if m["carbs_high"] is not None else m["carbs_low"])) / 2
        clean = bool(units) and rescue == 0 and done and bool(low) and low["mgdl"] >= 70
        out.append({
            "ts": t, "slot": slot_of(t), "text": m["text"], "carbs": round(carbs), "units": units or None,
            "min_before": before, "g_per_u": round(carbs / units, 1) if units else None,
            "g_per_u_with_rescue": round((carbs + rescue) / units, 1) if units else None,
            "pre": round(pre["mgdl"]) if pre else None,
            "peak": round(peak["mgdl"]) if peak else None,
            "peak_min": round((peak["ts"] - t) / 60) if peak else None,
            "at4h": round(at4["mgdl"]) if at4 else None,
            "min": round(low["mgdl"]) if low else None,
            "rescue_g": rescue or None, "activity_min": act or None, "steps_2h": steps or None,
            "status": "in corso" if not done else ("pulito" if clean else "con basso/salvataggio/dati mancanti"),
            "clean": clean,
        })
    summary = {}
    for slot in ("colazione", "pranzo", "cena"):
        vals = sorted(o["g_per_u"] for o in out if o["slot"] == slot and o["clean"])
        n = len(vals)
        med = None if not n else (vals[n // 2] if n % 2 else round((vals[n // 2 - 1] + vals[n // 2]) / 2, 1))
        summary[slot] = {"n_puliti": n, "mediana_g_per_u": med}
    return jsonify(meals=out, summary=summary)


# --- compatibilita' Nightscout: Juggluco / xDrip+ possono caricare le letture qui ---
@app.post("/api/v1/entries")
@app.post("/api/v1/entries.json")
def ns_entries():
    d = request.get_json(force=True, silent=True) or []
    rows = []
    for e in (d if isinstance(d, list) else [d]):
        ms, v = e.get("date"), e.get("sgv")
        if ms and v:
            rows.append((int(ms) // 1000, float(v)))
    with db() as con:
        con.executemany("INSERT OR IGNORE INTO glucose VALUES (?,?)", rows)
    return jsonify(saved=len(rows))


@app.get("/api/v1/entries")
@app.get("/api/v1/entries.json")
def ns_entries_get():
    """Ultime letture in formato Nightscout (alcuni caricatori controllano l'ultima gia' salvata)."""
    n = max(1, min(int(request.args.get("count", 10)), 1000))
    with db() as con:
        rows = [dict(r) for r in con.execute("SELECT ts, mgdl FROM glucose ORDER BY ts DESC LIMIT ?", (n,))]
    return jsonify([{"_id": str(r["ts"]), "type": "sgv", "sgv": round(r["mgdl"]), "date": r["ts"] * 1000,
                     "dateString": datetime.utcfromtimestamp(r["ts"]).strftime("%Y-%m-%dT%H:%M:%S.000Z")}
                    for r in rows])


@app.get("/api/v1/treatments")
@app.get("/api/v1/treatments.json")
def ns_treatments_get():
    return jsonify([])


@app.get("/api/v1/status.json")
def ns_status():
    return jsonify(status="ok", name="pancreas-ai")


@app.post("/api/v1/devicestatus")
@app.post("/api/v1/treatments")
def ns_ignore():
    return jsonify([])


@app.get("/api/export.json")
def api_export():
    """Tutti i dati in un file, da allegare in chat per analisi."""
    with db() as con:
        data = {t: [dict(r) for r in con.execute(f"SELECT * FROM {t} ORDER BY 1")]
                for t in ("glucose", "meals", "events", "steps")}
    return Response(json.dumps(data, ensure_ascii=False), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=pancreas-export.json"})


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


init_db()
if DEMO:
    seed_demo()
if LLU_EMAIL and LLU_PASSWORD:
    threading.Thread(target=_llu_loop, daemon=True).start()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)))

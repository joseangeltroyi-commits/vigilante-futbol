import os, json, time, statistics, sys
from datetime import datetime, timezone
import requests

ODDS_KEY = os.environ["ODDS_API_KEY"]
TG_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
TG_CHAT  = os.environ.get("TELEGRAM_CHAT_ID", "")
API, STATE, CONFIG = "https://api.the-odds-api.com/v4", "state.json", "config.json"

RISK = {1: 0.85, 2: 0.95, 3: 1.05, 4: 1.20, 5: 1.40}
MKW  = {"h2h": 1.0, "totals": 1.25, "spreads": 1.25}
MKL  = {"h2h": "Resultado", "totals": "Goles", "spreads": "Handicap"}

def load(p, d):
    try:
        with open(p) as f: return json.load(f)
    except Exception: return d

def save(s):
    now = time.time()
    s["baselines"] = {k: v for k, v in s.get("baselines", {}).items() if now - v["ts"] < 172800}
    s["pending"]   = {k: t for k, t in s.get("pending", {}).items() if now - t < 43200}
    s["alerted"]   = {k: t for k, t in s.get("alerted", {}).items() if now - t < 43200}
    s["alerts"]    = s.get("alerts", [])[-300:]
    with open(STATE, "w") as f: json.dump(s, f)

def mag_s(pp):
    t = [0,2,4,7,11,16,24]; v = [0,12,28,50,70,88,100]
    for i in range(1, len(t)):
        if pp <= t[i]: return v[i-1] + (v[i]-v[i-1]) * ((pp-t[i-1])/(t[i]-t[i-1]))
    return 100

def vel_s(v):
    if v <= .05: return 5
    if v <= .15: return 25
    if v <= .35: return 45
    if v <= .7:  return 65
    if v <= 1.3: return 82
    return 100

def liq_s(n):
    if n >= 12: return 100
    if n >= 8:  return 85
    if n >= 5:  return 65
    if n >= 3:  return 45
    if n == 2:  return 30
    return 15

def tim_f(h):
    if h < 2:    return .70
    if h < 8:    return .85
    if h < 18:   return 1.00
    if h <= 60:  return 1.15
    if h <= 120: return .95
    return .80

def score(pp, vel, mono, bn, bo, h, risk, mkt):
    s = mag_s(pp)*.38 + vel_s(vel)*.26 + mono*.18 + liq_s(bn)*.18
    s *= RISK.get(risk, 1) * MKW.get(mkt, 1) * tim_f(h)
    if bn < bo*0.6: s *= .85
    return max(0.0, min(100.0, s))

def label(s):
    return "ALTA" if s >= 88 else "MEDIA-ALTA" if s >= 78 else "MEDIA"

def esc(t):
    return str(t).replace("&","&amp;").replace("<","&lt;").replace(">","&gt;")

def send(text):
    if not TG_TOKEN or not TG_CHAT: return
    try:
        requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
                      data={"chat_id": TG_CHAT, "text": text, "parse_mode": "HTML",
                            "disable_web_page_preview": True}, timeout=15)
    except Exception as e:
        print("telegram", e, file=sys.stderr)

def main():
    cfg = load(CONFIG, None)
    if not cfg or not cfg.get("leagues"): print("config vacia"); return
    st = load(STATE, {})
    st.setdefault("baselines", {}); st.setdefault("pending", {})
    st.setdefault("alerted", {});   st.setdefault("alerts", []); st.setdefault("rot", 0)

    now = time.time()
    quiet = datetime.now(timezone.utc).hour in range(cfg["quiet_hours"][0], cfg["quiet_hours"][1])
    lg = cfg["leagues"][st["rot"] % len(cfg["leagues"])]
    st["rot"] = st["rot"] + 1
    print("toca:", lg["key"])

    url = (f"{API}/sports/{lg['key']}/odds/?apiKey={ODDS_KEY}"
           f"&regions={cfg['region']}&markets={cfg['markets']}&oddsFormat=decimal")
    try:
        r = requests.get(url, timeout=25)
        print("http", r.status_code, "creditos restantes:", r.headers.get("x-requests-remaining", "?"))
        if r.status_code != 200: save(st); return
        events = r.json()
    except Exception as e:
        print("fetch", e); save(st); return

    lo, hi = cfg["kickoff_window_h"]
    sent = 0

    for ev in events:
        try:
            h = (datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00")).timestamp() - now) / 3600
        except Exception:
            continue
        if h < lo or h > hi: continue

        acc = {}
        for bm in ev.get("bookmakers", []):
            for m in bm.get("markets", []):
                for o in m.get("outcomes", []):
                    k = f"{ev['id']}|{m['key']}|{o['name']}|{o.get('point','')}"
                    acc.setdefault(k, {"prices": [], "mkt": m["key"], "name": o["name"], "point": o.get("point")})["prices"].append(o["price"])

        for k, a in acc.items():
            if len(a["prices"]) < cfg["min_books"]: continue
            med = statistics.median(a["prices"]); p, books = 1/med, len(a["prices"])
            b = st["baselines"].get(k)
            if not b:
                st["baselines"][k] = {"p": p, "ts": now, "books": books, "steps": 0, "rev": 0, "last": p}
                continue
            age = (now - b["ts"]) / 60
            if age < cfg["min_age_min"]: continue
            pp = (p - b["p"]) * 100
            if abs(pp) < cfg["min_pp"]: continue
            if p > b["last"]: b["steps"] += 1
            elif p < b["last"]: b["rev"] += 1
            b["last"] = p
            if b["rev"] > cfg["max_reversals"]: continue
            if books < b["books"] * 0.6: continue

            vel  = abs(pp) / max(age/60, .25)
            mono = max(0.0, min(100.0, ((b["steps"]-b["rev"]) / max(b["steps"], 1)) * 100))
            if mono < 70: continue
            sc = score(abs(pp), vel, mono, books, b["books"], h, lg.get("risk", 3), a["mkt"])
            if sc < cfg["threshold"]: continue

            if k not in st["pending"]:
                st["pending"][k] = now
                print("pendiente", ev["home_team"], a["name"], round(sc))
                continue
            if k in st["alerted"]: continue
            st["alerted"][k] = now
            st["pending"].pop(k, None)

            stake = cfg["bankroll"] * (2 if sc >= 88 else 1.5 if sc >= 78 else 1) / 100
            lab = a["name"] + (f" {a['point']}" if a["point"] is not None else "")
            msg = (f"<b>SENAL {label(sc)} · {sc:.0f}</b>\n\n"
                   f"{esc(ev['home_team'])} vs {esc(ev['away_team'])}\n"
                   f"{esc(lg['title'])} · {MKL.get(a['mkt'], a['mkt'])} · {esc(lab)}\n"
                   f"{1/b['p']:.2f} -> {med:.2f} · {pp:+.1f} pp en {age:.0f} min\n"
                   f"{books} casas cotizando · tope {stake:.0f}\n\n"
                   f"Antes de entrar:\n"
                   f"1. Mira la alineacion, si hay rotaciones descarta.\n"
                   f"2. Comprueba que la cuota sigue bajando.\n"
                   f"3. Si hay noticia publica que lo explique, baja el stake.")
            print("ALERTA", ev["home_team"], lab, round(sc))
            if not quiet:
                send(msg); sent += 1
            st["alerts"].append({"ts": now, "match": f"{ev['home_team']} vs {ev['away_team']}",
                                 "league": lg["title"], "market": a["mkt"], "outcome": lab,
                                 "open": round(1/b["p"], 2), "now": med, "pp": round(pp, 1),
                                 "score": round(sc), "stake": round(stake, 2)})
            if sent >= cfg["max_alerts_per_run"]: break
        if sent >= cfg["max_alerts_per_run"]: break

    save(st)
    print("fin. enviadas:", sent)

if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""OKX DEMO contrarian-streak test strategy (Cl's spec, 2026-12-02).

DEMO ONLY. Every API request carries the header
"x-simulated-trading: 1" and uses the dedicated demo key stored in
/root/.okx-demo.env (Cl's scoped exception of 2026-11-25). No live
key exists on this host; live trading is impossible from here.

Rules, implemented literally from Cl's order:
- Signal (from the quant system's own market.db, OKX swap 1m FINAL
  bars): three consecutive bars forming a one-sided move -
  all close > open with strictly rising closes  -> open SHORT;
  all close < open with strictly falling closes -> open LONG.
  (Fade the streak.) A streak is acted on at most once, and only
  while its third bar is fresh (<= 4 min old).
- One position at a time.
- Sizing: margin budget fixed at 100 USDT, leverage 100x, cross
  margin. Contracts = floor(100 * 100 / (price * ctVal)), so the
  margin used never exceeds 100 USDT.
- Exit: ROE = upl / margin >= +20% -> take profit, market close;
        ROE <= -50% -> stop loss, market close.
- Position truth always comes from the exchange API; the local
  record of each finished trade is reconciled against OKX's
  positions-history (realizedPnl is authoritative).
- State for the web dashboard -> logs/strategy-state.json
  (rewritten every loop); human log -> logs/strategy.log.
"""
import base64, hashlib, hmac, json, os, sqlite3, sys, time
import urllib.request, urllib.error
from datetime import datetime, timezone

BASE_DIR = "/opt/quant-system"
ENV_PATH = "/root/.okx-demo.env"
STATE_PATH = os.path.join(BASE_DIR, "logs", "strategy-state.json")
WEB_STATE_PATH = "/var/www/magacquant/strategy.json"  # live copy for the dashboard
LOG_PATH = os.path.join(BASE_DIR, "logs", "strategy.log")
MARKET_DB = os.path.join(BASE_DIR, "data", "market.db")
API = "https://www.okx.com"
INST = "BTC-USDT-SWAP"
MARGIN_BUDGET = 100.0
LEVERAGE = 100
TP_ROE = 0.20
SL_ROE = -0.50
LOOP_S = 5
SIGNAL_EVERY_LOOPS = 3          # evaluate entries every ~15 s
STREAK_FRESH_MS = 4 * 60_000

# proxy env must stay OUT of this process (OKX rejects demo calls via
# the proxy egress with 50110); systemd starts us clean, scrub anyway
for _k in list(os.environ):
    if "proxy" in _k.lower():
        del os.environ[_k]


def log(msg):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_env():
    env = {}
    for line in open(ENV_PATH):
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip("'").strip('"')
    return env


ENV = load_env()
API_KEY = ENV.get("OKX_DEMO_API_KEY", "")
API_SECRET = ENV.get("OKX_DEMO_API_SECRET", "")
API_PASSPHRASE = ENV.get("OKX_DEMO_API_PASSPHRASE", "")


def api(method, path, body=None):
    body_s = json.dumps(body) if body is not None else ""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    sign = base64.b64encode(hmac.new(
        API_SECRET.encode(), (ts + method + path + body_s).encode(),
        hashlib.sha256).digest()).decode()
    req = urllib.request.Request(
        API + path, method=method,
        data=body_s.encode() if body is not None else None,
        headers={"OK-ACCESS-KEY": API_KEY, "OK-ACCESS-SIGN": sign,
                 "OK-ACCESS-TIMESTAMP": ts,
                 "OK-ACCESS-PASSPHRASE": API_PASSPHRASE,
                 "x-simulated-trading": "1",
                 "Content-Type": "application/json",
                 "User-Agent": "quant-strategy-demo/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return json.loads(e.read())


def api_data(method, path, body=None):
    r = api(method, path, body)
    if r.get("code") != "0":
        raise RuntimeError(f"OKX {method} {path} -> {r.get('code')}: {r.get('msg')}")
    return r.get("data") or []


# ---------- exchange state ----------

def get_position():
    data = api_data("GET", f"/api/v5/account/positions?instType=SWAP&instId={INST}")
    for p in data:
        if float(p.get("pos") or 0) != 0:
            return p
    return None


def get_balance_usdt():
    data = api_data("GET", "/api/v5/account/balance")
    for d in data:
        for det in d.get("details", []):
            if det.get("ccy") == "USDT":
                return float(det.get("availBal") or 0)
    return None


def get_instrument():
    data = api_data("GET", f"/api/v5/public/instruments?instType=SWAP&instId={INST}")
    d = data[0]
    return {"ctVal": float(d["ctVal"]), "lotSz": float(d["lotSz"]),
            "minSz": float(d["minSz"])}


def set_leverage():
    api_data("POST", "/api/v5/account/set-leverage",
             {"instId": INST, "lever": str(LEVERAGE), "mgnMode": "cross"})


def place_market(side, contracts):
    return api_data("POST", "/api/v5/trade/order",
                    {"instId": INST, "tdMode": "cross", "side": side,
                     "ordType": "market", "sz": str(contracts)})


def close_position():
    return api_data("POST", "/api/v5/trade/close-position",
                    {"instId": INST, "mgnMode": "cross"})


def latest_history_record(after_ms):
    data = api_data("GET", "/api/v5/account/positions-history"
                           f"?instType=SWAP&instId={INST}&limit=5")
    for rec in data:
        if int(rec.get("uTime") or 0) >= after_ms:
            return rec
    return None


# ---------- signal ----------

def latest_streak():
    """Return (direction, third_bar_open_ms) or (None, None).
    direction 'up' = three rising bull bars (fade -> short)."""
    con = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT open_time_utc, open, close FROM klines"
        " WHERE exchange='okx' AND market_type='swap' AND interval='1m'"
        " ORDER BY open_time_utc DESC LIMIT 3").fetchall()
    con.close()
    if len(rows) < 3:
        return None, None
    (t3, o3, c3), (t2, o2, c2), (t1, o1, c1) = rows  # newest first
    if not (t3 - t2 == 60_000 and t2 - t1 == 60_000):
        return None, None  # not consecutive
    if c1 > o1 and c2 > o2 and c3 > o3 and c1 < c2 < c3:
        return "up", t3
    if c1 < o1 and c2 < o2 and c3 < o3 and c1 > c2 > c3:
        return "down", t3
    return None, None


# ---------- state ----------

def load_state():
    try:
        return json.load(open(STATE_PATH))
    except Exception:
        return {"started_ms": int(time.time() * 1000), "open_trade": None,
                "last_signal_bar_ms": 0, "history": [], "last_error": None}


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)
    try:  # the dashboard polls this copy every 5 s; never let it kill us
        wtmp = WEB_STATE_PATH + ".tmp"
        with open(wtmp, "w") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(wtmp, WEB_STATE_PATH)
    except OSError:
        pass


def main():
    if not (API_KEY and API_SECRET and API_PASSPHRASE):
        log("FATAL: demo credentials missing in /root/.okx-demo.env")
        sys.exit(1)
    inst = get_instrument()
    bal = get_balance_usdt()
    pos = get_position()
    log(f"START demo strategy: balance={bal} USDT, existing position="
        f"{'NONE' if pos is None else pos.get('pos')}, ctVal={inst['ctVal']}")
    st = load_state()
    if pos is not None:
        ot = st.get("open_trade")
        owned = (ot and (float(pos["pos"]) > 0) == (ot.get("side") == "long")
                 and abs(abs(float(pos["pos"])) - float(ot.get("contracts", -1))) < 1e-9)
        if owned:
            log(f"START: re-adopting the strategy's own open position "
                f"({ot['side']} {ot['contracts']} contracts) after restart")
        else:
            log("FATAL: a position exists that this strategy did not open; "
                "refusing to touch it. Aborting.")
            sys.exit(1)

    st["running"] = True
    save_state(st)
    loop = 0
    while True:
        loop += 1
        try:
            pos = get_position()
            now = int(time.time() * 1000)
            if pos is not None:
                sz = float(pos["pos"])
                side = "long" if sz > 0 else "short"
                entry = float(pos.get("avgPx") or 0)
                mark = float(pos.get("markPx") or 0)
                upl = float(pos.get("upl") or 0)
                margin = float(pos.get("im") or 0) or (
                    abs(sz) * inst["ctVal"] * entry / LEVERAGE)
                roe = upl / margin if margin else 0.0
                if st.get("open_trade") is None:
                    st["open_trade"] = {
                        "side": side, "contracts": abs(sz), "entry_px": entry,
                        "entry_ms": int(pos.get("cTime") or now),
                        "margin": round(margin, 2)}
                    log(f"ADOPTED open position from exchange: {side} "
                        f"{abs(sz)} contracts @ {entry}")
                st["position"] = {
                    "side": side, "contracts": abs(sz), "entry_px": entry,
                    "mark_px": mark, "upl": round(upl, 2),
                    "roe_pct": round(roe * 100, 2), "margin": round(margin, 2)}
                reason = None
                if roe >= TP_ROE:
                    reason = "止盈"
                elif roe <= SL_ROE:
                    reason = "止损"
                if reason:
                    ot = st["open_trade"] or {}
                    log(f"EXIT {reason}: ROE {roe * 100:.1f}% upl {upl:.2f} "
                        f"-> market close")
                    close_position()
                    rec = None
                    for _ in range(6):
                        time.sleep(3)
                        rec = latest_history_record(ot.get("entry_ms", 0))
                        if rec is not None and get_position() is None:
                            break
                    trade = {
                        "side": ot.get("side", side),
                        "contracts": ot.get("contracts", abs(sz)),
                        "entry_px": ot.get("entry_px", entry),
                        "entry_ms": ot.get("entry_ms", now),
                        "exit_ms": int(rec["uTime"]) if rec else now,
                        "exit_px": float(rec["closeAvgPx"]) if rec else mark,
                        "pnl": float(rec["realizedPnl"]) if rec else round(upl, 2),
                        "reason": reason}
                    st["history"] = ([trade] + st.get("history", []))[:50]
                    st["open_trade"] = None
                    st["position"] = None
                    log(f"CLOSED: pnl {trade['pnl']:+.2f} USDT @ {trade['exit_px']}")
            else:
                st["position"] = None
                if loop % SIGNAL_EVERY_LOOPS == 0:
                    direction, bar_ms = latest_streak()
                    if direction and bar_ms:
                        fresh = now - (bar_ms + 60_000) <= STREAK_FRESH_MS
                        acted = bar_ms <= st.get("last_signal_bar_ms", 0)
                        if fresh and not acted:
                            side = "sell" if direction == "up" else "buy"
                            # price for sizing: latest bar close vicinity
                            con = sqlite3.connect(
                                f"file:{MARKET_DB}?mode=ro", uri=True)
                            px = con.execute(
                                "SELECT close FROM klines WHERE exchange='okx'"
                                " AND market_type='swap' AND interval='1m'"
                                " ORDER BY open_time_utc DESC LIMIT 1"
                            ).fetchone()[0]
                            con.close()
                            contracts = int(MARGIN_BUDGET * LEVERAGE /
                                            (px * inst["ctVal"]))
                            contracts = max(contracts, int(inst["minSz"]))
                            set_leverage()
                            place_market(side, contracts)
                            st["last_signal_bar_ms"] = bar_ms
                            log(f"ENTRY: streak {direction} (bar {bar_ms}) -> "
                                f"{side} {contracts} contracts @ ~{px} "
                                f"(margin <= {MARGIN_BUDGET} USDT, {LEVERAGE}x)")
            st["last_error"] = None
            st["updated_ms"] = now
            save_state(st)
        except Exception as e:
            st["last_error"] = f"{type(e).__name__}: {e}"
            st["updated_ms"] = int(time.time() * 1000)
            save_state(st)
            log(f"ERROR: {st['last_error']}")
        time.sleep(LOOP_S)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""OKX DEMO contrarian-streak test strategy v2 - MULTI-LOT.

DEMO ONLY. Every API request carries the header
"x-simulated-trading: 1" and uses the dedicated demo key stored in
/root/.okx-demo.env (Cl's scoped exception of 2026-11-25). No live
key exists on this host; live trading is impossible from here.

Rules (Cl's spec; multi-lot allowed per his 2026-12-02 order):
- Signal (quant system's own market.db, OKX swap 1m FINAL bars):
  three consecutive bars, all close > open with strictly rising
  closes -> open a SHORT lot; all close < open with strictly
  falling closes -> open a LONG lot. (Fade the streak.) Each
  streak is acted on at most once and only while fresh (<= 4 min).
- MULTIPLE lots may be open at once (cap MAX_LOTS). New streaks
  are evaluated even while other lots are open - no adding to an
  existing lot, each streak opens its own lot. The account runs
  in hedge mode (long_short_mode) so long and short lots can
  coexist; lots are tracked individually in the state file.
- Sizing per lot: margin budget 100 USDT, leverage 100x, cross
  margin. Contracts = floor(100 * 100 / (price * ctVal)).
- Exit per lot: price-based ROE = direction * (mark/entry - 1)
  * leverage; >= +20% take profit, <= -50% stop loss, closed with
  a reduce-only market order for exactly that lot's contracts.
  Realized PnL per lot = price PnL - entry/exit fill fees
  (from OKX fills, authoritative).
- Position truth is reconciled against the exchange every loop:
  per-side contract totals must equal the sum of open lots, or
  the strategy stops and reports (foreign interference guard).
- State -> logs/strategy-state.json and a live copy at
  /var/www/magacquant/strategy.json for the dashboard (5 s).
"""
import base64, hashlib, hmac, json, os, sqlite3, sys, time
import urllib.request, urllib.error
from datetime import datetime, timezone

BASE_DIR = "/opt/quant-system"
ENV_PATH = "/root/.okx-demo.env"
STATE_PATH = os.path.join(BASE_DIR, "logs", "strategy-state.json")
WEB_STATE_PATH = "/var/www/magacquant/strategy.json"
LOG_PATH = os.path.join(BASE_DIR, "logs", "strategy.log")
MARKET_DB = os.path.join(BASE_DIR, "data", "market.db")
API = "https://www.okx.com"
INST = "BTC-USDT-SWAP"
MARGIN_BUDGET = 100.0
LEVERAGE = 100
TP_ROE = 0.20
SL_ROE = -0.50
MAX_LOTS = 10
LOOP_S = 5
SIGNAL_EVERY_LOOPS = 3          # evaluate entries every ~15 s
STREAK_FRESH_MS = 4 * 60_000

for _k in list(os.environ):     # proxy egress breaks OKX demo (50110)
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
                 "User-Agent": "quant-strategy-demo/2.0"})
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

def get_sides():
    """{'long': contracts, 'short': contracts} from the exchange."""
    data = api_data("GET", f"/api/v5/account/positions?instType=SWAP&instId={INST}")
    sides = {"long": 0.0, "short": 0.0}
    for p in data:
        pos = float(p.get("pos") or 0)
        if pos:
            sides[p.get("posSide", "long")] = abs(pos)
    return sides


def get_mark():
    data = api_data("GET", f"/api/v5/market/ticker?instId={INST}")
    return float(data[0]["last"])


def get_balance_usdt():
    data = api_data("GET", "/api/v5/account/balance")
    for d in data:
        for det in d.get("details", []):
            if det.get("ccy") == "USDT":
                return float(det.get("availBal") or 0)
    return None


def get_pos_mode():
    data = api_data("GET", "/api/v5/account/config")
    return data[0].get("posMode")


def set_pos_mode_hedge():
    api_data("POST", "/api/v5/account/set-position-mode",
             {"posMode": "long_short_mode"})


def set_leverage_both():
    for ps in ("long", "short"):
        api_data("POST", "/api/v5/account/set-leverage",
                 {"instId": INST, "lever": str(LEVERAGE),
                  "mgnMode": "cross", "posSide": ps})


def order_fills(ord_id):
    """(avg_px, total_fee_signed, total_sz) for an order, or None."""
    data = api_data("GET", f"/api/v5/trade/fills?instId={INST}&ordId={ord_id}")
    if not data:
        return None
    sz = sum(float(f["fillSz"]) for f in data)
    if sz <= 0:
        return None
    px = sum(float(f["fillPx"]) * float(f["fillSz"]) for f in data) / sz
    fee = sum(float(f.get("fee") or 0) for f in data)
    return px, fee, sz


def place_open(side, contracts):
    """side: 'long'|'short'. Returns (avg_px, fee) from fills."""
    body = {"instId": INST, "tdMode": "cross",
            "side": "buy" if side == "long" else "sell",
            "posSide": side, "ordType": "market", "sz": str(contracts)}
    data = api_data("POST", "/api/v5/trade/order", body)
    ord_id = data[0]["ordId"]
    for _ in range(5):
        time.sleep(2)
        got = order_fills(ord_id)
        if got:
            return got[0], got[1]
    raise RuntimeError(f"no fills visible for entry order {ord_id}")


def place_close_lot(lot):
    body = {"instId": INST, "tdMode": "cross",
            "side": "sell" if lot["side"] == "long" else "buy",
            "posSide": lot["side"], "ordType": "market",
            "sz": str(lot["contracts"]), "reduceOnly": True}
    data = api_data("POST", "/api/v5/trade/order", body)
    ord_id = data[0]["ordId"]
    for _ in range(5):
        time.sleep(2)
        got = order_fills(ord_id)
        if got:
            return got[0], got[1]
    raise RuntimeError(f"no fills visible for close order {ord_id}")


# ---------- signal ----------

def latest_streak():
    con = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT open_time_utc, open, close FROM klines"
        " WHERE exchange='okx' AND market_type='swap' AND interval='1m'"
        " ORDER BY open_time_utc DESC LIMIT 3").fetchall()
    con.close()
    if len(rows) < 3:
        return None, None
    (t3, o3, c3), (t2, o2, c2), (t1, o1, c1) = rows
    if not (t3 - t2 == 60_000 and t2 - t1 == 60_000):
        return None, None
    if c1 > o1 and c2 > o2 and c3 > o3 and c1 < c2 < c3:
        return "up", t3
    if c1 < o1 and c2 < o2 and c3 < o3 and c1 > c2 > c3:
        return "down", t3
    return None, None


def latest_close():
    con = sqlite3.connect(f"file:{MARKET_DB}?mode=ro", uri=True)
    row = con.execute(
        "SELECT close FROM klines WHERE exchange='okx'"
        " AND market_type='swap' AND interval='1m'"
        " ORDER BY open_time_utc DESC LIMIT 1").fetchone()
    con.close()
    return row[0] if row else None


# ---------- state ----------

def load_state():
    try:
        st = json.load(open(STATE_PATH))
    except Exception:
        st = {}
    st.setdefault("started_ms", int(time.time() * 1000))
    st.setdefault("lots", [])
    st.setdefault("history", [])
    st.setdefault("last_signal_bar_ms", 0)
    st.setdefault("last_error", None)
    # v1 compat: a v1 open_trade becomes a single lot
    ot = st.pop("open_trade", None)
    if ot and not st["lots"]:
        st["lots"] = [{"side": ot["side"], "contracts": ot["contracts"],
                       "entry_px": ot["entry_px"], "entry_fee": 0.0,
                       "entry_ms": ot["entry_ms"], "signal_bar_ms": 0}]
    return st


def save_state(st):
    for path in (STATE_PATH, WEB_STATE_PATH):
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            if path == STATE_PATH:
                raise


def lot_roe(lot, mark):
    if not lot["entry_px"]:
        return 0.0
    d = 1 if lot["side"] == "long" else -1
    return d * (mark / lot["entry_px"] - 1) * LEVERAGE


def lot_upl(lot, mark, ct_val):
    d = 1 if lot["side"] == "long" else -1
    return d * (mark - lot["entry_px"]) * lot["contracts"] * ct_val


def main():
    if not (API_KEY and API_SECRET and API_PASSPHRASE):
        log("FATAL: demo credentials missing in /root/.okx-demo.env")
        sys.exit(1)
    inst = api_data("GET", f"/api/v5/public/instruments?instType=SWAP&instId={INST}")[0]
    ct_val = float(inst["ctVal"])
    bal = get_balance_usdt()
    sides = get_sides()
    st = load_state()
    lot_sums = {"long": 0.0, "short": 0.0}
    for lot in st["lots"]:
        lot_sums[lot["side"]] += lot["contracts"]
    log(f"START v2 multi-lot: balance={bal}, exchange sides={sides}, "
        f"persisted lots={lot_sums}")
    if sides != lot_sums:
        if not st["lots"] and sides == {"long": 0.0, "short": 0.0}:
            pass  # flat, fine
        else:
            log("FATAL: exchange positions do not match persisted lots; "
                "refusing to start (foreign or untracked position).")
            sys.exit(1)
    if get_pos_mode() != "long_short_mode":
        if sides == {"long": 0.0, "short": 0.0}:
            set_pos_mode_hedge()
            log("position mode set to long_short_mode (hedge)")
        else:
            log("FATAL: not in hedge mode and positions exist; aborting.")
            sys.exit(1)
    set_leverage_both()
    st["running"] = True
    save_state(st)
    loop = 0
    while True:
        loop += 1
        try:
            now = int(time.time() * 1000)
            mark = get_mark()
            # --- manage exits, per lot ---
            for lot in list(st["lots"]):
                roe = lot_roe(lot, mark)
                reason = None
                if roe >= TP_ROE:
                    reason = "止盈"
                elif roe <= SL_ROE:
                    reason = "止损"
                if reason:
                    exit_px, exit_fee = place_close_lot(lot)
                    d = 1 if lot["side"] == "long" else -1
                    gross = d * (exit_px - lot["entry_px"]) * lot["contracts"] * ct_val
                    pnl = gross + lot.get("entry_fee", 0.0) + exit_fee
                    trade = {"side": lot["side"], "contracts": lot["contracts"],
                             "entry_px": lot["entry_px"],
                             "entry_ms": lot["entry_ms"],
                             "exit_ms": now, "exit_px": exit_px,
                             "pnl": round(pnl, 2), "reason": reason}
                    st["history"] = ([trade] + st["history"])[:50]
                    st["lots"].remove(lot)
                    log(f"LOT CLOSED {reason}: {lot['side']} {lot['contracts']} "
                        f"@ {exit_px}, pnl {pnl:+.2f} USDT "
                        f"(open lots now {len(st['lots'])})")
            # --- reconcile with the exchange ---
            sides = get_sides()
            lot_sums = {"long": 0.0, "short": 0.0}
            for lot in st["lots"]:
                lot_sums[lot["side"]] += lot["contracts"]
            if sides != lot_sums:
                raise RuntimeError(
                    f"position mismatch: exchange {sides} vs lots {lot_sums}")
            # --- entries: evaluated even while other lots are open ---
            if loop % SIGNAL_EVERY_LOOPS == 0 and len(st["lots"]) < MAX_LOTS:
                direction, bar_ms = latest_streak()
                if direction and bar_ms:
                    fresh = now - (bar_ms + 60_000) <= STREAK_FRESH_MS
                    acted = bar_ms <= st.get("last_signal_bar_ms", 0)
                    if fresh and not acted:
                        side = "short" if direction == "up" else "long"
                        px = latest_close() or mark
                        contracts = int(MARGIN_BUDGET * LEVERAGE / (px * ct_val))
                        if contracts > 0:
                            entry_px, entry_fee = place_open(side, contracts)
                            st["lots"].append({
                                "side": side, "contracts": float(contracts),
                                "entry_px": entry_px, "entry_fee": entry_fee,
                                "entry_ms": now, "signal_bar_ms": bar_ms})
                            st["last_signal_bar_ms"] = bar_ms
                            log(f"LOT OPENED: streak {direction} -> {side} "
                                f"{contracts} @ {entry_px} (lot "
                                f"#{len(st['lots'])}, margin <= {MARGIN_BUDGET})")
            # --- publish dashboard view ---
            view_lots = []
            tot_upl = 0.0
            for lot in st["lots"]:
                u = lot_upl(lot, mark, ct_val)
                tot_upl += u
                view_lots.append({
                    "side": lot["side"], "contracts": lot["contracts"],
                    "entry_px": lot["entry_px"], "mark_px": mark,
                    "upl": round(u, 2),
                    "roe_pct": round(lot_roe(lot, mark) * 100, 2),
                    "entry_ms": lot["entry_ms"]})
            st["lots_view"] = view_lots
            st["total_upl"] = round(tot_upl, 2)
            st["position"] = None
            st["last_error"] = None
            st["updated_ms"] = now
            save_state(st)
        except Exception as e:
            st["last_error"] = f"{type(e).__name__}: {e}"
            st["updated_ms"] = int(time.time() * 1000)
            try:
                save_state(st)
            except Exception:
                pass
            log(f"ERROR: {st['last_error']}")
        time.sleep(LOOP_S)


if __name__ == "__main__":
    main()
